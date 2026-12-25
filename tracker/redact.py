"""Hides secrets in text that gets logged, stored or shown.

Failed requests carry their URL into exception messages and tracebacks
(``401 Client Error ... for url: https://api.themoviedb.org/3/tv/1?api_key=...``),
and those end up in the console log, Sentry, and error fields shown on the
Logs page, import pages and backup settings. ``redact()`` replaces:

- query and form values of secret names (api_key, apikey, token,
  access_token, client_secret, password, ...),
- the same names as JSON or dict entries and as headers,
- ``Bearer`` tokens,
- the password of ``scheme://user:password@host`` URLs,
- webhook URLs (Discord, Slack and the like) and notification URLs such as
  ``discord://id/token`` (everything after the scheme),
- the configured secrets themselves (the TMDB, MDBList, fanart.tv,
  Trakt, Simkl, MyAnimeList and WeTrakr keys and secrets from the settings,
  and those from the instance settings page once they are used), wherever
  they appear.

Used by the logging filter (spool/settings.py LOGGING), Sentry's
before_send, the pre_save cleanup of stored error fields (apps.py) and the
``redact`` template filter for entries stored before this existed.
"""

import logging
import re

HIDDEN = "[hidden]"

_NAMES = (
    r"api[_-]?key|apikey|x-api-key|key|token|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|client[_-]?id|session[_-]?id|request[_-]?token|password|passwd|pwd|secret|"
    r"code[_-]?verifier|signature|sig|private[_-]?key|webhook[_-]?url|"
    r"trakt-api-key|simkl-api-key|wetrakr-api-key|x-mal-client-id|authorization"
)

_PATTERNS = [
    # name=value in a query string, form body or plain text
    (re.compile(rf"(?i)(?<![\w-])({_NAMES})=([^&\s\"'<>#,;)]+)"), rf"\1={HIDDEN}"),
    # "name": "value" / 'name': 'value' (JSON, dict reprs, headers)
    (re.compile(rf"(?i)([\"']({_NAMES})[\"']\s*:\s*[\"'])([^\"']+)([\"'])"), rf"\1{HIDDEN}\4"),
    # Name: value as a header line
    (re.compile(rf"(?im)^(\s*({_NAMES})\s*:\s*)(?:bearer\s+)?\S.*$"), rf"\1{HIDDEN}"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}"), rf"\1 {HIDDEN}"),
    # webhook URLs: keep the host, hide the rest
    (re.compile(r"(?i)(https?://[^/\s\"'<>]+/(?:api/)?webhooks?/)[^\s\"'<>]+"), rf"\1{HIDDEN}"),
    (re.compile(r"(?i)(https?://hooks\.slack\.com/)[^\s\"'<>]+"), rf"\1{HIDDEN}"),
    # user:password@ in any URL
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@\"'<>]+):[^/\s@\"'<>]+@"), rf"\1:{HIDDEN}@"),
    # notification and service URLs (discord://, tgram://, slack://, ntfys://, ...):
    # all of it after the scheme can be a token
    (re.compile(r"(?i)\b((?!https?://|wss?://|file://)[a-z][a-z0-9+.-]{1,15}://)[^\s\"'<>]+"), rf"\1{HIDDEN}"),
]

# Settings names whose values are secrets (spool/settings.py).
_SETTING_NAMES = (
    "TMDB_API_KEY", "MDBLIST_API_KEY", "FANART_API_KEY",
    "TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET", "SIMKL_CLIENT_ID", "SIMKL_CLIENT_SECRET",
    "MAL_CLIENT_ID", "MAL_CLIENT_SECRET", "WETRAKR_CLIENT_ID", "WETRAKR_CLIENT_SECRET",
    "GOOGLE_CLIENT_SECRET", "DROPBOX_APP_SECRET", "SPOOL_WRAPPED_SHARED_SECRET",
    "WEB_PUSH_VAPID_PRIVATE_KEY", "SECRET_KEY", "SENTRY_DSN",
)
# Secrets handed out by tracker/instance_config.py (the instance settings
# page's keys and secrets), remembered as they are used: no query is ever
# made while something is being logged.
_remembered = set()


def remember(*values):
    """Adds configured secret values (8+ characters) to the ones redact()
    hides wherever they appear. Tuples (client id, secret) are walked."""
    for value in values:
        if isinstance(value, (tuple, list)):
            remember(*value)
        elif isinstance(value, str) and len(value) >= 8:
            _remembered.add(value)


def _known_secrets():
    """The configured secret values, the settings' own (read each time, a
    handful of attributes) and the remembered ones, longest first."""
    values = set(_remembered)
    try:
        from django.conf import settings

        for name in _SETTING_NAMES:
            value = getattr(settings, name, "")
            if isinstance(value, str) and len(value) >= 8:
                values.add(value)
    except Exception:
        pass
    return sorted(values, key=len, reverse=True)


def forget_known_secrets():
    """Forgets the remembered secrets (tests)."""
    _remembered.clear()


def redact(text):
    """text with every secret replaced by [hidden]; anything not a string
    is returned as it is."""
    if not isinstance(text, str) or not text:
        return text
    for value in _known_secrets():
        if value in text:
            text = text.replace(value, HIDDEN)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactSecretsFilter(logging.Filter):
    """Logging filter for every handler: the message (with its arguments
    filled in) and the traceback are redacted before any handler formats
    them. Attached in spool/settings.py LOGGING."""

    _formatter = logging.Formatter()

    def filter(self, record):
        try:
            message = record.getMessage()
        except Exception:
            return True
        record.msg, record.args = redact(message), None
        if record.exc_info and not record.exc_text:
            record.exc_text = self._formatter.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


def scrub_event(value):
    """A Sentry event (or any nested dict/list), with every string redacted."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: scrub_event(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_event(v) for v in value]
    if isinstance(value, tuple):
        return tuple(scrub_event(v) for v in value)
    return value


def sentry_before_send(event, hint):
    return scrub_event(event)


# Stored error fields cleaned on save (apps.py connects pre_save for each).
STORED_ERROR_FIELDS = {
    "SyncLog": ("error_message",),
    "DataLog": ("error_message", "detail"),
    "ImportSession": ("error_message",),
    "ImportCandidate": ("error",),
    "BackupDestination": ("last_error",),
    "WrappedReport": ("error_message",),
    "ExportJob": ("error",),
    "PushRecord": ("detail",),
    "PushedItem": ("detail",),
}


def redact_stored_fields(sender, instance, **kwargs):
    for field in STORED_ERROR_FIELDS.get(sender.__name__, ()):
        value = getattr(instance, field, None)
        if isinstance(value, str) and value:
            setattr(instance, field, redact(value))
