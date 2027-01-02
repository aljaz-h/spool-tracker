"""Everything about the key behind Spool's saved secrets.

- FIELDS: every encrypted field, with a name the owner can recognise. The
  names are all that is ever logged or shown - never a value or a key.
- reencrypt(): values still under OLD_SECRET_KEY are rewritten under the
  current DJANGO_SECRET_KEY. Runs after `migrate` (post_migrate, so before
  gunicorn, the worker and the scheduler start - they wait for web) and as
  `manage.py reencrypt_secrets`. One transaction; values already under the
  current key and values neither key opens are left alone, so it is safe to
  run twice or to be stopped halfway.
- weak_settings(): DJANGO_SECRET_KEY or the database password that is only
  zeros (setup.ps1 on Windows PowerShell 5.1 wrote those before 0.215.1).
- status(): what the owner's banner says (the database part is kept per
  process for a few minutes).
"""

import logging
import re
import time

from django.conf import settings
from django.core.cache import cache
from django.db import transaction

from . import crypto

logger = logging.getLogger(__name__)

DOCS_URL = (
    "https://github.com/aljaz-h/spool-tracker/blob/master/docs/MAINTENANCE.md"
    "#replacing-a-weak-secret-key-or-database-password"
)

# The admin's server-wide keys and secrets (Server > Integrations etc.).
INSTANCE_FIELDS = {
    "encrypted_trakt_client_secret": "Trakt client secret",
    "encrypted_simkl_client_secret": "Simkl client secret",
    "encrypted_wetrakr_client_secret": "WeTrakr client secret",
    "encrypted_mal_client_secret": "MyAnimeList client secret",
    "encrypted_tmdb_api_key": "TMDB API key",
    "encrypted_mdblist_api_key": "MDBList API key",
    "encrypted_fanart_api_key": "fanart.tv API key",
    "encrypted_doesthedogdie_api_key": "DoesTheDogDie API key",
    "encrypted_sso_shared_secret": "Single sign-on shared secret",
    "encrypted_google_client_secret": "Google Drive client secret",
    "encrypted_dropbox_app_secret": "Dropbox app secret",
    "encrypted_vapid_private_key": "Browser push key",
}

# (model name, field) for every encrypted field in tracker/models.py.
FIELDS = (
    [("InstanceConfig", f) for f in INSTANCE_FIELDS]
    + [
        ("Profile", "encrypted_push_notification_urls"),
        ("ExternalAccount", "encrypted_access_token"),
        ("ExternalAccount", "encrypted_refresh_token"),
        ("NuvioConnection", "encrypted_refresh_token"),
        ("NuvioAddonLink", "encrypted_token"),
        ("BackupDestination", "encrypted_secret"),
    ]
)


def label(instance, field):
    """The owner-facing name of one saved value, e.g. "Trakt sign-in (Ana)"."""
    name = type(instance).__name__
    if name == "InstanceConfig":
        return INSTANCE_FIELDS.get(field, field)
    if name == "Profile":
        return f"Push notification links ({instance})"
    if name == "ExternalAccount":
        return f"{instance.get_provider_display()} sign-in ({instance.profile})"
    if name == "NuvioConnection":
        return f"Nuvio sign-in ({instance.profile})"
    if name == "NuvioAddonLink":
        return f"Nuvio add-on link ({instance.profile})"
    if name == "BackupDestination":
        return f"{instance.get_kind_display()} backup ({instance.profile})"
    return f"{name}.{field}"


def _by_model():
    """{model: [fields]} for every encrypted field."""
    from . import models

    grouped = {}
    for model_name, field in FIELDS:
        grouped.setdefault(getattr(models, model_name), []).append(field)
    return grouped


def _unique(names):
    """An account's access and refresh token share one name: listed once."""
    return list(dict.fromkeys(names))


def _scan():
    """(old, unreadable): how many values are still under OLD_SECRET_KEY,
    and the names of those no key opens. One query per model."""
    from django.db.models import Q

    old = 0
    unreadable = []
    for model, fields in _by_model().items():
        has_value = Q()
        for field in fields:
            has_value |= ~Q(**{field: ""})
        for obj in model.objects.filter(has_value).iterator():
            for field in fields:
                state = crypto.key_state(getattr(obj, field))
                if state == crypto.OLD:
                    old += 1
                elif state == crypto.UNREADABLE:
                    unreadable.append(label(obj, field))
    return old, _unique(unreadable)


def reencrypt():
    """Rewrites every value saved under OLD_SECRET_KEY with the current key.
    Returns (converted, unreadable names). All in one transaction: stopped
    halfway, nothing changed; run again, values already converted are
    skipped. A value no key opens is never touched."""
    from .models import InstanceConfig

    converted = 0
    unreadable = []
    with transaction.atomic():
        for model, field in [(m, f) for m, fs in _by_model().items() for f in fs]:
            for obj in model.objects.select_for_update().exclude(**{field: ""}).order_by("pk"):
                ciphertext = getattr(obj, field)
                state = crypto.key_state(ciphertext)
                if state == crypto.OLD:
                    # Conditional on the value being unchanged, and update()
                    # rather than save(): no other field, no auto_now.
                    converted += model.objects.filter(pk=obj.pk, **{field: ciphertext}).update(
                        **{field: crypto.encrypt(crypto.decrypt(ciphertext))}
                    )
                elif state == crypto.UNREADABLE:
                    unreadable.append(label(obj, field))
    unreadable = _unique(unreadable)
    invalidate_status()
    try:
        cache.delete(InstanceConfig._CACHE_KEY)
    except Exception:
        logger.warning("cache clear after re-encryption failed", exc_info=True)
    if converted:
        logger.warning("Re-encrypted %d saved value(s) with the new secret key.", converted)
    if unreadable:
        logger.warning(
            "%d saved value(s) can't be read with DJANGO_SECRET_KEY or OLD_SECRET_KEY and are treated as not set: %s. "
            "Add the previous key as OLD_SECRET_KEY, or enter them again. See %s",
            len(unreadable), ", ".join(unreadable), DOCS_URL,
        )
    elif getattr(settings, "OLD_SECRET_KEY", ""):
        logger.warning("Every saved value now uses the new secret key: delete the OLD_SECRET_KEY line from .env and restart.")
    return converted, unreadable


_ZEROS = re.compile(r"^0+$")


def weak_settings():
    """Names of settings that are only zeros: what setup.ps1 wrote on Windows
    PowerShell 5.1 before 0.215.1."""
    weak = []
    if _ZEROS.match((settings.SECRET_KEY or "").strip()):
        weak.append("DJANGO_SECRET_KEY")
    db = settings.DATABASES.get("default", {})
    if "postgresql" in db.get("ENGINE", "") and _ZEROS.match(str(db.get("PASSWORD") or "").strip()):
        weak.append("DB_PASSWORD")
    return weak


def log_weak_settings():
    for name in weak_settings():
        logger.warning(
            "%s is only zeros, so anyone can guess it. Spool keeps running; replace it as described in %s",
            name, DOCS_URL,
        )


# The scan behind the banner, kept per process: a page never pays for it
# more than once every few minutes. Cleared by every setter of a saved
# value (crypto.keep_or_encrypt), by deleting a row that holds one, and by
# reencrypt(). Another process notices within SCAN_TTL.
SCAN_TTL = 300
_scan_memo = {"at": None, "result": None}


def _scan_cached():
    now = time.monotonic()
    if _scan_memo["result"] is None or now - _scan_memo["at"] > SCAN_TTL:
        try:
            result = _scan()
        except Exception:
            logger.warning("checking saved secrets failed", exc_info=True)
            result = (0, [])
        _scan_memo["result"], _scan_memo["at"] = result, now
    return _scan_memo["result"]


def status():
    """What the owner's banner shows."""
    old_left, unreadable = _scan_cached()
    old_key_set = bool(getattr(settings, "OLD_SECRET_KEY", ""))
    result = {
        "weak": weak_settings(),
        "unreadable": unreadable,
        # Everything is under the new key: the OLD_SECRET_KEY line can go.
        "delete_old_key": old_key_set and old_left == 0 and not unreadable,
        "docs_url": DOCS_URL,
    }
    result["any"] = bool(result["weak"] or result["unreadable"] or result["delete_old_key"])
    return result


def invalidate_status(*args, **kwargs):
    """Also a signal receiver (module-level: signals hold weak references)."""
    _scan_memo["result"] = None


def on_post_migrate(sender, **kwargs):
    """After `migrate`: before any other process reads a saved value."""
    if getattr(sender, "name", "") != "tracker":
        return
    log_weak_settings()
    try:
        reencrypt()
    except Exception:
        # Never stops the start-up: values stay as they were and are read
        # through OLD_SECRET_KEY until the next try.
        logger.exception("re-encrypting saved values failed; they stay as they were")
