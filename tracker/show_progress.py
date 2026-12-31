"""The title page's watch-progress card for a show or anime: how far through
the released episodes a profile is, the time already watched, the time
still to go, and the episode counts.

Only released episodes count - an episode that has not aired is neither in
the total nor in the time left. The numbers are worked out from the live
WatchEvents every time the card renders, so they follow a watch however it
arrived (a button here, Trakt, Simkl, Nuvio, the Scrobble API, an import).
"""

from django.db.models import Avg

from .models import Episode, MediaType, WatchEvent

DEFAULT_EPISODE_MINUTES = 45
DEFAULT_ANIME_EPISODE_MINUTES = 24


def numbered_straight_through(details):
    """True when TMDB numbers the episodes across all seasons (One Piece:
    S23E1180 in a 25-episode season), not from 1 in each season."""
    last = details.get("last_episode_to_air") or {}
    if not (last.get("season_number") and last.get("episode_number")):
        return False
    in_season = dict(details.get("seasons") or []).get(last["season_number"])
    return bool(in_season) and last["episode_number"] > in_season


def aired_episode_count(details):
    """How many episodes of a show have aired, from TMDB's season episode
    counts and its last aired episode (specials are not counted). A show
    with no last-aired episode that has ended counts all of its episodes;
    one that has not started counts none."""
    last = details.get("last_episode_to_air") or {}
    if last.get("season_number") and last.get("episode_number"):
        season_counts = dict(details.get("seasons") or [])
        before = sum(count for number, count in season_counts.items() if number < last["season_number"])
        # Some long anime (One Piece, Naruto Shippuden) are numbered straight
        # through on TMDB: the last aired episode is "S23E1180" in a 25-episode
        # season. That number already is the total; adding the earlier seasons
        # again would double it (0.208.2).
        if numbered_straight_through(details):
            listed = details.get("number_of_episodes") or 0
            return min(last["episode_number"], listed) if listed else last["episode_number"]
        return before + last["episode_number"]
    if (details.get("status") or "") in ("Ended", "Canceled"):
        return details.get("number_of_episodes") or 0
    return 0


def released_total(title, cached_only=False, api_key=None):
    """How many episodes of a show have been released, the same figure as the
    title page's progress bar (TMDB's cached season data, see
    aired_episode_count), or None when there is no reliable figure. Never the
    number of local Episode rows: those are only the episodes something has
    touched so far (a play, a calendar sync), so a 151-episode show can have
    100 of them. Callers show "86 episodes" without a total then, and never
    call a show finished from a count. cached_only answers from the cache
    alone (no TMDB request), for pages that list many shows at once."""
    from contextlib import nullcontext

    from .integrations import tmdb

    if title is None or title.media_type == MediaType.MOVIE:
        return None
    tmdb_id = (title.external_ids or {}).get("tmdb")
    if not tmdb_id:
        return None
    try:
        with tmdb.cache_only() if cached_only else nullcontext():
            details = tmdb.get_full_details("tv", tmdb_id, api_key=api_key)
    except Exception:
        return None
    if not details:
        return None
    return aired_episode_count(details) or None


def season_total(title, season, cached_only=True):
    """A season's episode count from TMDB (cached only by default), or None."""
    from contextlib import nullcontext

    from .integrations import tmdb

    tmdb_id = (title.external_ids or {}).get("tmdb") if title is not None else None
    if not tmdb_id or not season:
        return None
    try:
        with tmdb.cache_only() if cached_only else nullcontext():
            details = tmdb.get_tv_details(tmdb_id)
    except Exception:
        return None
    for s in (details or {}).get("seasons") or []:
        if s.get("season_number") == season:
            return s.get("episode_count") or None
    return None


def released_totals(titles):
    """{title_id: released_total} for many shows at once, cache only."""
    from .integrations import tmdb

    titles = [t for t in titles if t is not None]
    # One key lookup for the whole batch, not one InstanceConfig read per show
    # ("" when there is no key: the lookups then answer nothing without the DB).
    api_key = (tmdb._api_key() or "") if titles else ""
    return {t.pk: released_total(t, cached_only=True, api_key=api_key) for t in titles}


def _typical_minutes(title, details):
    if details.get("episode_runtime"):
        return details["episode_runtime"]
    local = Episode.objects.filter(title=title, runtime_minutes__isnull=False).aggregate(avg=Avg("runtime_minutes"))["avg"]
    if local:
        return round(local)
    return DEFAULT_ANIME_EPISODE_MINUTES if title.media_type == MediaType.ANIME else DEFAULT_EPISODE_MINUTES


ENDED_STATUSES = ("Ended", "Canceled")


def show_status(stored, complete, played):
    """0.215.2: the one rule for where a person is with a show, used by the
    title page's status button and its Household rows (they disagreed for a
    show without a known episode count, like a title TMDB removed).
    stored: their WatchProgress status or None. complete: True/False when the
    released total is known (everything out has been watched or not), None
    when it isn't. played: they have plays of it.
    Returns "dropped", "on_hold", "completed", "watching", "planned" or
    "not_started": a status they set to Dropped or On hold (SPL-60) always
    shows; with a known total the episodes decide; without one, the status
    they set."""
    if stored in ("dropped", "on_hold"):
        return stored
    if complete is None:
        if stored:
            return stored
        return "watching" if played else "not_started"
    if complete:
        return "completed"
    if played:
        return "watching"
    return "planned" if stored == "planned" else "not_started"


def build(profile, title, details):
    """{"percent", "watched", "total", "left", "watched_minutes",
    "left_minutes", "complete", "state"} or None when there is nothing to
    show (a movie, a title TMDB knows nothing about, or nothing aired yet).
    state is what the card says: "start" (nothing watched yet), "watching"
    (partway), "caught_up" (everything released is watched and the show is
    still airing) or "finished" (the same, and the show has ended or been
    cancelled - taken from TMDB's own status, never a toggle)."""
    if title.media_type == MediaType.MOVIE or not details or details.get("media_type") == "movie":
        return None
    total = aired_episode_count(details)
    if total <= 0:
        return None
    last = details.get("last_episode_to_air") or {}
    counts = dict(details.get("seasons") or [])
    rows = (
        WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=False, episode__season__gt=0)
        .values_list("episode__season", "episode__episode", "episode__runtime_minutes")
        .distinct()
    )
    typical = _typical_minutes(title, details)
    straight = numbered_straight_through(details)
    watched_minutes, seen = 0, set()
    for season, number, runtime in rows:
        key = (season, number)
        if key in seen:
            continue
        # Only released episodes: inside the season's known size, and not
        # beyond the last one that has aired.
        # (A show numbered straight through has S23E1170 in a 25-episode season.)
        if not straight and counts.get(season) is not None and number > counts[season]:
            continue
        if last.get("season_number") and (season, number) > (last["season_number"], last["episode_number"]):
            continue
        seen.add(key)
        watched_minutes += runtime or typical
    watched = min(len(seen), total)
    left = total - watched
    if watched == 0:
        state = "start"
    elif left:
        state = "watching"
    else:
        state = "finished" if (details.get("status") or "") in ENDED_STATUSES else "caught_up"
    return {
        "state": state,
        "percent": min(100, round(watched / total * 100)),
        "watched": watched,
        "total": total,
        "left": left,
        "watched_minutes": watched_minutes,
        "left_minutes": left * typical,
        "complete": left == 0,
    }
