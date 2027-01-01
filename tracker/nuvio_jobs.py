"""Being gentle with Nuvio (0.220.1). Nuvio publishes no limits, so Spool:

- runs one Nuvio job at a time per Nuvio account (the account's email, so
  two Spool profiles signed in to the same account share it too);
- after a 429, stops, takes a break of at least nuvio.MIN_BREAK_SECONDS (or
  longer when Retry-After says so), and carries on once after it, from the
  same place: the send ledgers know what already went;
- skips scheduled runs quietly during a break: no request, no Logs line.

Kept in the cache (Redis, shared by the web app and the worker). Without a
cache this fails open: jobs run as before.
"""

import hashlib
import logging
import secrets
import time
from contextlib import contextmanager

logger = logging.getLogger(__name__)

# Longest a job may hold the account; a crashed worker frees it after this.
JOB_SECONDS = 30 * 60
# A job that finds the account busy tries again this much later, a few times.
BUSY_RETRY_SECONDS = 120
BUSY_RETRIES = 15
# A carry-on is never queued further ahead than this: the Redis broker hands
# a task out again after an hour (visibility timeout), so a longer break is
# waited out in hops - each one only checks that the break is still on.
MAX_COUNTDOWN = 50 * 60


class NuvioBusy(Exception):
    """Another Spool job is using this Nuvio account right now."""


def hop(seconds):
    """How far ahead to queue a carry-on for a wait of `seconds`."""
    return int(max(1, min(seconds, MAX_COUNTDOWN)))


def account_key(connection):
    email = (connection.email or "").strip().lower()
    return hashlib.sha256(email.encode()).hexdigest()[:16]


def _cache():
    from django.core.cache import cache

    return cache


def break_until(connection):
    """When the current break ends (epoch seconds), or None."""
    try:
        until = _cache().get(f"nuvio:break:{account_key(connection)}")
    except Exception:
        return None
    return until if until and until > time.time() else None


def start_break(connection, seconds):
    try:
        _cache().set(f"nuvio:break:{account_key(connection)}", time.time() + seconds, int(seconds) + 1)
    except Exception:
        logger.warning("Nuvio break could not be kept in the cache", exc_info=True)


def carry_on_once(connection, name, seconds, go_ahead=""):
    """True for the first caller that may queue the carry-on `seconds` ahead
    (per job kind, connection and go-ahead), so carry-ons never stack up. The
    mark lapses just before the carry-on runs, so a hop can queue the next."""
    try:
        return bool(_cache().add(f"nuvio:resume:{name}:{connection.pk}:{go_ahead or ''}", 1, max(1, int(seconds) - 30)))
    except Exception:
        return True


@contextmanager
def job(connection):
    """Yields True when this job has the account to itself, False when
    another Nuvio job for the same account is running."""
    key = f"nuvio:job:{account_key(connection)}"
    token = secrets.token_hex(8)
    try:
        acquired = bool(_cache().add(key, token, JOB_SECONDS))
        owned = acquired
    except Exception:
        logger.warning("Nuvio job lock unavailable, running without it", exc_info=True)
        acquired, owned = True, False
    try:
        yield acquired
    finally:
        if owned:
            try:
                if _cache().get(key) == token:
                    _cache().delete(key)
            except Exception:
                pass
