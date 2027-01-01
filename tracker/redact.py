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
from urllib.parse import quote, unquote, urlsplit

HIDDEN = "[hidden]"

_NAMES = (
    r"api[_-]?key|apikey|x-api-key|key|token|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|client[_-]?id|session[_-]?id|request[_-]?token|password|passwd|pwd|secret|"
    r"code[_-]?verifier|signature|sig|private[_-]?key|webhook[_-]?url|"
    r"trakt-api-key|simkl-api-key|wetrakr-api-key|x-mal-client-id|authorization"
)

_PATTERNS = [
    # tokens in Spool's own paths: the calendar feed and Wrapped images
    # (0.221.0; they reach logs and Sentry with the request URL)
    (re.compile(r"(/calendar/feed/)[^/\s\"'<>?#]+(?=\.ics)"), rf"\1{HIDDEN}"),
    (re.compile(r"(/wrapped/img/)[^/\s\"'<>?#]+(?=\.png)"), rf"\1{HIDDEN}"),
    # name=value in a query string, form body or plain text
    (re.compile(rf"(?i)(?<![\w-])({_NAMES})=([^&\s\"'<>#,;)]+)"), rf"\1={HIDDEN}"),
    # "name": "value" / 'name': 'value' (JSON, dict reprs, headers)
    (re.compile(rf"(?i)([\"']({_NAMES})[\"']\s*:\s*[\"'])([^\"']+)([\"'])"), rf"\1{HIDDEN}\4"),
    # Name: value as a header line
    (re.compile(rf"(?im)^(\s*({_NAMES})\s*:\s*)(?:bearer\s+)?\S.*$"), rf"\1{HIDDEN}"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}"), rf"\1 {HIDDEN}"),
    # the Nuvio add-on's private link (SPL-62): the part after /nuvio-addon/
    (re.compile(r"(/nuvio-addon/)[^/\s\"'<>?]+"), rf"\1{HIDDEN}"),
    # webhook URLs: keep the host, hide the rest
    (re.compile(r"(?i)(https?://[^/\s\"'<>]+/(?:api/)?webhooks?/)[^\s\"'<>]+"), rf"\1{HIDDEN}"),
    (re.compile(r"(?i)(https?://hooks\.slack\.com/)[^\s\"'<>]+"), rf"\1{HIDDEN}"),
    # database and broker addresses: everything before the host (the last @),
    # so a password with @ or / in it is hidden whole
    (re.compile(r"(?i)\b((?:rediss?|postgres(?:ql)?|amqps?|mysql)://)[^\s\"'<>]*@"), rf"\1{HIDDEN}@"),
    # user:password@ in any URL
    # (the user may be empty: redis://:password@host)
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@\"'<>]*):[^/\s@\"'<>]+@"), rf"\1:{HIDDEN}@"),
    # notification and service URLs (discord://, tgram://, slack://, ntfys://, ...):
    # all of it after the scheme can be a token. Database and broker
    # addresses keep their host (their password is hidden just above).
    (
        re.compile(
            r"(?i)\b((?!https?://|wss?://|file://|rediss?://|postgres(?:ql)?://|amqps?://|mysql://|sqlite://)"
            r"[a-z][a-z0-9+.-]{1,15}://)[^\s\"'<>]+"
        ),
        rf"\1{HIDDEN}",
    ),
]

# Settings names whose values are secrets (spool/settings.py).
_SETTING_NAMES = (
    "TMDB_API_KEY", "MDBLIST_API_KEY", "FANART_API_KEY", "DOESTHEDOGDIE_API_KEY",
    "TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET", "SIMKL_CLIENT_ID", "SIMKL_CLIENT_SECRET",
    "MAL_CLIENT_ID", "MAL_CLIENT_SECRET", "WETRAKR_CLIENT_ID", "WETRAKR_CLIENT_SECRET",
    "GOOGLE_CLIENT_SECRET", "DROPBOX_APP_SECRET", "SPOOL_WRAPPED_SHARED_SECRET",
    "WEB_PUSH_VAPID_PRIVATE_KEY", "SECRET_KEY", "SENTRY_DSN",
)
# Settings holding a URL whose password is a secret.
_URL_SETTING_NAMES = ("REDIS_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND", "CACHE_URL", "DATABASE_URL")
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

        # Never load the settings from here: a record made while they are
        # still being imported would build them from the half-run module.
        if not settings.configured:
            return sorted(values, key=len, reverse=True)
        for name in _SETTING_NAMES:
            value = getattr(settings, name, "")
            if isinstance(value, str) and len(value) >= 8:
                values.add(value)
        # The database's and the broker's own passwords, wherever they show.
        passwords = [(getattr(settings, "DATABASES", {}).get("default") or {}).get("PASSWORD")]
        urls = [getattr(settings, name, "") for name in _URL_SETTING_NAMES]
        # The cache's address lives in CACHES (CACHE_URL is only read by settings.py).
        for cache in (getattr(settings, "CACHES", {}) or {}).values():
            location = (cache or {}).get("LOCATION")
            urls.extend(location if isinstance(location, (list, tuple)) else [location])
        for url in urls:
            if isinstance(url, str) and "@" in url:
                try:
                    passwords.append(urlsplit(url).password)
                except ValueError:
                    pass
        # A password can show as written in the address (percent-encoded) or
        # decoded, the way the client library uses it: hide both.
        for p in passwords:
            if isinstance(p, str):
                for form in {p, unquote(p), quote(unquote(p), safe="")}:
                    if len(form) >= 8:
                        values.add(form)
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


_formatter = logging.Formatter()


def redact_record(record):
    """A log record with its message (arguments filled in), traceback and
    stack redacted in place. The traceback is formatted here so every
    handler uses this cleaned copy."""
    try:
        message = record.getMessage()
    except Exception:
        return record
    record.msg, record.args = redact(message), None
    if record.exc_info and not record.exc_text:
        try:
            record.exc_text = _formatter.formatException(record.exc_info)
        except Exception:
            pass
    if record.exc_text:
        record.exc_text = redact(record.exc_text)
    if record.stack_info:
        record.stack_info = redact(record.stack_info)
    return record


class RedactSecretsFilter(logging.Filter):
    """Logging filter for the configured handlers (spool/settings.py
    LOGGING). install_record_redaction() already cleans every record as it
    is made; this stays for handlers set up before it ran."""

    def filter(self, record):
        redact_record(record)
        return True


_base_record_factory = None


def install_record_redaction():
    """Cleans every log record of this process as it is made, whichever
    handler writes it: the web server's, and the worker's and scheduler's
    own (Celery adds handlers of its own for task loggers and routes
    print() output through logging). Called from spool/settings.py, so
    every process gets it. Safe to call twice."""
    global _base_record_factory
    if _base_record_factory is not None:
        return
    _base_record_factory = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        return redact_record(_base_record_factory(*args, **kwargs))

    logging.setLogRecordFactory(factory)


# Names whose values are hidden whole in Sentry events (request data,
# headers, cookies, a frame's local variables, extra data), at any depth.
_SECRET_NAME = re.compile(
    r"(?i)(token|secret|passw|pwd|api[_-]?key|apikey|authori[sz]ation|cookie|credential|private[_-]?key|"
    r"signature|session[_-]?id|csrf|client[_-]?id|webhook|dsn|vapid)"
    r"|^(key|sig|code|auth|pin|otp)$"
)


def is_secret_name(name):
    return isinstance(name, str) and bool(_SECRET_NAME.search(name.strip("'\" ")))


# An email address anywhere in a string (0.221.0): never sent to Sentry - a
# Nuvio sign-in's email, a username that is an email, a model's repr in a
# frame's local variables. Only Sentry events; logs on the server keep them.
# Any letters (not only ASCII), an apostrophe in the name, and "%40" for
# the @ as a URL writes it.
_EMAIL = re.compile(r"[^\s@\"<>(),:;=&/?\[\]]+(?:@|%40)[^\s@\"'<>(),:;=&/?\[\]%]+\.[^\W\d_]{2,}", re.IGNORECASE)
# Values stored under an email-looking name are hidden whole, whatever
# their form.
_EMAIL_NAME = re.compile(r"(?i)e[-_]?mail")
EMAIL_HIDDEN = "[email hidden]"


def hide_emails(text):
    return _EMAIL.sub(EMAIL_HIDDEN, text) if isinstance(text, str) else text


def scrub_event(value):
    """A Sentry event (or any nested dict/list): every value stored under a
    secret-looking name is hidden whole, header lists given as [name, value]
    pairs too, and every other string is redacted, emails included."""
    if isinstance(value, str):
        return hide_emails(redact(value))
    if isinstance(value, dict):
        value = {
            (hide_emails(k) if isinstance(k, str) else k):
            (EMAIL_HIDDEN if isinstance(k, str) and _EMAIL_NAME.search(k) and v not in (None, "") else v)
            for k, v in value.items()
        }
    if isinstance(value, dict):
        return {k: (HIDDEN if is_secret_name(k) and v not in (None, "") else scrub_event(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [
            [v[0], HIDDEN] if isinstance(v, (list, tuple)) and len(v) == 2 and is_secret_name(v[0]) and v[1] not in (None, "")
            else scrub_event(v)
            for v in value
        ]
        return tuple(items) if isinstance(value, tuple) else items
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
