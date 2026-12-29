"""Fernet symmetric encryption for secrets that need to be stored (not
just hashed): connection tokens, the admin's API keys and client secrets,
push links, backup secrets and the browser push key (secret_keys.FIELDS
lists them all). The key is derived from DJANGO_SECRET_KEY via SHA-256
rather than requiring a new env var.

Changing DJANGO_SECRET_KEY: put the previous key in OLD_SECRET_KEY. It is
only ever used here, to read values saved under it - never for sessions,
CSRF or signed links (it is deliberately not in SECRET_KEY_FALLBACKS).
secret_keys.reencrypt() then rewrites those values under the new key at
startup, after which the OLD_SECRET_KEY line can go.

A value neither key can read is never deleted or overwritten here: read()
answers "" (the same as "not set") and logs the value's name once, and
keep_or_encrypt() keeps the unreadable ciphertext unless a new value is
given. Adding the right OLD_SECRET_KEY later makes it readable again.
"""

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)

CURRENT = "current"
OLD = "old"
UNREADABLE = "unreadable"
EMPTY = "empty"


class Unreadable(InvalidToken):
    """Neither DJANGO_SECRET_KEY nor OLD_SECRET_KEY opens this value."""


def _fernet_for(secret):
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def _fernet():
    return _fernet_for(settings.SECRET_KEY)


def _old_fernet():
    old = getattr(settings, "OLD_SECRET_KEY", "") or ""
    if not old or old == settings.SECRET_KEY:
        return None
    return _fernet_for(old)


def encrypt(plaintext):
    return _fernet().encrypt(plaintext.encode()).decode()


def key_state(ciphertext):
    """Which key opens a saved value: CURRENT, OLD, UNREADABLE or EMPTY."""
    if not ciphertext:
        return EMPTY
    token = ciphertext.encode()
    try:
        _fernet().decrypt(token)
        return CURRENT
    except InvalidToken:
        pass
    old = _old_fernet()
    if old is not None:
        try:
            old.decrypt(token)
            return OLD
        except InvalidToken:
            pass
    return UNREADABLE


def decrypt(ciphertext):
    """The plaintext, trying DJANGO_SECRET_KEY and then OLD_SECRET_KEY.
    Raises Unreadable when neither works."""
    token = ciphertext.encode()
    try:
        return _fernet().decrypt(token).decode()
    except InvalidToken:
        pass
    old = _old_fernet()
    if old is not None:
        try:
            return old.decrypt(token).decode()
        except InvalidToken:
            pass
    raise Unreadable()


_reported = set()


def read(ciphertext, name):
    """A saved value for use: "" when it is empty or can't be read. An
    unreadable value is logged by name only (never the value or a key), once
    per process, and the owner sees it in the secret-key banner. `name` may
    be a callable, so working out a readable name costs nothing until a
    value actually fails."""
    if not ciphertext:
        return ""
    try:
        return decrypt(ciphertext)
    except InvalidToken:
        if callable(name):
            name = name()
        if name not in _reported:
            _reported.add(name)
            logger.warning(
                "Saved value can't be read with the current secret key, treated as not set: %s. "
                "See docs/MAINTENANCE.md, \"Replacing a weak secret key or database password\".",
                name,
            )
        return ""


def keep_or_encrypt(current_ciphertext, plaintext):
    """What a setter stores: the new value encrypted; "" to clear; but an
    empty value never replaces one that can't be read - that one stays until
    a new value is entered, so the right OLD_SECRET_KEY can still bring it
    back. Any change here also clears the owner's banner scan."""
    from . import secret_keys

    secret_keys.invalidate_status()
    if plaintext:
        return encrypt(plaintext)
    if current_ciphertext and key_state(current_ciphertext) == UNREADABLE:
        return current_ciphertext
    return ""
