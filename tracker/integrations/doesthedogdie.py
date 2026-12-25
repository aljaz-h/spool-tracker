"""DoesTheDogDie API v3 (https://api.doesthedogdie.com/api/3.0): viewers'
answers about content warnings. Every function here sends exactly one
request and never raises; the request budget (monthly count, the per-minute
limit) and when to ask at all live in tracker/content_warnings.py. Nothing
calls these except that module's tasks and the Settings "Test" button.

The key goes in the X-API-KEY header, never in a URL.
"""
import email.utils
import logging
from dataclasses import dataclass, field
from datetime import datetime
from datetime import timezone as dt_timezone

import requests

from .. import instance_config

logger = logging.getLogger(__name__)

API_BASE = "https://www.doesthedogdie.com/api/v3"
SITE_URL = "https://www.doesthedogdie.com"
ATTRIBUTION = "Powered by DoesTheDogDie.com"
# Their itemTypeName for the two kinds Spool has (Book and others are never accepted).
ITEM_TYPE_NAMES = {"movie": "Movie", "tv": "TV"}
TIMEOUT = 15


@dataclass
class Result:
    # ok | not_found | unauthorized | rate_limited | month_used_up | error
    status: str
    data: object = None
    remaining_month: int | None = None
    limit_month: int | None = None
    retry_after: float | None = None  # seconds
    error: str = ""
    extra: dict = field(default_factory=dict)


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_retry_after(value):
    """Seconds to wait. The docs don't say which form Retry-After takes, so
    both HTTP forms are read: a number of seconds, or a date."""
    if value in (None, ""):
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt_timezone.utc)
    return max(0.0, (when - datetime.now(dt_timezone.utc)).total_seconds())


def _get(path, params=None, api_key=None):
    key = api_key if api_key is not None else instance_config.get_doesthedogdie_api_key()
    if not key:
        return Result("unauthorized", error="missing_api_key")
    try:
        resp = requests.get(f"{API_BASE}{path}", params=params, headers={"X-API-KEY": key}, timeout=TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("DoesTheDogDie request to %s failed (%s)", path, type(exc).__name__)
        return Result("error", error=type(exc).__name__)
    result = Result(
        "ok",
        remaining_month=_int(resp.headers.get("X-RateLimit-Remaining-Month")),
        limit_month=_int(resp.headers.get("X-RateLimit-Limit-Month")),
    )
    code = ""
    if resp.status_code >= 400:
        try:
            code = (resp.json() or {}).get("error") or ""
        except ValueError:
            code = ""
    if resp.status_code == 429:
        result.retry_after = parse_retry_after(resp.headers.get("Retry-After"))
        result.status = "month_used_up" if code == "monthly_limit_exceeded" else "rate_limited"
        result.error = code or "rate_limit_exceeded"
        return result
    if resp.status_code in (401, 403):
        result.status, result.error = "unauthorized", code or f"HTTP {resp.status_code}"
        return result
    if resp.status_code == 404:
        result.status, result.error = "not_found", code or "not_found"
        return result
    if resp.status_code >= 400:
        result.status, result.error = "error", code or f"HTTP {resp.status_code}"
        return result
    try:
        result.data = resp.json()
    except ValueError:
        result.status, result.error = "error", "bad_json"
    return result


def search_by_imdb(imdb_id):
    return _get("/items", {"imdb": imdb_id})


def search_by_tmdb(tmdb_id):
    return _get("/items", {"tmdb": tmdb_id})


def get_item(item_id):
    return _get(f"/items/{int(item_id)}")


def get_topics():
    return _get("/topics")


def get_topic_categories():
    return _get("/topiccategories")


def get_topic_supercategories():
    return _get("/topicsupercategories")


def test_api_key(api_key):
    """One small request (the item types list) to see the key work."""
    return _get("/itemtypes", api_key=api_key)


def _items(data):
    if isinstance(data, dict):
        data = data.get("items") or data.get("results") or []
    return [item for item in (data or []) if isinstance(item, dict)]


def pick_match(data, kind, imdb_id=None, tmdb_id=None):
    """The one search result that is this title, or None. Only an item of the
    same type (movie or TV) whose IMDb id - or, for a TMDB search, whose
    tmdbId - is the same counts. Never a guess by name: TMDB uses the same
    numbers for movies and shows, so the type check matters."""
    want_type = ITEM_TYPE_NAMES.get(kind)
    for item in _items(data):
        if item.get("itemTypeName") != want_type:
            continue
        if imdb_id and str(item.get("imdbId") or "").lower() == str(imdb_id).lower():
            return item
        if tmdb_id is not None and _int(item.get("tmdbId")) == int(tmdb_id):
            return item
    return None


def slim_topics(item):
    """topicItemStats cut down to what Spool shows."""
    out = []
    for stat in (item or {}).get("topicItemStats") or []:
        topic_id = _int(stat.get("topicId"))
        if topic_id is None:
            continue
        out.append({
            "id": topic_id,
            "name": str(stat.get("topicName") or ""),
            "yes": _int(stat.get("yesSum")) or 0,
            "no": _int(stat.get("noSum")) or 0,
        })
    return out
