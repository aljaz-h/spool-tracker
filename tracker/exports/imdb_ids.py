"""Fills in the IMDb ids a Letterboxd or IMDb export needs (SPL-55).

Spool only has an IMDb id for a title that came from an IMDb or TV Time
import. TMDB's external_ids gives it for any title with a TMDB id: one request
per title, once - a title TMDB has no IMDb id for (or that has no TMDB id) is
marked checked so it is not asked about again. Only the titles this profile
actually has are looked up."""

import time

from tracker.integrations import tmdb

from .common import imdb_id, tmdb_id
from .kinds import ProfileData

CHECKED_KEY = "imdb_checked"
THROTTLE_SECONDS = 0.1  # well inside TMDB's request limits
STOP_AFTER_FAILURES = 5  # TMDB down or the key refused: stop rather than try every title


def profile_titles(profile, data=None):
    """Every distinct title in the profile's plays, ratings, Watchlist and lists."""
    data = data or ProfileData(profile)
    titles = {event.title_id: event.title for event in data.events}
    for item in data.watchlist:
        titles[item.title_id] = item.title
    for _wl, items in data.lists:
        for item in items:
            titles[item.title_id] = item.title
    for rating in data.season_ratings:
        titles[rating.title_id] = rating.title
    return titles


def missing(profile, data=None):
    """(without an IMDb id, of those that can still be looked up)."""
    without = [t for t in profile_titles(profile, data).values() if not imdb_id(t)]
    fillable = [t for t in without if tmdb_id(t) and not (t.external_ids or {}).get(CHECKED_KEY)]
    return len(without), len(fillable)


def _fillable(profile):
    return [
        t for t in profile_titles(profile).values()
        if not imdb_id(t) and tmdb_id(t) and not (t.external_ids or {}).get(CHECKED_KEY)
    ]


def fill(profile, sleep=time.sleep):
    """Looks each fillable title up. Returns {"found", "none", "failed", "stopped"}."""
    counts = {"found": 0, "none": 0, "failed": 0, "stopped": False}
    streak = 0
    for title in _fillable(profile):
        kind = tmdb.media_type_for(title)
        found = tmdb.get_external_ids(kind if kind in ("movie", "tv") else "tv", tmdb_id(title))
        if found is None:
            counts["failed"] += 1
            streak += 1
            if streak >= STOP_AFTER_FAILURES:
                counts["stopped"] = True
                break
            continue
        streak = 0
        external = dict(title.external_ids or {})
        imdb = found.get("imdb_id") or ""
        if imdb.startswith("tt"):
            external["imdb"] = imdb
            counts["found"] += 1
        else:
            counts["none"] += 1
        if found.get("tvdb_id") and not external.get("tvdb"):
            external["tvdb"] = found["tvdb_id"]
        external[CHECKED_KEY] = True
        title.external_ids = external
        title.save(update_fields=["external_ids"])
        sleep(THROTTLE_SECONDS)
    return counts
