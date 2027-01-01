"""Dashboard/Stats query helpers, kept out of views.py per
spool-django-handoff.md §5 ("compute in a model method or manager, not in
the template")."""

import contextvars
import logging
import operator
import re
import zoneinfo
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from functools import reduce

from django.conf import settings
from django.db.models import Count, Exists, F, Max, OuterRef, Q, Subquery, Sum
from django.db.models import Value
from django.db.models.functions import Coalesce, ExtractDay, ExtractHour, ExtractMonth, Replace
from django.template.defaultfilters import time as django_time_filter
from django.utils import timezone

from . import completion, household, instance_config, search_text, sittings
from .redact import redact as redact_secrets
from .integrations import tmdb
from .models import (
    DataLog,
    Episode,
    MediaType,
    Profile,
    Recommendation,
    ReleaseSchedule,
    Title,
    WatchEvent,
    WatchList,
    WatchListItem,
    WatchProgress,
)

logger = logging.getLogger(__name__)

# Dashboard/Stats computed-data cache - tracker/selectors.py had no caching
# at all before this (confirmed: every one of quick_stats/monthly_stats/
# stats_overview/watch_time_breakdown/genre_breakdown/release_year_breakdown/
# daily_breakdown/daily_average/peak_hours/badges/
# up_next recomputed from the DB on every single request). None of these are
# expensive N+1 patterns individually (each is a handful of indexed
# aggregate queries), but a Stats page load alone costs ~15-20 round trips
# that a short TTL turns into ~0 on repeat visits within the window.
#
# DASHBOARD_STATS_TTL (5 min) for Dashboard-only data; STATS_PAGE_TTL
# (15 min) for the heavier Stats-page-only panels - both land inside the
# spec's own suggested "computed dashboard data: 2-10 min" / "profile
# statistics: 5-30 min" ranges. taste_compatibility uses STATS_PAGE_TTL
# too but is deliberately left out of invalidate_profile_stats_cache below
# (see its own docstring) - TTL alone is the correctness story there.
DASHBOARD_STATS_TTL = 300
STATS_PAGE_TTL = 900


def _cache_get_or_set(key, ttl, compute):
    """Cache-aside with the same resilience shape tmdb.py/tenrai.py already
    use for their own external-API caches (try/except around cache I/O, so
    an unreachable Redis degrades to "no caching" rather than a broken
    page) - applied here to computed (DB-only, not external-API) data.
    Not stale-while-revalidate: unlike an external API call, recomputing
    on a cache miss costs single-digit milliseconds, so a plain short TTL
    gets the same practical effect (near-zero DB load on repeat visits)
    without the extra machinery of tracking in-flight refreshes."""
    from django.core.cache import cache

    # Stats keys carry the title-metadata generation beside the value, so
    # new genres, countries or cast on a title (attach_genres,
    # attach_reports_metadata) show at once instead of after the TTL.
    gen = title_meta_generation() if key.startswith("stats:") else None
    try:
        cached = cache.get(key)
    except Exception:
        logger.warning("Stats cache read failed for %s, continuing without cache", key, exc_info=True)
        cached = None
    if gen is None:
        if cached is not None:
            return cached
    elif isinstance(cached, _StatsEntry) and cached.gen == gen:
        return cached.value
    value = compute()
    try:
        cache.set(key, value if gen is None else _StatsEntry(gen, value), ttl)
    except Exception:
        logger.warning("Stats cache write failed for %s, continuing without cache", key, exc_info=True)
    return value


class _StatsEntry(tuple):
    """(generation, value) for a stats cache key; see _cache_get_or_set."""

    def __new__(cls, gen, value):
        return super().__new__(cls, (gen, value))

    def __getnewargs__(self):
        return (self[0], self[1])

    gen = property(lambda self: self[0])
    value = property(lambda self: self[1])


TITLE_META_GEN_KEY = "stats:title_meta_gen"


def title_meta_generation():
    """A value that changes whenever stored title metadata changes. 0 when
    the cache can't be read, which only means no early refresh."""
    from django.core.cache import cache

    try:
        return cache.get(TITLE_META_GEN_KEY) or 0
    except Exception:
        return 0


def bump_title_meta_generation():
    """Called by models.attach_genres / attach_reports_metadata."""
    import time

    from django.core.cache import cache

    try:
        cache.set(TITLE_META_GEN_KEY, time.time_ns(), None)
    except Exception:
        logger.warning("Could not bump the title metadata generation", exc_info=True)


def invalidate_profile_stats_cache(profile_id):
    """Called from the WatchEvent post_save/post_delete signal
    (tracker/apps.py TrackerConfig.ready) - the single source of truth for
    "this profile's watch history changed." Every production WatchEvent
    write (mark/unmark watched, bulk season/show catch-up, History
    deletes, CSV import, Trakt/Simkl/Nuvio/webhook sync) goes through
    WatchEvent.objects.create() or a queryset .delete() - both fire this
    signal once a receiver is connected (Django disables the fast-delete
    SQL-only path automatically whenever a pre_delete/post_delete receiver
    exists for the model), so nothing needs to be touched at each of those
    call sites individually.

    Keys are enumerated explicitly rather than wildcarded - Django's
    built-in RedisCache backend (unlike the third-party django-redis
    package) has no delete_pattern, and the set of distinct parametrized
    variants actually called in production is small and fixed (confirmed
    against every real call site: genre_breakdown's 3 media types × 2
    metrics, up_next's limit=4, daily_breakdown/daily_average's days=7).
    monthly_stats/on_this_day's keys include today's date (see their own
    wrappers) since their tests call them directly with an explicit
    `today=`, not just through the Dashboard view - today's own date is
    recomputed here rather than passed in, since production never calls
    them with anything else."""
    from django.core.cache import cache

    today = timezone.localdate().isoformat()
    keys = [
        f"stats:quick:{profile_id}",
        f"nav:counts:{profile_id}",
        f"stats:monthly:v2:{profile_id}:{today}",
        f"stats:on_this_day:{profile_id}:{today}:8",
        f"stats:overview:{profile_id}",
        f"stats:watch_time:{profile_id}",
        f"stats:release_years:{profile_id}",
        f"stats:daily_breakdown:v2:{profile_id}:7",
        f"stats:daily_average:{profile_id}:7",
        f"stats:peak_hours:{profile_id}",
        f"stats:up_next:v2:{profile_id}:4",
        f"stats:extras:v2:{profile_id}:{today}",
    ] + [
        f"stats:extras:v4:{profile_id}:{period}:{today}" for period in ("30d", "year", "all")
    ] + [
        f"stats:genre:{profile_id}:{mt}:{metric}{suffix}"
        for mt in (MediaType.MOVIE, MediaType.TV, MediaType.ANIME, None)
        for metric in ("items", "duration")
        for suffix in ("", ":30d", ":year")
    ]
    try:
        cache.delete_many(keys)
    except Exception:
        logger.warning("Stats cache invalidation failed for profile %s", profile_id, exc_info=True)
    # 0.219.0: every cached Wrapped page of the profile (one key per period).
    from .wrapped.page import bump_generation

    bump_generation(profile_id)

# Settings' Logs tab Action Type filter - each bucket is (key, label,
# matching DataLog.Action values). "sync" is special: None means "match
# SyncLog rows instead of DataLog" (see combined_logs below), since
# SyncLog has no "action" of its own to bucket - every row in it already
# is one kind of action (a sync run). "connect" deliberately groups all
# three provider-specific *_CONNECT actions into one pill, matching how
# the panel shows one "Connect" option, not three.
LOG_ACTION_TYPES = [
    ("sync", "Sync", None),
    (
        "connect",
        "Connect",
        [
            DataLog.Action.TRAKT_CONNECT,
            DataLog.Action.SIMKL_CONNECT,
            DataLog.Action.NUVIO_CONNECT,
            DataLog.Action.WETRAKR_CONNECT,
            DataLog.Action.TMDB_CONNECT,
            DataLog.Action.MAL_CONNECT,
            DataLog.Action.ANILIST_CONNECT,
            DataLog.Action.KITSU_CONNECT,
        ],
    ),
    ("disconnect", "Disconnect", [DataLog.Action.DISCONNECT]),
    ("import", "Import", [DataLog.Action.IMPORT]),
    ("export", "Export", [DataLog.Action.EXPORT]),
    ("fill_imdb_ids", "Fill IMDb IDs", [DataLog.Action.FILL_IMDB_IDS]),
    ("backup", "Automatic Backup", [DataLog.Action.BACKUP]),
    ("merge_duplicates", "Merge Duplicates", [DataLog.Action.MERGE_DUPLICATES]),
    ("backfill_posters", "Backfill Posters", [DataLog.Action.BACKFILL_POSTERS]),
    ("backfill_genres", "Backfill Genres", [DataLog.Action.BACKFILL_GENRES]),
    ("backfill_completion", "Backfill Completion", [DataLog.Action.BACKFILL_COMPLETION]),
    ("backfill_rewatches", "Backfill Rewatches", [DataLog.Action.BACKFILL_REWATCHES]),
    ("reclassify_anime", "Reclassify Anime", [DataLog.Action.RECLASSIFY_ANIME]),
    ("release_sync", "Release Sync", [DataLog.Action.RELEASE_SYNC]),
    ("release_notifications", "Release Notifications", [DataLog.Action.RELEASE_NOTIFICATIONS]),
    ("watchlist_stale", "Watchlist Reminders", [DataLog.Action.WATCHLIST_STALE]),
    ("update_check", "Update Check", [DataLog.Action.UPDATE_CHECK]),
    ("log_retention", "Log Retention", [DataLog.Action.LOG_RETENTION]),
]
_LOG_ACTION_TYPE_VALUES = {key: values for key, _label, values in LOG_ACTION_TYPES}

# Settings' Logs tab, grouped view: every entry belongs to one category and a
# category folds into one collapsible run per local day (account syncs also per
# profile and provider; manual actions stay single rows).
#   nightly - the beat jobs in tracker/scheduling.py, in the order they run
#   hourly  - the MDBList refresh
#   syncs   - SyncLog rows (Trakt / Simkl / Nuvio / WeTrakr ...)
#   manual  - everything else (imports, exports, connects, backfills ...)
LOG_CATEGORIES = [
    ("nightly", "Nightly"),
    ("syncs", "Syncs"),
    ("hourly", "Hourly"),
    ("manual", "Manual"),
]
_LOG_CATEGORY_KEYS = {key for key, _label in LOG_CATEGORIES}
# The nightly maintenance run, as (DataLog action, label) in the order the jobs
# fire (03:00 to 04:30). A night with no row for one of these shows it as "not
# run", so a job that silently stopped is a gap in the list rather than an
# absence nobody sees.
NIGHTLY_JOBS = [
    (DataLog.Action.RELEASE_SYNC, "Release Sync"),
    (DataLog.Action.RELEASE_NOTIFICATIONS, "Release Notifications"),
    (DataLog.Action.UPDATE_CHECK, "Update Check"),
    (DataLog.Action.WATCHLIST_STALE, "Watchlist Reminders"),
    (DataLog.Action.LOG_RETENTION, "Log Retention"),
    (DataLog.Action.RECLASSIFY_ANIME, "Reclassify Anime"),
]
_NIGHTLY_ACTIONS = {action for action, _label in NIGHTLY_JOBS}
# The last nightly job is scheduled at 04:30; an hour after that, a job with no
# log row counts as missed (before it, the night may simply not be over).
NIGHTLY_GRACE = time(5, 30)


def _distinct_watch_dates(profile):
    """One row per distinct watched date, deduped at the database level
    (.distinct()) rather than fetching one row per WatchEvent and
    deduping in Python via set() - a profile with years of near-daily
    watching has far fewer distinct days than events (confirmed: 25k
    events, ~1-1.5k distinct days in practice), so this cuts both the
    rows transferred and the Python-side work for both streak functions
    below.

    .order_by() is what makes the .distinct() work: WatchEvent's default
    ordering (-watched_at) would otherwise be added to the SELECT DISTINCT,
    and every event is then its own distinct row - the same day listed once per
    watch, which also broke _longest_streak_from_dates (a second watch on a day
    read as a gap)."""
    # 0.219.0: the day in the profile's own time zone (wrapped/numbers.py),
    # not whichever zone happens to be active: the badge job runs without
    # one (the server's), a page view with the profile's, and Wrapped used
    # the profile's, so the same history could give different streaks.
    from .wrapped.numbers import local_days

    return local_days(profile)


def _streak_from_dates(dates, today=None):
    """Counts backward from the most recent day that's still "alive" -
    today itself if it already has a watch, otherwise yesterday (today
    isn't over yet, so not having watched something *yet* today isn't a
    missed day). Anchoring unconditionally to today (the previous
    version) meant the streak reported 0 for anyone who simply hadn't
    watched anything yet on a given day, even with an unbroken run
    through yesterday - confirmed as a real user-reported bug, not just
    a hypothetical edge case. Only two genuinely missed days in a row
    (nothing today or yesterday) actually breaks the streak now."""
    date_set = set(dates)
    today = today or timezone.localdate()
    day = today if today in date_set else today - timedelta(days=1)
    current = 0
    while day in date_set:
        current += 1
        day -= timedelta(days=1)
    return current


def _longest_streak_from_dates(dates):
    from .wrapped.numbers import longest_run

    return longest_run(dates).days


def _profile_today(profile):
    from .wrapped.entries import profile_tz

    return timezone.now().astimezone(profile_tz(profile)).date()


def current_streak(profile):
    return _streak_from_dates(_distinct_watch_dates(profile), _profile_today(profile))


def longest_streak(profile):
    return _longest_streak_from_dates(_distinct_watch_dates(profile))


def streaks(profile):
    """current_streak()/longest_streak() combined off a single query -
    quick_stats()/stats_overview() both need both values together and
    previously called the two functions separately, each re-fetching and
    re-deduping the same distinct-dates data."""
    dates = _distinct_watch_dates(profile)
    return _streak_from_dates(dates, _profile_today(profile)), _longest_streak_from_dates(dates)


def continue_watching(profile, media_types=None, limit=8, title_id=None):
    """See _continue_watching. Each TMDB season outline, and the AniFiller
    bundle, is read from the cache once per call (a show's next-episode walk
    and its row share them)."""
    from .integrations import anifiller

    with tmdb.season_outlines_memo(), anifiller.bundle_memo():
        return _continue_watching(profile, media_types=media_types, limit=limit, title_id=title_id)


def _continue_watching(profile, media_types=None, limit=8, title_id=None):
    """title_id scopes this to just one title's own Watching-card state
    (views._watching_card_oob's own use, refreshing one poster card after
    a watch/unwatch action) instead of recomputing every in-progress
    show's full card (TMDB show-details batch included) just to pick one
    out of the result - confirmed via django-silk as a real contributor
    to episode_mark_watched's own query count on a profile with several
    shows in progress. Every batched query/TMDB call below the initial
    queryset naturally narrows to match, with no other change needed."""
    items = []
    qs = WatchProgress.objects.filter(profile=profile, status=WatchProgress.Status.WATCHING)
    if media_types:
        qs = qs.filter(title__media_type__in=media_types)
    if title_id is not None:
        qs = qs.filter(title_id=title_id)
    qs = qs.select_related("title", "current_episode").order_by("-last_activity_at", "-updated_at")
    if limit:
        qs = qs[:limit]
    progresses = list(qs)

    # Non-movie titles in this Watching list need all known episodes so the
    # caption can cover the complete show rather than only the current season.
    non_movie_progresses = [p for p in progresses if p.title.media_type != MediaType.MOVIE]
    non_movie_title_ids = [p.title_id for p in non_movie_progresses]

    # One shared thread pool for every non-movie row's own TMDB show-details
    # call, instead of one blocking call after another - same pattern
    # recommended_for_you_batch already uses, for the same reason: on a
    # cold cache, N serial TMDB round-trips before this page can render is
    # the difference between "loads in under a second" and "loads in N
    # seconds" - confirmed live via django-silk against a real Dashboard
    # request (9.6s overall, most of it here) with several in-progress shows.
    tmdb_id_by_title_id = {}
    for p in non_movie_progresses:
        tmdb_id = p.title.external_ids.get("tmdb") if p.title.external_ids else None
        if tmdb_id:
            tmdb_id_by_title_id[p.title_id] = tmdb_id
    show_details_cache = {}
    if tmdb_id_by_title_id:
        # Resolved once, sequentially, on this thread and passed into every
        # worker below - see get_tv_details'/_list_request's own docstrings
        # for why the worker threads must never each resolve this
        # independently (InstanceConfig.load() isn't safe to hit
        # concurrently - confirmed by a real "database table is locked"
        # error under SQLite before this fix).
        # Already-cached shows in one cache round trip (a big history has a
        # hundred or more in progress); only the rest go to the thread pool.
        cached = tmdb.cached_tv_details_many(set(tmdb_id_by_title_id.values()))
        missing = {}
        for title_id, tmdb_id in tmdb_id_by_title_id.items():
            if tmdb_id in cached:
                show_details_cache[title_id] = cached[tmdb_id]
            else:
                missing[title_id] = tmdb_id
        if missing:
            api_key = instance_config.get_tmdb_api_key()
            with ThreadPoolExecutor(max_workers=len(missing)) as executor:
                future_to_title_id = {
                    # copy_context: tmdb.cache_only() (the Dashboard) must reach the workers.
                    executor.submit(contextvars.copy_context().run, tmdb.get_tv_details, tmdb_id, api_key): title_id
                    for title_id, tmdb_id in missing.items()
                }
                for future, title_id in future_to_title_id.items():
                    show_details_cache[title_id] = future.result()
        # The next-episode walk below reads season lists one at a time;
        # fetch the ones it will need from the cache in one round trip
        # (an anime's every season, for its absolute numbers, else the
        # seasons from the stored episode's on).
        wanted = []
        for p in non_movie_progresses:
            tmdb_id = tmdb_id_by_title_id.get(p.title_id)
            details = show_details_cache.get(p.title_id) or {}
            if not tmdb_id:
                continue
            first = 1 if p.title.media_type == MediaType.ANIME or not p.current_episode else p.current_episode.season
            for s in details.get("seasons") or []:
                number = s.get("season_number")
                if number and number >= first:
                    wanted.append((tmdb_id, number))
        tmdb.prefetch_season_outlines(wanted)
    watched_episodes_by_title = {}
    if non_movie_title_ids:
        watched_episodes_by_title = dict(
            WatchEvent.objects.filter(profile=profile, title_id__in=non_movie_title_ids, episode__isnull=False)
            .values_list("title_id")
            .annotate(n=Count("episode", distinct=True))
            .order_by()
        )

    # One query for every non-movie row's own show's full episode table
    # (season, episode, runtime_minutes), instead of one per row -
    # dashboard calls this with limit=None (the full Watching list), so a
    # per-row query would scale with how many shows a profile has in
    # progress. Grouped in Python into {(title_id, season): [(episode,
    # runtime_minutes), ...]} rather than a .annotate(Count()) aggregate,
    # since this needs more than the per-season episode count below
    # (season_totals) - also the season finale check (last known episode
    # number in the season) and the remaining-runtime sum for the caption,
    # neither of which a plain COUNT() gives up.
    episodes_by_season = {}
    if non_movie_title_ids:
        rows = Episode.objects.filter(title_id__in=non_movie_title_ids).values(
            "title_id", "season", "episode", "runtime_minutes"
        )
        for r in rows:
            episodes_by_season.setdefault((r["title_id"], r["season"]), []).append(
                (r["episode"], r["runtime_minutes"] or 0)
            )

    # One batched query for every row's current_episode's own play count
    # (episode_watched_button.html's ×N badge) instead of one WatchEvent
    # query per row - episode_id is globally unique across titles, so a
    # plain __in is safe without also filtering by title.
    current_episode_ids = [p.current_episode_id for p in progresses if p.current_episode_id]
    watch_counts_by_episode = {}
    if current_episode_ids:
        watch_counts_by_episode = dict(
            WatchEvent.objects.filter(profile=profile, episode_id__in=current_episode_ids)
            .values_list("episode_id")
            .annotate(n=Count("id"))
            .order_by()
        )

    # Shared across every row below (not per-row) - see
    # _episode_still_and_name's own docstring for why.
    season_cache = {}

    # Every in-progress show's episode plays, in one query: the next episode
    # is worked out from them (completion.resolve_current_episode).
    plays_by_title = defaultdict(list)
    if non_movie_title_ids:
        for title_id, s, e, at in WatchEvent.objects.filter(
            profile=profile, title_id__in=non_movie_title_ids, episode__isnull=False
        ).values_list("title_id", "episode__season", "episode__episode", "watched_at"):
            plays_by_title[title_id].append((s, e, at))

    # Walking past watched episodes (below) needs every in-progress show's
    # per-episode play counts and its local episodes. Both are loaded once
    # for all shows, the first time any row needs them, instead of two
    # queries per show (which grew with the number of shows in progress).
    walk = {}

    def _walk_data():
        if not walk:
            counts = defaultdict(dict)
            for title_id, episode_id, n in (
                WatchEvent.objects.filter(profile=profile, episode__title_id__in=non_movie_title_ids)
                .values_list("episode__title_id", "episode_id")
                .annotate(n=Count("id"))
                .order_by()
            ):
                counts[title_id][episode_id] = n
            episodes = defaultdict(list)
            for e in Episode.objects.filter(title_id__in=non_movie_title_ids).order_by("title_id", "season", "episode"):
                episodes[e.title_id].append(e)
            walk["counts"], walk["episodes"] = counts, episodes
        return walk

    for progress in progresses:
        title = progress.title
        season = episode_number = episode_name = still_url = None
        is_season_finale = False
        watch_count = 0
        # The card footer's own two labels (poster_card.html): "left" is the
        # remaining-episode count, "In progress" when there's none to show
        # (a movie, or a show with no episode totals); "time" is the
        # remaining runtime in short form, "" when unknown.
        status_label, time_left = "In progress", ""
        eps_left = None  # a show's episodes left, for the card's "9 left, 24m"
        if title.media_type == MediaType.MOVIE:
            # Landscape still for the Watching row's own card (same
            # treatment a show's episode still gets) - a movie has no
            # per-scene still, so its own TMDB backdrop is the closest
            # equivalent; falls back to the poster (object-cover crops
            # it rather than stretching, same as a show with no still)
            # when there's no tmdb_id or TMDB has nothing for it.
            tmdb_id = title.external_ids.get("tmdb") if title.external_ids else None
            details = tmdb.get_full_details("movie", tmdb_id) if tmdb_id else None
            still_url = (details.get("backdrop_url") if details else None) or title.poster_url or None
            # The player's own reported length wins (it's what the position
            # is measured against), then the stored runtime, then TMDB's -
            # the title page shows TMDB's, and Title.runtime_minutes is only
            # filled in once something is actually watched.
            total_seconds = (
                progress.duration_seconds
                or (title.runtime_minutes or 0) * 60
                or ((details.get("runtime") or 0) * 60 if details else 0)
            )
            percent = min(100, round(progress.position_seconds / total_seconds * 100)) if total_seconds else 0
            if total_seconds:
                remaining = max(0, total_seconds // 60 - progress.position_seconds // 60)
                caption = f"{remaining} min left"
                time_left = format_duration(remaining) if remaining else ""
            else:
                caption = "In progress"
        else:
            ep = progress.current_episode
            percent, caption = 0, "In progress"
            title_plays = plays_by_title.get(title.id, [])
            if ep or any(p[0] for p in title_plays):
                # An anime's filler and recap episodes are optional: the card
                # points at the next canon episode, and an anime whose canon
                # episodes are all watched is completed and leaves the row.
                filler_keys = completion.filler_episode_keys(title, show_details_cache.get(title.id))
                if filler_keys:
                    # Every row here is WATCHING, and the watched episodes
                    # come from the batched walk data: no query per anime.
                    data = _walk_data()
                    title_counts = data["counts"].get(title.id, {})
                    watched_keys = {
                        (e.season, e.episode) for e in data["episodes"].get(title.id, []) if title_counts.get(e.id)
                    }
                    if completion.mark_canon_complete(
                        profile, title, show_details_cache.get(title.id), watched_keys=watched_keys, known_watching=True
                    ):
                        continue
                # The next episode: the first aired, unwatched one after the
                # last one watched, from TMDB's season lists (the same answer
                # the show page, search, schedule and Up next give). A stored
                # guess that is wrong is corrected here (the Watching row
                # only; no play is touched). Inside tmdb.cache_only() with
                # nothing cached, the stored episode stays until the full
                # request answers.
                stored_id = progress.current_episode_id
                resolved, changed = completion.resolve_current_episode(
                    profile, title, progress, title_plays, show_details_cache.get(title.id), filler_keys
                )
                if resolved is None:
                    # Nothing aired is left (or no answer yet): the last
                    # episode watched, as before, else the stored one. A
                    # stored episode that isn't it (one not aired yet) is
                    # cleared back to it.
                    anchor, _done = completion.watch_anchor(title_plays)
                    last = next(
                        (e for e in _walk_data()["episodes"].get(title.id, []) if (e.season, e.episode) == anchor),
                        None,
                    )
                    if changed and last is not None:
                        WatchProgress.objects.filter(pk=progress.pk).update(
                            current_episode=last, position_seconds=0, duration_seconds=None
                        )
                    resolved = last or ep
                elif changed:
                    # A player's position belonged to the old episode.
                    WatchProgress.objects.filter(pk=progress.pk).update(
                        current_episode=resolved, position_seconds=0, duration_seconds=None
                    )
                ep = resolved
                if ep.id == stored_id:
                    watch_count = watch_counts_by_episode.get(ep.id, 0)
                else:
                    watch_count = _walk_data()["counts"].get(title.id, {}).get(ep.id, 0)
                season, episode_number = ep.season, ep.episode
                still_url, episode_name = _episode_still_and_name(title, ep, season_cache)

                # TMDB's own season data (already fetched by
                # _episode_still_and_name above, cached 6h - no extra
                # call) is the source of truth for total_eps/is_season_finale/
                # remaining_minutes when available, same reasoning
                # episode_totals_for_group's own docstring gives for
                # preferring TMDB over local Episode rows: this show's
                # local Episode table only has whatever's been synced
                # (watched, or touched by a calendar sync) so far, not
                # necessarily the season's full, real episode list - a
                # profile only two episodes into a 21-episode season
                # could otherwise see "Season Finale" on episode 2 just
                # because no later episode has ever been synced locally
                # yet. Falls back to the local table (episodes_by_season)
                # only when there's no tmdb_id or TMDB has nothing for
                # this season.
                tmdb_id = title.external_ids.get("tmdb") if title.external_ids else None
                season_data = season_cache.get((tmdb_id, ep.season)) if tmdb_id else None
                if season_data and season_data.get("episodes"):
                    tmdb_episodes = [
                        (e["episode_number"], e.get("runtime") or 0) for e in season_data["episodes"]
                    ]
                    total_eps = len(tmdb_episodes)
                    last_known_episode = max(n for n, _ in tmdb_episodes)
                else:
                    # No TMDB season data: the local rows are not the whole
                    # season, so no total, percent or "season finale" (0.208.2).
                    tmdb_episodes = episodes_by_season.get((title.id, ep.season), [])
                    total_eps = 0
                    last_known_episode = 0

                if total_eps:
                    # Its place in the season, not its number: One Piece's S23E1170
                    # is the 15th of 25 (TMDB numbers it straight through).
                    numbers = sorted(n for n, _ in tmdb_episodes)
                    place = numbers.index(ep.episode) + 1 if ep.episode in numbers else ep.episode
                    percent = min(100, round(place / total_eps * 100))
                    is_season_finale = ep.episode >= last_known_episode

                    # Calculate total episodes/time left for the ENTIRE show,
                    # not just the current season. Use TMDB's show-level
                    # number_of_episodes and typical episode_run_time.
                    show_details = show_details_cache.get(title.id)
                    watched_total = watched_episodes_by_title.get(title.id, 0)
                    if show_details and show_details.get("number_of_episodes"):
                        total_show_eps = show_details["number_of_episodes"]
                        remaining_show_eps = max(total_show_eps - watched_total, 0)
                        percent = min(100, round(watched_total / total_show_eps * 100)) if total_show_eps else 0
                        caption = f"{remaining_show_eps}E left"
                        status_label = caption
                        eps_left = remaining_show_eps
                        typical_runtime = show_details.get("episode_run_time")
                        if typical_runtime and remaining_show_eps:
                            remaining_minutes = remaining_show_eps * typical_runtime
                            time_left = format_duration(remaining_minutes)
                            caption += f", {format_duration(remaining_minutes)} remaining"
                    else:
                        # Fallback: season-only remaining (original behavior)
                        remaining_eps = max(total_eps - ep.episode, 0)
                        remaining_minutes = sum(rt for n, rt in tmdb_episodes if n > ep.episode)
                        caption = f"{remaining_eps}E left"
                        status_label = caption
                        eps_left = remaining_eps
                        if remaining_minutes:
                            time_left = format_duration(remaining_minutes)
                            caption += f", {format_duration(remaining_minutes)} remaining"
                else:
                    caption = f"S{ep.season}E{ep.episode}"

                # The card shows how far through THIS episode you are (the
                # show-wide progress lives on the title page): the position
                # Nuvio reported, over the episode's own runtime. The
                # position only applies while the displayed episode is the
                # one it was reported for - once it has advanced to the next
                # unwatched episode that one starts at 0%.
                ep_minutes = (
                    (progress.duration_seconds / 60 if progress.current_episode_id == ep.id and progress.duration_seconds else 0)
                    or dict(tmdb_episodes).get(ep.episode)
                    or ep.runtime_minutes
                    or (show_details_cache.get(title.id) or {}).get("episode_run_time")
                    or 0
                )
                position_min = progress.position_seconds / 60 if progress.current_episode_id == ep.id else 0
                if ep_minutes:
                    percent = min(100, round(position_min / ep_minutes * 100))
                    time_left = format_duration(max(0, round(ep_minutes - position_min)))
                else:
                    percent, time_left = 0, ""
        # season/episode_number (None for a movie, or a show with no
        # current_episode yet) let poster_card.html deep-link straight to
        # this episode (?season=N#episode-N-M) instead of just the
        # title's own page - see title_episodes.html's own episode-card
        # ids and app.css's :target styling for the other half of this.
        # still_url/is_season_finale/watch_count are the Watching row's
        # own landscape-card fields (poster_card.html) - still_url is set
        # for every item here (a movie's own backdrop, a resolved show's
        # episode still, or a plain poster fallback for either), but
        # episode_name/is_season_finale/watch_count stay their defaults
        # for a movie or a show with no current_episode resolved yet
        # (current_episode is only ever populated by a Nuvio/scrobble-
        # reported resume position, not by the in-app "mark episode
        # watched" button - see WatchProgress's own field comment) -
        # poster_card.html's own bottom action bar branches on season
        # specifically to tell those apart, not on still_url.
        items.append(
            {
                "title": title,
                "percent": percent,
                "caption": caption,
                "status_label": status_label,
                "time_left": time_left,
                # The card's right-hand text on hover (poster_card.html): a
                # show's episodes left and this episode's time left ("9 left,
                # 24m"), a movie's time left ("1h 14m left"); no percent.
                "cw_meta": (
                    ", ".join(x for x in (f"{eps_left} left", time_left) if x)
                    if eps_left is not None
                    else (f"{time_left} left" if time_left else "")
                ),
                "season": season,
                "episode_number": episode_number,
                "episode_name": episode_name,
                "still_url": still_url,
                "is_season_finale": is_season_finale,
                "watch_count": watch_count,
            }
        )
    return items


def _time_format_str(profile):
    """Django template `time` filter format string for this profile's
    12h/24h preference - same helper as views._time_format_str (not
    imported from there to avoid a views<->selectors circular import;
    it's a one-line mirror, keep both in sync if this ever changes)."""
    return "H:i" if profile and profile.time_format == Profile.TimeFormat.H24 else "g:i A"


def _when_label(release_date):
    d = timezone.localtime(release_date).date()
    delta = (d - timezone.localdate()).days
    if delta == 0:
        return "TODAY"
    if delta == 1:
        return "TOMORROW"
    if delta < 7:
        return d.strftime("%a").upper()
    return f"{d.strftime('%b').upper()} {d.day}"


def episode_range_caption(episodes):
    """Caption for 2+ episodes of the same title releasing on the same
    day (e.g. a full-season drop) - "Season 4, Episode 1-3" when the
    numbers are contiguous, a comma list when they aren't, and an
    explicit S/E per episode in the (rare) case they span more than one
    season. Not underscore-prefixed - notifications.generate_release_notifications
    reuses this too, so its release-drop notifications read the same way
    as the dashboard's own Up Next card."""
    episodes = sorted(episodes, key=lambda e: (e.season, e.episode))
    if len({e.season for e in episodes}) > 1:
        return ", ".join(f"S{e.season}E{e.episode}" for e in episodes)
    numbers = [e.episode for e in episodes]
    season = episodes[0].season
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"Season {season}, Episode {numbers[0]}-{numbers[-1]}"
    return f"Season {season}, Episodes " + ", ".join(str(n) for n in numbers)


def up_next(profile, limit=3):
    """Dashboard's "Up Next" card. Matches calendar_releases()'s default
    scope - any WatchProgress status, or plain watch history, not just
    WATCHING (see calendar_releases()'s docstring for why WATCHING alone
    isn't enough in practice). The profile's titles are matched with
    IN (subquery), not a join: WatchEvent has a row per episode watched,
    so joining through it matched the same ReleaseSchedule row once per
    watch event and needed .distinct() to fold them back.

    Each show is listed once, on its next release day. Multiple episodes
    of the same title releasing on that day (a full-season drop) are collapsed into a single card with a
    "xN" count and an episode-range caption, instead of one card per
    episode eating the whole limit - fetches limit * _FETCH_MULTIPLIER
    raw rows before grouping so a same-day batch doesn't starve later
    titles out of the final limit slots."""

    def _compute():
        _FETCH_MULTIPLIER = 20
        # The profile's titles as IN (subquery) rather than a join through
        # WatchEvent: the join matched every release once per watched
        # episode and then needed DISTINCT over every selected column to
        # fold them back (~40ms live, 0.213.0). The subqueries can't
        # multiply rows, so no DISTINCT. "id" breaks release_date ties so
        # the order is stable.
        qs = (
            ReleaseSchedule.objects.filter(
                Q(title_id__in=WatchProgress.objects.filter(profile=profile).values("title_id"))
                | Q(title_id__in=WatchEvent.objects.filter(profile=profile).values("title_id")),
                release_date__gte=timezone.now(),
            )
            .exclude(release_type=ReleaseSchedule.ReleaseType.DIGITAL_RELEASE)
            # SPL-60: a show put On hold waits until it is resumed.
            .exclude(title_id__in=WatchProgress.objects.filter(
                profile=profile, status=WatchProgress.Status.ON_HOLD).values("title_id"))
            .select_related("title", "episode")
            .order_by("release_date", "id")[: limit * _FETCH_MULTIPLIER]
        )
        groups = []
        group_index = {}
        shown = set()
        for rs in qs:
            key = (rs.title_id, timezone.localtime(rs.release_date).date())
            if key in group_index:
                groups[group_index[key]]["episodes"].append(rs.episode)
            elif rs.title_id in shown:
                # Each show once: its next release day only (0.208.0).
                continue
            else:
                shown.add(rs.title_id)
                group_index[key] = len(groups)
                groups.append(
                    {
                        "title": rs.title,
                        "release_date": rs.release_date,
                        # Taken from whichever row happened to be grouped
                        # first, same as release_date itself already is -
                        # a batch-dropped group's displayed time is "when
                        # the drop happens," not an aggregate.
                        "has_exact_time": rs.has_exact_time,
                        "release_type_display": rs.get_release_type_display(),
                        "episodes": [rs.episode] if rs.episode else [],
                    }
                )

        time_format_str = _time_format_str(profile)
        items = []
        for group in groups[:limit]:
            episodes = group["episodes"]
            if len(episodes) > 1:
                caption = episode_range_caption(episodes)
            elif episodes:
                caption = f"Season {episodes[0].season}, Episode {episodes[0].episode}"
            else:
                caption = group["release_type_display"]
            items.append(
                {
                    "title": group["title"],
                    "caption": caption,
                    "when": _when_label(group["release_date"]),
                    # TVmaze-sourced exact airtime (see release_sync.py) in
                    # this profile's own 12h/24h preference, or None for
                    # the (current majority) TMDB-date-only case - see
                    # dashboard.html's own use of this next to "when".
                    "exact_time": (
                        django_time_filter(timezone.localtime(group["release_date"]), time_format_str)
                        if group["has_exact_time"]
                        else None
                    ),
                    "count": len(episodes) or 1,
                    # The Dashboard tile's short forms (mockup 01): "S2E3"
                    # for one episode, and the local release day.
                    "short_caption": (
                        f"S{episodes[0].season}E{episodes[0].episode}" if len(episodes) == 1 else caption
                    ),
                    "day": timezone.localtime(group["release_date"]).date(),
                }
            )
        return items

    return _cache_get_or_set(f"stats:up_next:v2:{profile.id}:{limit}", DASHBOARD_STATS_TTL, _compute)


def quick_stats(profile):
    def _compute():
        year = timezone.localdate().year
        movies_this_year = WatchEvent.objects.filter(
            profile=profile, title__media_type=MediaType.MOVIE, watched_at__year=year
        ).count()
        shows_completed = WatchProgress.objects.filter(
            profile=profile,
            status=WatchProgress.Status.COMPLETED,
            title__media_type__in=[MediaType.TV, MediaType.ANIME],
        ).count()
        total_minutes = (
            WatchEvent.objects.filter(profile=profile).aggregate(
                total=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0))
            )["total"]
            or 0
        )
        # Dashboard's streak pill shows both side by side ("N day streak ·
        # longest N") - streaks() computes both off one shared query
        # instead of current_streak()/longest_streak() each re-fetching
        # the same distinct-dates data.
        streak, longest = streaks(profile)
        return {
            "streak": streak,
            "longest_streak": longest,
            "movies_this_year": movies_this_year,
            "shows_completed": shows_completed,
            # "217d 4h 3m" style, matching the Stats page's own watch-time
            # breakdown format (format_duration) instead of a flat "7342h" -
            # the two pages showing the same kind of stat differently read
            # as inconsistent.
            "total_watch_time": format_duration(total_minutes),
        }

    return _cache_get_or_set(f"stats:quick:{profile.id}", DASHBOARD_STATS_TTL, _compute)


# Checked for equality, not >=, so a milestone banner fires the one day
# it's actually reached rather than persisting on every visit afterward.
STREAK_MILESTONES = {
    7: "Seven days straight. That's a habit now.",
    30: "Thirty days in a row. This isn't a phase.",
    100: "A hundred days straight. Impressive commitment.",
    365: "A full year without missing a day. Legendary.",
}
MOVIE_COUNT_MILESTONES = {
    25: "25 movies this year already.",
    50: "50 movies this year. Some people read books.",
    100: "100 movies this year. That's a full-time hobby.",
    200: "200 movies this year. At this point it's a lifestyle.",
}


NAV_COUNTS_TTL = 120


def nav_counts(profile):
    """The small figures in the navbar's Discover and Activity menus and the
    account menu, all from data the app already keeps: movies watched, shows
    and anime in progress, plays logged today, hours watched this month,
    plays by the rest of the household today (only profiles that share
    their activity) and badges earned. Cached briefly; a new play clears it
    (invalidate_profile_stats_cache)."""
    from .models import ProfileBadgeTier

    def _compute():
        today = timezone.localdate()
        in_progress = dict(
            WatchProgress.objects.filter(
                profile=profile,
                status=WatchProgress.Status.WATCHING,
                title__media_type__in=[MediaType.TV, MediaType.ANIME],
            )
            .values_list("title__media_type")
            .annotate(c=Count("id"))
            .order_by()
        )
        return {
            "movies_watched": WatchEvent.objects.filter(profile=profile, title__media_type=MediaType.MOVIE)
            .values("title_id")
            .distinct()
            .count(),
            "tv_watching": in_progress.get(MediaType.TV, 0),
            "anime_watching": in_progress.get(MediaType.ANIME, 0),
            "plays_today": WatchEvent.objects.filter(profile=profile, watched_at__date=today).count(),
            "hours_this_month": monthly_stats(profile, today)["hours"],
            "household_today": WatchEvent.objects.filter(profile__share_activity=True, watched_at__date=today)
            .exclude(profile=profile)
            .count(),
            "badges_earned": ProfileBadgeTier.objects.filter(profile=profile).values("badge_key").distinct().count(),
        }

    return _cache_get_or_set(f"nav:counts:{profile.id}", NAV_COUNTS_TTL, _compute)


def milestone_message(streak, movies_this_year):
    """A short celebratory line for the Dashboard when streak or
    movies_this_year lands exactly on a milestone - streak takes
    priority if both hit on the same day. None most days."""
    if streak in STREAK_MILESTONES:
        return STREAK_MILESTONES[streak]
    if movies_this_year in MOVIE_COUNT_MILESTONES:
        return MOVIE_COUNT_MILESTONES[movies_this_year]
    return None


def _visible_watchlist_items(profile, media_types=None, watchlist_only=False):
    qs = WatchListItem.objects.filter(Q(watchlist__profile=profile) | Q(watchlist__is_shared=True))
    if watchlist_only:
        qs = qs.filter(watchlist__is_watchlist=True)
    if media_types:
        qs = qs.filter(title__media_type__in=media_types)
    return qs.select_related("title").prefetch_related("title__ratings").order_by("-added_at").distinct()


def recently_added_to_lists(profile, limit=3):
    """Dashboard's "Recently added to lists" row - custom lists only
    (is_watchlist=False). The Watchlist carousel right above it on
    Dashboard already shows the newest Watchlist adds, so including
    Watchlist items here too just echoed the same few titles a second
    time in a shorter row instead of adding new information."""
    return _visible_watchlist_items(profile).exclude(watchlist__is_watchlist=True)[:limit]


def _recent_titles_for_recommendations(profile, media_type, sample_size):
    """Up to sample_size of this profile's own most-recently-watched
    titles of media_type (deduped, newest first), each carrying a TMDB
    id - the DB half of recommended_for_you()'s history-based path,
    split out so recommended_for_you_batch() can run it standalone, up
    front, before any TMDB call is issued."""
    # The newest sample_size distinct titles, worked out in the database -
    # looping over the whole watch history and stopping early still loaded
    # every row (and its title) first.
    newest = (
        WatchEvent.objects.filter(
            profile=profile, title__media_type=media_type, title__external_ids__tmdb__isnull=False
        )
        .values("title_id")
        .annotate(last_watched=Max("watched_at"))
        .order_by("-last_watched", "-title_id")[:sample_size]
    )
    title_ids = [row["title_id"] for row in newest]
    titles_by_id = Title.objects.in_bulk(title_ids)
    return [titles_by_id[title_id] for title_id in title_ids if title_id in titles_by_id]


def _merge_similar_results(recent_titles, per_title_results, limit):
    """recommended_for_you()'s own merge/dedupe step, split out so
    recommended_for_you_batch() can reuse it once its own (already
    parallel-fetched) per_title_results are in hand. per_title_results
    must be in the same order as recent_titles."""
    seen_keys = {f"{tmdb.media_type_for(t)}:{t.external_ids['tmdb']}" for t in recent_titles}
    results = []
    for title_results in per_title_results:
        for item in title_results:
            key = f"{item['media_type']}:{item['tmdb_id']}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            results.append(item)
    return {"results": results[:limit]} if results else None


def for_you(profile, media_type, limit=12, api_key=None):
    """recommended_for_you()'s own no-watch-history-yet fallback - a
    discover() call scoped to this profile's genre/provider/region
    preferences (Settings → Preferences) for whichever media_type asked
    (Movie/TV/Anime), rather than the generic trending/popular every
    other Dashboard row already shows. Anime forces TMDB's Animation
    genre + Japan origin, the same way views.discover()'s own Anime page
    does - genre_ids' own id space is shared enough across movie/tv (see
    Profile.preferred_genre_ids' own field comment) that a
    movie-flavored preference still reasonably scopes a TV/Anime call
    too. None when the profile hasn't set a genre or provider preference
    yet - an unscoped discover() call would just be "popular again".
    api_key - see tmdb.discover's own docstring."""
    if not profile.preferred_genre_ids and not profile.preferred_provider_ids:
        return None
    genre_ids = list(profile.preferred_genre_ids)
    origin_country = None
    if media_type == MediaType.ANIME:
        genre_ids = list({*genre_ids, tmdb.ANIMATION_GENRE_ID})
        origin_country = "JP"
    tmdb_media_type = "movie" if media_type == MediaType.MOVIE else "tv"
    page = tmdb.discover(
        tmdb_media_type,
        category="popular",
        genre_ids=genre_ids,
        origin_country=origin_country,
        watch_providers=profile.preferred_provider_ids,
        region=profile.preferred_region,
        page_size=1,
        api_key=api_key,
    )
    results = (page.get("results") or [])[:limit]
    return {"results": results} if results else None


def recommended_for_you(profile, media_type, limit=12, sample_size=6, api_key=None):
    """Dashboard's "Recommended for You" rows - one call per Movie/TV/
    Anime. TMDB's own "similar to X" recommendations (get_similar),
    aggregated across up to sample_size of this profile's own
    most-recently-watched titles of that media_type - this profile's
    whole recent taste, not just the single latest title the way this
    row used to work (see because_you_watched, removed - anchored on one
    title only). The sample_size calls are independent TMDB endpoints,
    so they run concurrently (same ThreadPoolExecutor-per-request
    pattern views.title_detail already uses for its own parallel
    get_credits/get_similar/get_watch_providers calls - api_key resolved
    once here rather than from each worker thread's own InstanceConfig
    DB read, for the same reason), then merged newest-anchor-first and
    deduplicated by (media_type, tmdb_id) - including against the
    anchors themselves, in case TMDB ever recommends one of them back.

    Falls back to for_you() above - this profile's genre/provider/region
    preferences instead of actual history - when there's no qualifying
    watch history yet for this media_type (a new profile, or one that's
    only watched other media_types). None if neither a history-based nor
    a preference-based result comes back.

    api_key - see tmdb.discover's own docstring; views.dashboard resolves
    it once and passes it into all three (movie/tv/anime) calls to this
    function, which it now runs concurrently rather than one after
    another."""
    recent_titles = []
    seen_title_ids = set()
    for event in (
        WatchEvent.objects.filter(
            profile=profile, title__media_type=media_type, title__external_ids__tmdb__isnull=False
        )
        .select_related("title")
        .order_by("-watched_at")
    ):
        if event.title_id not in seen_title_ids:
            seen_title_ids.add(event.title_id)
            recent_titles.append(event.title)
        if len(recent_titles) >= sample_size:
            break

    if recent_titles:
        api_key = api_key if api_key is not None else instance_config.get_tmdb_api_key()
        seen_keys = {f"{tmdb.media_type_for(t)}:{t.external_ids['tmdb']}" for t in recent_titles}
        with ThreadPoolExecutor(max_workers=len(recent_titles)) as executor:
            per_title_results = executor.map(
                lambda title: tmdb.get_similar(
                    tmdb.media_type_for(title), title.external_ids["tmdb"], limit=limit, api_key=api_key
                ),
                recent_titles,
            )
            results = []
            for title_results in per_title_results:
                for item in title_results:
                    key = f"{item['media_type']}:{item['tmdb_id']}"
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    results.append(item)
        if results:
            return {"results": results[:limit]}

    return for_you(profile, media_type, limit=limit, api_key=api_key)


def seen_tmdb_keys(profile):
    """{("movie"|"tv", tmdb id as str), ...} of every title this profile has
    watched (any play), finished or dropped - what a recommendation must
    never offer again. Anime counts as "tv", the way TMDB lists it."""
    keys = set()
    # IN (subquery), not a join: joining WatchEvent gave one row per play
    # and needed DISTINCT plus a sort by name to fold them (~40ms live,
    # 0.213.0). Each title now comes back once, unsorted.
    rows = (
        Title.objects.filter(
            Q(id__in=WatchEvent.objects.filter(profile=profile).values("title_id"))
            | Q(id__in=WatchProgress.objects.filter(
                profile=profile,
                status__in=[WatchProgress.Status.COMPLETED, WatchProgress.Status.DROPPED, WatchProgress.Status.ON_HOLD],
            ).values("title_id"))
        )
        .order_by()
        .values_list("media_type", "external_ids")
    )
    for media_type, external_ids in rows:
        tmdb_id = (external_ids or {}).get("tmdb")
        if tmdb_id:
            keys.add(("movie" if media_type == MediaType.MOVIE else "tv", str(tmdb_id)))
    return keys


def _tmdb_kind(item):
    return "movie" if item.get("media_type") == "movie" else "tv"


def drop_seen(results, seen):
    """results (TMDB-shaped dicts) without anything in seen (seen_tmdb_keys)."""
    return [r for r in results if (_tmdb_kind(r), str(r.get("tmdb_id"))) not in seen]


def because_you_finished(profile, limit=12, anchors=3):
    """The Dashboard's "Because you finished X" tile (mockup 01): TMDB's
    recommendations for the title this profile finished last (a show marked
    completed, or a movie watched), without anything already watched,
    finished or dropped. When that leaves the row short it is filled from
    the next titles finished before it. {"anchor": Title, "results": [...]}
    or None when nothing was finished or nothing is left to offer."""
    finished = []
    for progress in (
        WatchProgress.objects.filter(profile=profile, status=WatchProgress.Status.COMPLETED)
        .exclude(title__media_type=MediaType.MOVIE)
        .select_related("title")
        .order_by("-last_activity_at")[:anchors * 3]
    ):
        finished.append((progress.last_activity_at, progress.title))
    for event in (
        WatchEvent.objects.filter(profile=profile, title__media_type=MediaType.MOVIE)
        .select_related("title")
        .order_by("-watched_at")[:anchors * 3]
    ):
        finished.append((event.watched_at, event.title))
    finished.sort(key=lambda pair: pair[0], reverse=True)
    titles, picked = [], set()
    for _at, title in finished:
        if title.pk not in picked and title.external_ids.get("tmdb"):
            picked.add(title.pk)
            titles.append(title)
    titles = titles[:anchors]
    if not titles:
        return None
    seen = seen_tmdb_keys(profile)
    results, offered = [], set()
    for title in titles:
        kind = "movie" if title.media_type == MediaType.MOVIE else "tv"
        for item in drop_seen(tmdb.get_similar(kind, title.external_ids["tmdb"], limit=20) or [], seen):
            key = (_tmdb_kind(item), str(item.get("tmdb_id")))
            if key not in offered:
                offered.add(key)
                results.append(item)
        if len(results) >= limit:
            break
    if not results:
        return None
    return {"anchor": titles[0], "results": results[:limit]}


def recommended_for_you_batch(profile, media_types, limit=12, sample_size=6, api_key=None):
    """views.dashboard's three Recommended rows (Movie/TV/Anime), same
    per-type result shape and priority as calling recommended_for_you()
    once per type (history-based results win when there are any,
    otherwise the genre/provider preference-based fallback, otherwise
    None) - but with every TMDB call across all three types issued from
    one shared worker pool, instead of one pool per type run one after
    another (each of which can itself already be several concurrent
    calls - see recommended_for_you's own docstring). On a cold cache
    that's the difference between "wait for the slowest of ~18 calls
    once" and "wait for the slowest of ~6, three times in a row" -
    confirmed as a real contributor to a multi-second-long Dashboard
    first byte on a slow connection.

    Each type's own DB read (which recent titles, if any - the only DB
    access anywhere in here) happens first, sequentially, on the calling
    thread; only the actual TMDB calls (pure network, no DB access) run
    on worker threads - same rule every other parallel-TMDB-call site in
    this app already follows. Both the history-based and preference-
    based TMDB calls are queued for every type from the start (not just
    whichever one ends up needed), so there's never a second, sequential
    round to cover history existing but TMDB returning nothing usable
    for any of it - the discover() call that turns out unneeded sits in
    the same batch unused, which costs nothing extra it wouldn't already
    cost standing alone (tmdb._list_request's own 6h cache), and is
    cheaper than guaranteeing a second network round-trip would be.

    Not a drop-in replacement for recommended_for_you() itself - kept
    fully separate (some duplicated logic) rather than sharing internals
    with it, since that function's exact call shape is pinned down by
    its own existing tests and callers.

    Returns {media_type: result_or_None}, one entry per media_types,
    each shaped exactly like a single recommended_for_you() call's own
    return value. api_key - see tmdb.discover's own docstring; resolved
    once here rather than per call for the same reason."""
    api_key = api_key if api_key is not None else instance_config.get_tmdb_api_key()

    def discover_kwargs(media_type):
        if not profile.preferred_genre_ids and not profile.preferred_provider_ids:
            return None
        genre_ids = list(profile.preferred_genre_ids)
        origin_country = None
        if media_type == MediaType.ANIME:
            genre_ids = list({*genre_ids, tmdb.ANIMATION_GENRE_ID})
            origin_country = "JP"
        return {
            "media_type": "movie" if media_type == MediaType.MOVIE else "tv",
            "category": "popular",
            "genre_ids": genre_ids,
            "origin_country": origin_country,
            "watch_providers": profile.preferred_provider_ids,
            "region": profile.preferred_region,
            "page_size": 1,
        }

    # Phase 1 (DB, sequential) - what each type might need to ask TMDB,
    # not yet asking it.
    recent_titles_by_type = {mt: _recent_titles_for_recommendations(profile, mt, sample_size) for mt in media_types}
    discover_kwargs_by_type = {mt: discover_kwargs(mt) for mt in media_types}

    jobs = []  # (media_type, "similar", title) | (media_type, "discover", kwargs)
    for media_type in media_types:
        jobs.extend((media_type, "similar", title) for title in recent_titles_by_type[media_type])
        if discover_kwargs_by_type[media_type] is not None:
            jobs.append((media_type, "discover", discover_kwargs_by_type[media_type]))

    def run_job(kind, payload):
        if kind == "similar":
            return tmdb.get_similar(
                tmdb.media_type_for(payload), payload.external_ids["tmdb"], limit=limit, api_key=api_key
            )
        return tmdb.discover(api_key=api_key, **payload)

    # Phase 2 (network, one shared pool) - every call any type might
    # need, submitted together rather than type-by-type.
    job_results = [None] * len(jobs)
    if jobs:
        with ThreadPoolExecutor(max_workers=len(jobs)) as executor:
            future_to_index = {executor.submit(run_job, kind, payload): i for i, (_, kind, payload) in enumerate(jobs)}
            for future, index in future_to_index.items():
                job_results[index] = future.result()

    # Phase 3 (merge, sequential) - reassemble each type's own result,
    # history-based winning over preference-based when both came back
    # with something, same priority recommended_for_you() itself uses.
    similar_results_by_type = {mt: [] for mt in media_types}
    discover_page_by_type = {}
    for (media_type, kind, _payload), result in zip(jobs, job_results):
        if kind == "similar":
            similar_results_by_type[media_type].append(result)
        else:
            discover_page_by_type[media_type] = result

    output = {}
    for media_type in media_types:
        recent_titles = recent_titles_by_type[media_type]
        if recent_titles:
            merged = _merge_similar_results(recent_titles, similar_results_by_type[media_type], limit)
            if merged is not None:
                output[media_type] = merged
                continue
        page = discover_page_by_type.get(media_type)
        page_results = (page.get("results") or [])[:limit] if page else []
        output[media_type] = {"results": page_results} if page_results else None
    return output


def start_watching(profile, media_types, limit=12):
    """Dashboard's "Start watching" row - real-Watchlist titles (not
    custom-list ones) worth surfacing right now: a movie that recently
    released, a show that recently dropped a new episode/season, or
    anything currently trending on TMDB. Recency comes from
    ReleaseSchedule (already populated by the Trakt/Simkl calendar sync -
    up_next() reads the same model's future side, this reads its
    recent-past side);
    trending comes from a live TMDB call, intersected against the
    watchlist by tmdb id (that call is cached 6h by tmdb._list_request,
    so this isn't a per-request cost). Already-WATCHING titles are
    excluded - this row is about starting something, the "Watching" row
    above it already covers continuing one. Recently-released titles
    are listed before trending ones (a concrete "new episode dropped"
    beats a soft popularity signal), each bucket newest/most-popular
    first, capped to limit total."""
    from .integrations import tmdb as tmdb_integration

    watching_ids = set(
        WatchProgress.objects.filter(profile=profile, status=WatchProgress.Status.WATCHING).values_list(
            "title_id", flat=True
        )
    )
    watchlist_titles = {}
    for item in _visible_watchlist_items(profile, media_types, watchlist_only=True):
        if item.title_id not in watching_ids:
            watchlist_titles[item.title_id] = item.title
    if not watchlist_titles:
        return []

    cutoff = timezone.now() - timedelta(days=30)
    recent_ids = list(
        ReleaseSchedule.objects.filter(
            title_id__in=watchlist_titles.keys(), release_date__gte=cutoff, release_date__lte=timezone.now()
        )
        .exclude(release_type=ReleaseSchedule.ReleaseType.DIGITAL_RELEASE)
        .order_by("-release_date")
        .values_list("title_id", flat=True)
        .distinct()
    )

    trending_tmdb_ids = set()
    for media_type in ("movie", "tv"):
        for result in tmdb_integration.discover(media_type, category="trending").get("results", []):
            if result.get("tmdb_id") is not None:
                trending_tmdb_ids.add(str(result["tmdb_id"]))
    trending_ids = [
        title_id
        for title_id, title in watchlist_titles.items()
        if title.external_ids.get("tmdb") in trending_tmdb_ids
    ]

    ordered_ids = []
    for title_id in [*recent_ids, *trending_ids]:
        if title_id not in ordered_ids:
            ordered_ids.append(title_id)
    return [watchlist_titles[title_id] for title_id in ordered_ids[:limit]]


def _episode_still_and_name(title, ep, season_cache):
    """(still_url, name) for one specific Episode - this episode's own
    TMDB still/name, falling back to (title.poster_url, ep.name) when
    there's no TMDB id or TMDB has nothing for it. season_cache is the
    caller's own {(tmdb_id, season): season_data or None} dict, populated
    here on first touch and reused on every later call for the same
    (tmdb_id, season) - shared by _attach_watch_event_display()
    (Recently Watched/Social Activity) and continue_watching() (Watching
    row) so a binge, or several in-progress shows in the same season,
    only ever costs one real (if 6h-cached) get_season_details call per
    distinct season, not one per episode/row.

    ep.name is only ever populated by the Trakt/Simkl calendar sync
    (spool-handoff-addendum.md §1) - watch history imported from
    elsewhere (CSV, older syncs, or an episode created ad hoc by
    episode_mark_watched) leaves it blank, so this falls back to the name
    in the same TMDB season data already fetched for the still image,
    rather than showing no episode name at all."""
    tmdb_id = title.external_ids.get("tmdb") if title.external_ids else None
    cache_key = (tmdb_id, ep.season)
    if tmdb_id and cache_key not in season_cache:
        season_cache[cache_key] = tmdb.get_season_outline(tmdb_id, ep.season)
    season_data = season_cache.get(cache_key) or {}
    still_url = tmdb_name = None
    for ep_data in season_data.get("episodes") or []:
        if ep_data.get("episode_number") == ep.episode:
            still_url = ep_data.get("still_url")
            tmdb_name = ep_data.get("name")
            break
    return still_url or title.poster_url or None, ep.name or tmdb_name


def _attach_watch_event_display(events):
    """Attaches .still_url and .caption ("S1E4 · Name", or None for a
    movie) to each WatchEvent - shared by recently_watched()/
    social_activity() so both Dashboard rows render identically. See
    _episode_still_and_name's own docstring for the still_url/name
    lookup and its shared per-season cache."""
    season_cache = {}
    for event in events:
        ep = event.episode
        if ep is None:
            event.still_url = event.title.poster_url or None
            event.caption = None
            continue
        event.still_url, name = _episode_still_and_name(event.title, ep, season_cache)
        event.caption = f"S{ep.season}E{ep.episode}" + (f", {name}" if name else "")


def recently_watched(profile, media_types, limit=12):
    """Dashboard's "Recently Watched" row - this profile's own last
    `limit` watch events, newest first - not deduped by title, so a
    3-episode binge shows as 3 separate cards, each with that episode's
    own still image via _attach_watch_event_display()."""
    events = list(
        WatchEvent.objects.filter(profile=profile, title__media_type__in=media_types)
        .select_related("title", "episode")
        .order_by("-watched_at")[:limit]
    )
    _attach_watch_event_display(events)
    return events


# Columns the household feeds never read: the secrets and settings on the
# profile row (TOTP secret and backup codes, push URLs, webhook, preferences)
# and the large JSON lists on the title row (cast, crew). A feed shows a
# name, an avatar, a poster and a caption, so these are left in the database
# instead of travelling with every row.
_FEED_DEFERRED = (
    "profile__totp_secret", "profile__totp_backup_codes", "profile__encrypted_push_notification_urls",
    "profile__wrapped_webhook_url", "profile__notification_prefs", "profile__wrapped_hidden_stats",
    "profile__preferred_genre_ids", "profile__preferred_provider_ids", "profile__bio",
    "title__cast", "title__cast_genders", "title__directors", "title__writers",
)


def social_activity(profile, limit=12):
    """Dashboard's "Social Activity" row - the last `limit` watch events
    from other profiles in the household (share_activity respecting,
    same privacy flag activity_feed() honors), newest first, not
    deduped, each carrying its own .profile so the card (a normal
    poster_card.html, not recently_watched()'s episode-still cards) can
    show who watched it via a pill over the poster - no still-image
    lookup needed here, so this skips _attach_watch_event_display()
    entirely rather than paying for TMDB calls a plain poster card
    would just ignore."""
    return list(
        WatchEvent.objects.filter(profile__share_activity=True)
        .exclude(profile=profile)
        .select_related("title", "episode", "profile")
        .defer(*_FEED_DEFERRED)
        .prefetch_related("title__ratings")
        .order_by("-watched_at")[:limit]
    )


def on_this_day(profile, today=None, limit=8):
    """Dashboard's "On This Day" row - titles this profile watched on
    today's month/day in a previous year, newest year first. Bucketed on
    watched_at's LOCAL month/day (ExtractMonth/Day's tzinfo param, same
    approach as peak_hours' ExtractHour above), not the UTC date it's
    stored as - a household near a day boundary shouldn't see a card
    appear/vanish depending on which side of UTC midnight they're on.
    Deduped to one card per (title, year) - a same-day rewatch binge
    would otherwise repeat the same nostalgia moment multiple times."""
    today = today or timezone.localdate()

    def _compute():
        events = (
            WatchEvent.objects.filter(profile=profile)
            .annotate(
                month=ExtractMonth("watched_at", tzinfo=timezone.get_current_timezone()),
                day=ExtractDay("watched_at", tzinfo=timezone.get_current_timezone()),
            )
            .filter(month=today.month, day=today.day)
            .exclude(watched_at__year=today.year)
            .select_related("title")
            .prefetch_related("title__ratings")
            .order_by("-watched_at")
        )
        seen_years = set()
        entries = []
        for event in events:
            year = timezone.localtime(event.watched_at).year
            key = (event.title_id, year)
            if key in seen_years:
                continue
            seen_years.add(key)
            entries.append({"title": event.title, "years_ago": today.year - year, "rating": event.user_rating})
            if len(entries) >= limit:
                break
        return entries

    return _cache_get_or_set(f"stats:on_this_day:{profile.id}:{today.isoformat()}:{limit}", DASHBOARD_STATS_TTL, _compute)


def library_watchlist(profile, media_types):
    """Dashboard's Watchlist Queue + surprise_me()'s pool — titles on the
    real, auto-managed Watchlist (WatchList.is_watchlist=True) visible to
    this profile (own + possibly a shared one from another profile),
    scoped to the section's media types. Deliberately excludes custom
    lists (chronological orders, curated shares, ...) - those aren't a
    "queue" of things to watch next, and previously leaked in here
    because this reused the same unfiltered query recently_added_to_lists
    excludes from, which showed a custom list's items as if they were
    watchlisted."""
    return _visible_watchlist_items(profile, media_types, watchlist_only=True)


def library_history(profile, media_types, limit=50):
    """Per-section History tab — a simple recent-first list. Filtering/
    pagination/day-grouping is the combined /history/ page's job (build
    step 7); this stays intentionally simpler."""
    return (
        WatchEvent.objects.filter(profile=profile, title__media_type__in=media_types)
        .select_related("title", "episode")
        .order_by("-watched_at")[:limit]
    )


def own_title_ids(profile, title_ids):
    """Q13: which of these titles are the profile's own - watched, with any
    progress, or on one of its own lists - as opposed to only on someone
    else's shared list. Three small IN queries."""
    title_ids = set(title_ids)
    if not title_ids:
        return set()
    own = set(WatchEvent.objects.filter(profile=profile, title_id__in=title_ids).values_list("title_id", flat=True).distinct())
    own |= set(WatchProgress.objects.filter(profile=profile, title_id__in=title_ids).values_list("title_id", flat=True))
    own |= set(
        WatchListItem.objects.filter(watchlist__profile=profile, title_id__in=title_ids).values_list("title_id", flat=True)
    )
    return own


def calendar_releases(profile, media_type=None, source="all", start=None, end=None):
    """Releases for titles this profile is watching or has on any visible
    watchlist (own + shared, same visibility rule as everywhere else lists
    show up) — spool-handoff-addendum.md §1. The default "all" view also
    includes titles with ANY WatchProgress status (not just WATCHING - a
    finished show that later gets renewed should still surface its new
    season here) and, since nothing in this app actually sets WatchProgress
    to WATCHING (it's write-only from Django admin; real usage only ever
    reaches COMPLETED, via completion.py once every episode is watched),
    also anything with plain watch history at all - otherwise a show
    you're mid-way through via Trakt/Simkl/CSV import, with no
    WatchProgress row of any kind, would never qualify. The explicit
    source="watching" filter keeps its narrower, literal meaning on
    purpose - that's a deliberate user-facing filter choice, not the gap
    this broadening fixes.

    start/end scope the release_date window as [start, end) - omitted,
    this defaults to everything from now onward (the Calendar sidebar's
    "what's upcoming" agenda, which stays relative to the current moment
    no matter which month the grid is showing). The calendar grid instead
    passes the specific month being viewed: ReleaseSchedule rows are never
    pruned once their date passes, so a past month's releases are still in
    the database, they just weren't being queried for."""
    # Each leg is an IN-subquery on title_id rather than a join through the
    # title to progress/history/watchlists (+ DISTINCT): those joins fanned a
    # release out once per matching row before collapsing them again.
    watching_q = Q(
        title_id__in=WatchProgress.objects.filter(
            profile=profile, status=WatchProgress.Status.WATCHING
        ).values("title_id")
    )
    any_progress_q = Q(title_id__in=WatchProgress.objects.filter(profile=profile).values("title_id")) | Q(
        title_id__in=WatchEvent.objects.filter(profile=profile).values("title_id")
    )
    watchlist_q = Q(
        title_id__in=WatchListItem.objects.filter(
            Q(watchlist__profile=profile) | Q(watchlist__is_shared=True)
        ).values("title_id")
    )
    if source == "watching":
        scope_q = watching_q
    elif source == "watchlist":
        scope_q = watchlist_q
    else:
        scope_q = any_progress_q | watchlist_q

    date_q = Q(release_date__gte=start if start else timezone.now())
    if end:
        date_q &= Q(release_date__lt=end)

    qs = (
        ReleaseSchedule.objects.filter(scope_q, date_q)
        .exclude(release_type=ReleaseSchedule.ReleaseType.DIGITAL_RELEASE)
        .select_related("title", "episode")
        .order_by("release_date")
    )
    if media_type:
        qs = qs.filter(title__media_type=media_type)
    return qs


def _brief_profile():
    """Defers every Profile column but the name and id for a log query that
    joins the profile. Settings > Logs loads up to a thousand rows from each
    log table and only ever shows who it was, yet each row used to bring the
    whole profile record (some fifty columns) along. Built from the model, so
    a column added later is left out automatically."""
    return tuple(f"profile__{f.name}" for f in Profile._meta.concrete_fields if f.name not in ("id", "display_name"))


def sync_failure_streaks():
    """Sync Log's alert banner - flags each (profile, provider) whose most
    recent syncs are consecutively failed, so a dead integration reads as
    "here's what's wrong" instead of a wall of red rows someone has to
    notice and count themselves. Only looks at the newest 200 log rows
    total (not per-pair) - Sync Log is a low-volume household admin tool,
    not something that needs unbounded history scanned on every page
    load. RUNNING rows are excluded entirely (neither extend nor break a
    streak) since they're transient and say nothing about outcome yet.
    Returns dicts sorted oldest-streak-first (the most overdue problem
    first), each with the profile, provider, how many failures in a row,
    when the streak started, and whether the errors in it look
    auth-shaped (contain "401" or "Unauthorized") - the template uses
    that to decide whether a reconnect link actually makes sense, versus
    a generic "syncs are failing" note for e.g. a network blip."""
    from .models import SyncLog

    recent = (
        SyncLog.objects.select_related("profile")
        .defer("imported_titles", *_brief_profile())
        .exclude(status=SyncLog.Status.RUNNING)
        .order_by("-started_at")[:200]
    )

    by_pair = {}
    for log in recent:
        by_pair.setdefault((log.profile_id, log.provider), []).append(log)

    from . import instance_config

    streaks = []
    for (profile_id, provider), logs in by_pair.items():
        # A service with no key on the server now skips quietly; its old
        # failures are history, not a live problem.
        if not instance_config.pair_can_sync(profile_id, provider):
            continue
        streak = []
        for log in logs:
            if log.status != SyncLog.Status.FAILED:
                break
            streak.append(log)
        if len(streak) < 2:
            continue
        streaks.append(
            {
                "profile": streak[0].profile,
                "profile_id": profile_id,
                "provider": provider,
                "count": len(streak),
                "since": streak[-1].started_at,
                "looks_like_auth_failure": any(
                    "401" in log.error_message or "Unauthorized" in log.error_message for log in streak
                ),
            }
        )
    streaks.sort(key=lambda s: s["since"])
    return streaks


def _log_entries(
    cap=1000,
    profile_id=None,
    oldest_first=False,
    action_type=None,
    provider=None,
    status=None,
    date_from=None,
    date_to=None,
):
    """Settings → Logs. Merges SyncLog (recurring background Trakt/Simkl
    syncs) and DataLog (CSV import/export, connect attempts) into one
    chronological feed across every profile - admin-only, optionally
    narrowed to a single profile. Each table is capped at `cap` rows
    before merging in Python rather than a SQL UNION - a generous cap
    (unlike sync_failure_streaks()'s 200, which only ever needs to look
    at recent rows to detect a *current* streak) since this view's whole
    point is letting an admin page back through history, not just the
    latest activity. Filtering to one profile is applied before the cap,
    so a single user's full history stays reachable even once the
    all-profiles feed exceeds it. SyncLog's RUNNING rows are included
    deliberately, unlike sync_failure_streaks() - a stuck/long-running
    sync showing "running" is itself useful signal in a raw log view.

    Every filter below is applied to the querysets before the [:cap]
    slice, same reasoning as profile_id - the cap should mean "most
    recent cap rows matching the filter", not "cap first, then filter
    (possibly to nothing)". action_type/date_from/date_to are trusted to
    already be validated/parsed by the caller (see views._settings_page_
    context) since they arrive as free-text GET params a user could
    hand-edit."""
    from .models import SyncLog

    sync_logs = SyncLog.objects.select_related("profile").defer(*_brief_profile()).order_by("-started_at")
    data_logs = DataLog.objects.select_related("profile").defer(*_brief_profile()).order_by("-created_at")
    if profile_id:
        sync_logs = sync_logs.filter(profile_id=profile_id)
        data_logs = data_logs.filter(profile_id=profile_id)
    if action_type == "sync":
        data_logs = data_logs.none()
    elif action_type in _LOG_ACTION_TYPE_VALUES:
        sync_logs = sync_logs.none()
        data_logs = data_logs.filter(action__in=_LOG_ACTION_TYPE_VALUES[action_type])
    if provider:
        sync_logs = sync_logs.filter(provider=provider)
        data_logs = data_logs.filter(provider=provider)
    if status:
        sync_logs = sync_logs.filter(status=status)
        data_logs = data_logs.filter(status=status)
    if date_from:
        sync_logs = sync_logs.filter(started_at__date__gte=date_from)
        data_logs = data_logs.filter(created_at__date__gte=date_from)
    if date_to:
        sync_logs = sync_logs.filter(started_at__date__lte=date_to)
        data_logs = data_logs.filter(created_at__date__lte=date_to)

    entries = _one_line_per_sync([
        {
            "profile": log.profile,
            "action": f"{_SYNC_PART_VERB.get(log.direction, 'Sync')}, {log.get_provider_display()}",
            "status": log.status,
            "item_count": log.item_count,
            "detail": _sync_log_detail(log),
            "imported_titles": log.imported_titles,
            "imported_titles_more": max(0, (log.item_count or 0) - len(log.imported_titles)),
            "error_message": redact_secrets(log.error_message),
            "timestamp": log.started_at,
            "duration_seconds": log.duration_seconds,
            "category": "syncs",
            "provider": log.provider,
            "direction": log.direction,
            "action_key": "",
            "finished_at": log.finished_at,
        }
        for log in sync_logs[:cap]
    ]) + [
        {
            "profile": log.profile,
            "action": log.get_action_display(),
            "status": log.status,
            "item_count": log.item_count,
            "detail": redact_secrets(log.detail),
            "imported_titles": log.imported_titles,
            "imported_titles_more": max(0, (log.item_count or 0) - len(log.imported_titles)),
            "error_message": redact_secrets(log.error_message),
            "timestamp": log.created_at,
            "duration_seconds": (log.finished_at - log.created_at).total_seconds() if log.finished_at else None,
            "category": _data_log_category(log.action),
            "provider": log.provider,
            "direction": "",
            "action_key": log.action,
        }
        for log in data_logs[:cap]
    ]
    entries.sort(key=lambda e: e["timestamp"], reverse=not oldest_first)
    return entries


_SYNC_PART_VERB = {"pull": "Sync", "push": "Send", "list": "Watchlist"}
# The parts of one sync run back to back in one task, in this order: read,
# send history, send the Watchlist. A part that starts within this long of
# the one before it finished belongs to the same sync.
_SYNC_PART_ORDER = {"pull": 0, "push": 1, "list": 2}
SYNC_PARTS_GAP = timedelta(seconds=5)


def _one_line_per_sync(entries):
    """0.221.0: one Logs line per sync, not one per part. The parts of one
    run (same person and service, back to back: read, send history, send
    the Watchlist) become one line, "4 in, 85 sent, Watchlist up to date",
    or "Nothing new" when no part changed anything, with every part's
    titles under More. A part that failed (or paused, or is still running)
    keeps its own line with its reason, in the same group. A run of one
    part is left as it was."""
    by_pair = {}
    for entry in entries:
        by_pair.setdefault((entry["profile"].pk if entry["profile"] else None, entry["provider"]), []).append(entry)
    out = []
    for rows in by_pair.values():
        rows.sort(key=lambda e: e["timestamp"])
        runs, run = [], []
        for entry in rows:
            prev = run[-1] if run else None
            same = (
                prev is not None and prev["finished_at"] is not None
                and entry["timestamp"] - prev["finished_at"] <= SYNC_PARTS_GAP
                and _SYNC_PART_ORDER.get(entry["direction"], 0) > _SYNC_PART_ORDER.get(prev["direction"], 0)
            )
            if not same and run:
                runs.append(run)
                run = []
            run.append(entry)
        if run:
            runs.append(run)
        for run in runs:
            out.extend(run if len(run) == 1 else _joined_sync(run))
    return out


def _joined_sync(run):
    done = [e for e in run if e["status"] == "success"]
    others = [e for e in run if e["status"] != "success"]
    for e in others:
        e["direction"] = "sync"  # same group as the joined line
    if not done:
        return others
    counts = {e["direction"]: e["item_count"] or 0 for e in done}
    pieces = []
    if counts.get("pull"):
        pieces.append(f"{counts['pull']} in")
    if counts.get("push"):
        pieces.append(f"{counts['push']} sent")
    if "list" in counts:
        n = counts["list"]
        pieces.append(f"{n} added to Watchlist" if n else "Watchlist up to date")
    changed = any(counts.values())
    prefix = {"pull": "", "push": "Sent: ", "list": "Watchlist: "}
    titles = [prefix.get(e["direction"], "") + label for e in done for label in e["imported_titles"]]
    notes = [e["error_message"] for e in done if e["error_message"]]
    last = max((e["finished_at"] for e in done if e["finished_at"]), default=None)
    first = done[0]
    joined = {
        **first,
        "action": f"Sync, {first['action'].split(', ', 1)[-1]}",
        "item_count": sum(counts.values()),
        "detail": ", ".join(pieces) if changed else "Nothing new",
        "imported_titles": titles,
        "imported_titles_more": sum(e["imported_titles_more"] for e in done),
        "error_message": "\n".join(notes),
        "duration_seconds": (last - first["timestamp"]).total_seconds() if last else None,
        "direction": "sync",
        "finished_at": last,
    }
    return [joined] + others


def _sync_log_detail(log):
    """What a finished sync or send run did, in words, for a Logs row that
    would otherwise say only "Done": "Sent 3 items", "Nothing new to send",
    "Nothing new to import". Empty for anything else (a failure shows its
    error, a running row its status; an import keeps "N items")."""
    if log.status != "success":
        return ""
    count = log.item_count or 0
    if log.direction == "push":
        return f"Sent {count} item{'' if count == 1 else 's'}" if count else "Nothing new to send"
    return "" if count else "Nothing new to import"


def _data_log_category(action):
    if action in _NIGHTLY_ACTIONS:
        return "nightly"
    if action == DataLog.Action.MDBLIST_REFRESH:
        return "hourly"
    return "manual"


def combined_logs(page_number, page_size=50, **filters):
    """The flat Logs view: _log_entries() (see its docstring for the filters
    and the cap), paginated by entry."""
    from django.core.paginator import Paginator

    return Paginator(_log_entries(**filters), page_size).get_page(page_number)


def _clock(moment):
    return timezone.localtime(moment).strftime("%H:%M")


def _day_label(day, today):
    shown = f"{day.day} {day:%b}" + (f" {day.year}" if day.year != today.year else "")
    if day == today:
        return f"Today, {shown}"
    if day == today - timedelta(days=1):
        return f"Yesterday, {shown}"
    return shown


def _cadence(timestamps):
    """"every 30 min" from the typical gap between runs (needs three or more,
    so two runs read as a plain time range instead of a guess)."""
    if len(timestamps) < 3:
        return ""
    ordered = sorted(timestamps)
    gaps = sorted((b - a).total_seconds() / 60 for a, b in zip(ordered, ordered[1:]))
    typical = gaps[len(gaps) // 2]
    if typical < 1:
        return ""
    if typical < 90:
        return f"every {round(typical)} min"
    if typical < 36 * 60:
        return f"every {round(typical / 60)} h"
    return f"every {round(typical / 1440)} d"


def _group_title(category, entries, day):
    first = entries[0]
    if category == "nightly":
        return f"Nightly maintenance, {day.day} {day:%b}"
    if category == "hourly":
        return "Hourly jobs, MDBList refresh"
    if category == "syncs":
        verb = "send" if first["direction"] in ("push", "list") else "sync"
        label = first["action"].split(", ", 1)[-1]
        return f"{label} {verb}, {first['profile'].display_name}"
    return first["action"]


# Services with one server key and no per-person sign-in: a refused request
# there can only be the key (mockup 41's "check the MDBList key" hint).
_KEY_ONLY_SERVICES = {"mdblist": "MDBList"}


def _same_failure_hint(entries):
    """"All 3 failed the same way, so check the MDBList key." - only when every
    failed entry in the group has the same detail once its title is taken
    off, and that detail says the service refused the key (the "unauthorized"
    MDBList status). Anything else (a timeout, a rate limit, mixed errors)
    gets no hint, so it never guesses."""
    failed = [e for e in entries if e["status"] == "failed"]
    if len(failed) < 2:
        return ""
    providers = {e.get("provider") or "" for e in failed}
    if len(providers) != 1 or next(iter(providers)) not in _KEY_ONLY_SERVICES:
        return ""
    causes = {(e.get("detail") or "").split(" for ", 1)[0] for e in failed}
    if len(causes) != 1 or not next(iter(causes)).startswith("unauthorized"):
        return ""
    words = {2: "Both", 3: "All three"}
    lead = words.get(len(failed), f"All {len(failed)}")
    return f"{lead} failed the same way, so check the {_KEY_ONLY_SERVICES[next(iter(providers))]} key."


def _finish_group(group, now):
    """Counts, status pill, squares and the one-line note for a group."""
    entries = group["entries"]
    counts = {"ok": 0, "failed": 0, "not_run": 0, "running": 0, "other": 0}
    for entry in entries:
        if entry["status"] == "success":
            counts["ok"] += 1
        elif entry["status"] == "failed":
            counts["failed"] += 1
        elif entry["status"] == "not_run":
            counts["not_run"] += 1
        elif entry["status"] == "running":
            counts["running"] += 1
        else:
            counts["other"] += 1
    total = len(entries)
    group.update(total=total, ok=counts["ok"], failed=counts["failed"], not_run=counts["not_run"], running=counts["running"])
    # Red when anything failed or nothing at all ran, amber when some jobs
    # simply didn't run (or a run is paused / awaiting review / cancelled),
    # blue while something runs.
    if counts["failed"] or (counts["not_run"] and not counts["ok"] and not counts["running"]):
        group["state"] = "failed"
    elif counts["running"]:
        group["state"] = "running"
    elif counts["not_run"] or counts["other"]:
        group["state"] = "warning"
    else:
        group["state"] = "ok"
    if total == 1 and group["category"] == "manual":
        group["pill"] = entries[0]["status"].replace("_", " ")
    elif group["state"] == "running":
        group["pill"] = "running"
    elif group["state"] == "ok":
        group["pill"] = f"{total}/{total} ok"
    else:
        group["pill"] = f"{'Failed' if group['state'] == 'failed' else 'Warning'}, {counts['ok']}/{total}"
    note = []
    if counts["failed"]:
        note.append(f"{counts['failed']} failed")
    if counts["not_run"]:
        note.append(f"{counts['not_run']} not run")
    group["note"] = ", ".join(note)
    group["problem"] = bool(counts["failed"] or counts["not_run"])
    group["open"] = bool(counts["failed"] or counts["not_run"] or counts["running"])
    group["hint"] = _same_failure_hint(entries)
    # One square per job, in the order they ran (a "not run" job has no time,
    # so it goes at the end, where its slot in the schedule is).
    schedule = sorted(entries, key=lambda e: (e["timestamp"] is None, e["timestamp"] or now))
    group["squares"] = (
        [("ok" if e["status"] == "success" else e["status"] if e["status"] in ("failed", "not_run", "running") else "other") for e in schedule]
        if 1 < total <= 24 and group["category"] != "manual"
        else []
    )
    real = [e["timestamp"] for e in entries if e["timestamp"]]
    if group["category"] == "syncs" or group["category"] == "manual":
        cadence = _cadence(real)
        if cadence:
            group["span"] = f"{cadence}, last {_clock(max(real))}"
        elif len(real) > 1:
            group["span"] = f"{_clock(min(real))} to {_clock(max(real))}"
        elif real:
            group["span"] = _clock(real[0])
    elif real:
        group["span"] = f"{_clock(min(real))} to {_clock(max(real))}" if len(real) > 1 else _clock(real[0])
    return group


def _problem_sentence(group):
    day = group["day"]
    when = f"{day.day} {day:%b}"
    if group["category"] == "nightly":
        parts = []
        in_schedule_order = {action: i for i, (action, _label) in enumerate(NIGHTLY_JOBS)}
        for entry in sorted(group["entries"], key=lambda e: in_schedule_order.get(e["action_key"], 0)):
            if entry["status"] == "failed":
                parts.append(f"{entry['action']} failed")
            elif entry["status"] == "not_run":
                parts.append(f"{entry['action']} did not run")
        return f"Nightly maintenance on {when} finished {group['ok']}/{group['total']}: {', '.join(parts)}."
    if group["category"] == "syncs":
        return f"{group['title']} on {when}: {group['failed']} of {group['total']} failed."
    return f"{group['title']} on {when}: {group['note']}."


def _latest_problem_at(group):
    """When the newest thing wrong in a log group happened: a failed run's own
    time, or for a job that did not run, the moment it counted as missing."""
    times = [e["timestamp"] for e in group["entries"] if e["status"] == "failed" and e["timestamp"]]
    if any(e["status"] == "not_run" for e in group["entries"]):
        times.append(timezone.make_aware(datetime.combine(group["day"], NIGHTLY_GRACE)))
    return max(times, default=group["latest"])


def combined_log_groups(
    page_number,
    page_size=10,
    category=None,
    now=None,
    covered_syncs=(),
    dismissed_at=None,
    **filters,
):
    """The grouped Logs view: _log_entries() folded into one collapsible run
    per category per local day (see LOG_CATEGORIES). Each group carries its
    counts, status pill, a square per job and a note; nightly groups are
    compared to NIGHTLY_JOBS so a job with no row shows as "not run", and a
    whole night with no rows at all shows as a 0/6 group. Those two gap
    checks only run on an unfiltered view (a profile/action/provider/status
    filter would otherwise invent rows that the filter then hides).

    Returns (page of groups, summary) - the summary carries the per-category
    group counts (before `category` narrows them), the total entry count and
    the sentences for the "Needs attention" strip. `covered_syncs` is a set of
    (profile id, provider) pairs whose failures the page already calls out
    (the failure-streak banners), so the strip doesn't say it twice."""
    from django.core.paginator import Paginator

    now = now or timezone.now()
    local_now = timezone.localtime(now)
    today = local_now.date()
    oldest_first = filters.get("oldest_first", False)
    entries = _log_entries(**filters)
    grouped = {}
    for entry in entries:
        day = timezone.localtime(entry["timestamp"]).date()
        entry["day"] = day
        cat = entry["category"]
        if cat == "nightly" or cat == "hourly":
            key = (cat, day)
        elif cat == "syncs":
            key = (cat, day, entry["profile"].pk, entry["provider"], entry["direction"])
        else:
            key = (cat, entry["timestamp"], entry["action"], entry["profile"].pk, id(entry))
        grouped.setdefault(key, {"category": cat, "day": day, "entries": []})["entries"].append(entry)

    gap_checks = not any(filters.get(f) for f in ("profile_id", "action_type", "provider", "status"))
    if gap_checks:
        nightly_days = [g["day"] for g in grouped.values() if g["category"] == "nightly"]
        if nightly_days:
            span_start = min(nightly_days)
            day = span_start
            while day <= today:
                grouped.setdefault(("nightly", day), {"category": "nightly", "day": day, "entries": []})
                day += timedelta(days=1)
            if filters.get("date_from"):
                for key in [k for k, g in grouped.items() if g["category"] == "nightly" and g["day"] < filters["date_from"]]:
                    if not grouped[key]["entries"]:
                        del grouped[key]
            if filters.get("date_to"):
                for key in [k for k, g in grouped.items() if g["category"] == "nightly" and g["day"] > filters["date_to"]]:
                    if not grouped[key]["entries"]:
                        del grouped[key]

    groups = []
    for group in grouped.values():
        day = group["day"]
        if group["category"] == "nightly" and gap_checks:
            if day < today or local_now.time() >= NIGHTLY_GRACE:
                present = {e["action_key"] for e in group["entries"]}
                owner = group["entries"][0]["profile"] if group["entries"] else None
                for action, label in NIGHTLY_JOBS:
                    if action not in present:
                        group["entries"].append(
                            {
                                "profile": owner,
                                "action": label,
                                "status": "not_run",
                                "item_count": None,
                                "detail": f"Did not run. No log entry by {NIGHTLY_GRACE:%H:%M}.",
                                "imported_titles": [],
                                "imported_titles_more": 0,
                                "error_message": "",
                                "timestamp": None,
                                "duration_seconds": None,
                                "category": "nightly",
                                "provider": "",
                                "direction": "",
                                "action_key": action,
                                "day": day,
                            }
                        )
        if not group["entries"]:
            continue
        real = [e for e in group["entries"] if e["timestamp"]]
        group["latest"] = max((e["timestamp"] for e in real), default=timezone.make_aware(datetime.combine(day, time.min)))
        # Newest first (oldest first when asked); a "not run" row has no time,
        # so it sorts with the later jobs - the nightly list is already in
        # schedule order, which is the order a missing job would have run in.
        order = {action: i for i, (action, _label) in enumerate(NIGHTLY_JOBS)}

        def sort_key(e):
            return (e["timestamp"] or group["latest"], order.get(e["action_key"], 0))

        group["entries"].sort(key=sort_key, reverse=not oldest_first)
        group["title"] = _group_title(group["category"], group["entries"], day)
        group["pair"] = (group["entries"][0]["profile"].pk if group["entries"][0]["profile"] else None, group["entries"][0]["provider"])
        group["day_label"] = _day_label(day, today)
        groups.append(_finish_group(group, now))

    counts = {key: 0 for key, _label in LOG_CATEGORIES}
    for group in groups:
        counts[group["category"]] += 1
    if category in _LOG_CATEGORY_KEYS:
        groups = [g for g in groups if g["category"] == category]
    groups.sort(key=lambda g: (g["day"], g["latest"]), reverse=not oldest_first)
    problems = [g for g in sorted(groups, key=lambda g: g["latest"], reverse=True) if g["problem"]]
    # Failures from a service whose key has since been removed are history:
    # its jobs now skip quietly, so they shouldn't keep "Needs attention" lit.
    from . import instance_config

    can_sync = {}
    for g in problems:
        if g["category"] != "nightly" and g["pair"][1] and g["pair"] not in can_sync:
            can_sync[g["pair"]] = instance_config.pair_can_sync(*g["pair"])
    problems = [g for g in problems if g["category"] == "nightly" or not g["pair"][1] or can_sync[g["pair"]]]
    if dismissed_at:
        problems = [g for g in problems if _latest_problem_at(g) > dismissed_at]
    sentenced = [g for g in problems if not (g["category"] == "syncs" and g["pair"] in covered_syncs)]
    summary = {
        "category_counts": counts,
        "entry_count": sum(g["total"] - g["not_run"] for g in groups),
        "problem_count": len(problems),
        "problem_sentences": [_problem_sentence(g) for g in sentenced[:4]],
        "problem_more": max(0, len(sentenced) - 4),
    }
    return Paginator(groups, page_size).get_page(page_number), summary


def titles_needing_release_sync():
    """Titles worth polling TMDB for upcoming releases - anything with a
    WatchProgress row (any status), watchlist membership, or plain watch
    history. The watch-history leg matters in practice: nothing in this
    app ever sets WatchProgress to WATCHING (see calendar_releases()'s
    docstring), so without it, a show a household is mid-way through via
    Trakt/Simkl/CSV import - with no WatchProgress row of any kind - would
    never get its upcoming episodes checked. Instance-wide, not
    profile-scoped: a release date is a fact about the Title, shared
    across every household profile that cares about it;
    calendar_releases()/up_next() do the per-profile filtering at read
    time. TMDB-id filtering happens per-title in Python inside
    release_sync.sync_title_releases, not here, matching the
    title.external_ids.get("tmdb") idiom already used in views.py."""
    # IN-subqueries, not LEFT JOINs to all three tables + DISTINCT: the joins
    # multiplied a title's rows by its history size before collapsing them.
    return Title.objects.filter(
        Q(id__in=WatchProgress.objects.values("title_id"))
        | Q(id__in=WatchListItem.objects.values("title_id"))
        | Q(id__in=WatchEvent.objects.values("title_id"))
    )


def ready_to_watch_queue(profile, queue_size=3):
    """The Calendar sidebar's featured card — the next *already-released*
    episode for whatever this profile most recently progressed (not a
    future release; that's the agenda below it). Movies have no "next
    episode" concept, so they're excluded from consideration."""
    progress = (
        WatchProgress.objects.filter(profile=profile, status=WatchProgress.Status.WATCHING)
        .exclude(title__media_type=MediaType.MOVIE)
        .exclude(current_episode__isnull=True)
        .select_related("title", "current_episode")
        .order_by("-updated_at")
        .first()
    )
    if not progress:
        return None, []

    # The next episode and the ones after it, from TMDB's season lists
    # (completion.next_episode_key): the local Episode rows are sparse, so
    # walking them skipped every episode that has no row yet.
    title = progress.title
    plays = completion.episode_plays(profile, title)
    upcoming = []
    first, _changed = completion.resolve_current_episode(profile, title, progress, plays)
    if first is not None:
        upcoming.append(first)
        now = timezone.now()
        while len(upcoming) < queue_size:
            ahead = plays + [(e.season, e.episode, now) for e in upcoming]
            key = completion.next_episode_key(title, ahead)
            if not key or key is completion.UNKNOWN:
                break
            upcoming.append(completion.episode_row(title, key))
    if not upcoming:
        return None, []

    featured, rest = upcoming[0], upcoming[1:]
    return {"title": progress.title, "episode": featured}, [{"title": progress.title, "episode": e} for e in rest]


def visible_lists(profile):
    """Lists index — every list this profile can see (owned + shared),
    with just enough prefetched to render the cover collage + count
    without a query per card."""
    return (
        WatchList.objects.filter(Q(profile=profile) | Q(is_shared=True))
        .select_related("profile")
        .prefetch_related("items__title")
        .distinct()
    )


def natural_name_key(name):
    """'List 2' before 'List 10': runs of digits compare as numbers (Q23)."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", (name or "").casefold())]


def list_order_key(profile):
    """My order (mockup 09): your own Watchlist first, then your lists, then the
    household's shared ones, each by natural name."""
    pid = getattr(profile, "pk", None)
    return lambda wl: (
        not (wl.is_watchlist and wl.profile_id == pid),
        wl.profile_id != pid,
        natural_name_key(wl.name),
    )


def addable_lists(profile):
    """Lists this profile can add a title to: its own, and shared lists it was made an
    editor of (WatchList.can_edit, the same rule add_to_list checks). Q22."""
    if profile is None:
        return []
    lists = (
        WatchList.objects.filter(Q(profile=profile) | Q(is_shared=True, editors=profile))
        .select_related("profile").distinct()
    )
    return sorted(lists, key=list_order_key(profile))


def featured_lists():
    """Dashboard's Featured Lists rail - owner-curated (views.
    toggle_list_featured), shown to every profile regardless of who
    created the list. is_shared is required alongside is_featured since
    featuring a private list wouldn't be visible to anyone else anyway."""
    return (
        WatchList.objects.filter(is_shared=True, is_featured=True)
        .select_related("profile")
        .prefetch_related("items__title")
        .order_by("name")
    )


def _days_and_hours_display(total_minutes):
    """(whole rounded day count, "Nh Mm" display string) for a duration -
    the Stats page's "Combined" rows lead with days (rounded to the
    nearest whole day - 430.6 rounds up to 431, not truncated down to
    430) and show the precise hour/minute figure alongside it in
    parentheses, the reverse of stats_overview()/watch_time_breakdown()'s
    older hours-first total_watch_hours/total_watch_days and combined
    "hours"/"days" keys (kept as-is - profile_popup.html still reads
    those directly)."""
    days = round(total_minutes / (24 * 60))
    hours, minutes = divmod(int(total_minutes), 60)
    hours_display = f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return days, hours_display


def stats_overview(profile):
    """Lifetime totals for the Stats page hero + donut — deliberately not
    year-scoped, unlike Dashboard's quick_stats()."""

    def _compute():
        events = WatchEvent.objects.filter(profile=profile)
        total_minutes = (
            events.aggregate(total=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))["total"]
            or 0
        )
        total_hours = round(total_minutes / 60)
        total_watch_days_rounded, total_watch_hours_display = _days_and_hours_display(total_minutes)

        cur, longest = streaks(profile)

        type_counts = dict(events.values_list("title__media_type").annotate(c=Count("id")).order_by())
        total_events = sum(type_counts.values())

        def pct(media_type):
            return round(type_counts.get(media_type, 0) / total_events * 100) if total_events else 0

        # "Completion efficiency" - of every show whose progress has
        # actually been resolved one way or another (finished or
        # dropped), how many got finished. Deliberately excludes
        # WATCHING/PLANNED - those haven't been resolved yet, so counting
        # them as "not completed" would penalize a show still in progress
        # the same as one abandoned.
        completed_shows = WatchProgress.objects.filter(
            profile=profile,
            status=WatchProgress.Status.COMPLETED,
            title__media_type__in=[MediaType.TV, MediaType.ANIME],
        ).count()
        dropped_shows = WatchProgress.objects.filter(
            profile=profile,
            status=WatchProgress.Status.DROPPED,
            title__media_type__in=[MediaType.TV, MediaType.ANIME],
        ).count()
        resolved_shows = completed_shows + dropped_shows

        return {
            "current_streak": cur,
            "longest_streak": longest,
            "dial_pct": min(100, round(cur / longest * 100)) if longest else 0,
            "total_watch_hours": total_hours,
            "total_watch_days": round(total_hours / 24, 1),
            "total_watch_days_rounded": total_watch_days_rounded,
            "total_watch_hours_display": total_watch_hours_display,
            # "watched" (unique titles) vs "plays" (every watch, rewatches
            # included) - the same distinction Trakt/Simkl draw ("2,034
            # movies (2,773 plays)"). movies_watched previously *was* the
            # plays count mislabeled as a movie count, which reads as
            # "2,773 different movies" when it's actually far fewer
            # unique titles rewatched a lot - confirmed against a real
            # account where the two numbers differed by 700+.
            "movies_watched": events.filter(title__media_type=MediaType.MOVIE)
            .values("title_id")
            .distinct()
            .count(),
            "movies_plays": events.filter(title__media_type=MediaType.MOVIE).count(),
            "shows_completed": completed_shows,
            "completion_efficiency_pct": round(completed_shows / resolved_shows * 100, 1) if resolved_shows else None,
            "episodes_logged": events.filter(episode__isnull=False).count(),
            "split": {
                "movie_pct": pct(MediaType.MOVIE),
                "tv_pct": pct(MediaType.TV),
                "anime_pct": pct(MediaType.ANIME),
            },
        }

    return _cache_get_or_set(f"stats:overview:{profile.id}", STATS_PAGE_TTL, _compute)


def monthly_stats(profile, today=None):
    """Dashboard sidebar's Monthly Stats panel - this calendar month's
    watch time/episode count, the percent change in hours watched vs
    last calendar month, and the same movie/TV/anime split
    stats_overview() computes lifetime, scoped to this month instead.
    Deliberately media-type split, not a genre breakdown - Title has no
    genre data of its own to split by (TMDB's genre ids are only ever
    used transiently, for Discover's own live API calls), so this reuses
    the split stats_overview() already has a precedent for instead of
    adding new genre storage just for one dashboard panel."""
    today = today or timezone.localdate()

    def _compute():
        month_start = today.replace(day=1)
        last_month_end = month_start - timedelta(days=1)
        last_month_start = last_month_end.replace(day=1)

        events = WatchEvent.objects.filter(profile=profile, watched_at__date__gte=month_start)
        total_minutes = (
            events.aggregate(total=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))["total"]
            or 0
        )
        last_month_minutes = (
            WatchEvent.objects.filter(
                profile=profile, watched_at__date__gte=last_month_start, watched_at__date__lte=last_month_end
            ).aggregate(total=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))["total"]
            or 0
        )
        pct_change = (
            round((total_minutes - last_month_minutes) / last_month_minutes * 100) if last_month_minutes else None
        )

        type_counts = dict(events.values_list("title__media_type").annotate(c=Count("id")).order_by())
        total_events = sum(type_counts.values())

        def pct(media_type):
            return round(type_counts.get(media_type, 0) / total_events * 100) if total_events else 0

        # Hours per ISO week for the weeks of this month so far (the
        # Dashboard's This month bars), and how many movies were watched.
        minutes_by_day = dict(
            events.values_list("watched_at__date")
            .annotate(m=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))
            .order_by()
        )
        weeks = {}
        day = month_start
        while day <= today:
            iso = day.isocalendar()
            weeks.setdefault((iso[0], iso[1]), 0)
            weeks[(iso[0], iso[1])] += minutes_by_day.get(day, 0) or 0
            day += timedelta(days=1)
        week_list = [{"label": f"W{w}", "hours": round(m / 60, 1)} for (_, w), m in weeks.items()]
        peak = max((w["hours"] for w in week_list), default=0)
        for w in week_list:
            w["percent"] = round(w["hours"] / peak * 100) if peak else 0
            w["is_peak"] = bool(peak) and w["hours"] == peak

        return {
            "hours": round(total_minutes / 60, 1),
            "movies": events.filter(episode__isnull=True, title__media_type=MediaType.MOVIE).values("title_id").distinct().count(),
            "weeks": week_list,
            "episodes_logged": events.filter(episode__isnull=False).count(),
            "pct_change_vs_last_month": pct_change,
            "split": {
                "movie_pct": pct(MediaType.MOVIE),
                "tv_pct": pct(MediaType.TV),
                "anime_pct": pct(MediaType.ANIME),
            },
        }

    return _cache_get_or_set(f"stats:monthly:v2:{profile.id}:{today.isoformat()}", DASHBOARD_STATS_TTL, _compute)


def format_duration(total_minutes):
    """"2d 17h 58m" / "22h 21m" / "45m" - matches how Trakt/Simkl format
    their own watch-time breakdowns, which is why this exists separately
    from stats_overview's plain "{hours}h" figure."""
    days, rem = divmod(int(total_minutes), 24 * 60)
    hours, minutes = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if days or hours:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


def format_hm(total_minutes):
    """Minutes as "6h 48m" or "45m", never days: the one format every value
    inside a Stats chart or ranked list uses, so "6.8h" or "2d 1h 26m"
    never sits next to "1h 38m"."""
    h, m = divmod(round(total_minutes), 60)
    return f"{h:,}h {m}m" if h else f"{m}m"


def watch_time_breakdown(profile):
    """Per-type (Movies/TV/Anime) watch time + count, split into last-30-
    days and all-time buckets - the single combined "Total watch time"
    figure in stats_overview() doesn't break down by type or time window
    the way Trakt/Simkl's own stats pages do. Each bucket also carries
    its own "combined" total (hours/days, same shape and rounding as
    stats_overview()'s own all-time total_watch_hours/total_watch_days)
    so a "Combined" row can sit under Last 30 days the same way one
    already does under All time - the all-time template row still reads
    from stats_overview() directly rather than this one, to avoid two
    call sites computing what should be the identical lifetime figure."""

    def _compute():
        media_types = [MediaType.MOVIE, MediaType.TV, MediaType.ANIME]

        def bucket(events):
            # One aggregate() call with a conditional Sum/Count per media
            # type, instead of the 3x2 separate queries a per-type loop
            # would issue - each call site (last_30_days/all_time)
            # previously cost 6 round trips for what's really one
            # GROUP-BY-shaped question.
            agg_kwargs = {}
            for media_type in media_types:
                agg_kwargs[f"{media_type}_minutes"] = Sum(
                    Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0),
                    filter=Q(title__media_type=media_type),
                )
                agg_kwargs[f"{media_type}_count"] = Count("id", filter=Q(title__media_type=media_type))
            totals = events.aggregate(**agg_kwargs)

            result = {}
            combined_minutes = 0
            for media_type in media_types:
                minutes = totals[f"{media_type}_minutes"] or 0
                result[media_type] = {
                    "duration": format_duration(minutes),
                    "minutes": minutes,
                    "count": totals[f"{media_type}_count"] or 0,
                }
                combined_minutes += minutes
            combined_hours = round(combined_minutes / 60)
            days_rounded, hours_display = _days_and_hours_display(combined_minutes)
            result["combined"] = {
                "minutes": combined_minutes,
                "hours": combined_hours,
                "days": round(combined_hours / 24, 1),
                "days_rounded": days_rounded,
                "hours_display": hours_display,
            }
            return result

        events = WatchEvent.objects.filter(profile=profile)
        now = timezone.now()
        last_30_days = bucket(events.filter(watched_at__gte=now - timedelta(days=30)))

        # Volume delta vs. the 30 days immediately before that - same
        # pct-change shape as monthly_stats()'s calendar-month comparison,
        # just over a fixed rolling window instead of calendar months so
        # it means the same thing regardless of where in the month
        # "today" is.
        prior_30_days_minutes = (
            events.filter(watched_at__gte=now - timedelta(days=60), watched_at__lt=now - timedelta(days=30))
            .aggregate(total=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))["total"]
            or 0
        )
        last_30_days_minutes = last_30_days["combined"]["minutes"]
        last_30_days["pct_change_vs_prior_30_days"] = (
            round((last_30_days_minutes - prior_30_days_minutes) / prior_30_days_minutes * 100)
            if prior_30_days_minutes
            else None
        )

        return {
            "last_30_days": last_30_days,
            "all_time": bucket(events),
        }

    return _cache_get_or_set(f"stats:watch_time:{profile.id}", STATS_PAGE_TTL, _compute)


# How many name matches the library search pulls (one query) before ranking
# and trimming to the page's limit.
LIBRARY_SEARCH_POOL = 200


def search_library(query, media_type=None, limit=24, variants=()):
    """The search page's "In your library" half. Matches against
    Title.search_name (lowercase, no accents or punctuation - see
    search_text), so "one punch man" finds "One-Punch Man" and "pokemon"
    finds "Pokémon": every word of the query must appear in the name, or -
    for "spiderman" against "Spider-Man" - the query with its spaces
    removed must appear in the name with its spaces removed. Best match
    first (exact, then prefix, then all words present - the same tiers as
    the TMDB half, search_text.match_tier), then by name. One query,
    whatever the library size. Works the same on SQLite and Postgres (only
    contains/Replace, no unaccent)."""
    words = search_text.tokens(query)
    if not words:
        return []
    compact_query = search_text.compact(query)
    all_words = Q()
    for word in words:
        all_words &= Q(search_name__contains=word)
    qs = (
        Title.objects.annotate(_compact_name=Replace("search_name", Value(" "), Value("")))
        .filter(all_words | Q(_compact_name__contains=compact_query))
    )
    if media_type and media_type != "all":
        qs = qs.filter(media_type=media_type)
    pool = list(qs.order_by("name")[:LIBRARY_SEARCH_POOL])
    queries = [query, *variants]
    pool.sort(key=lambda t: (search_text.match_tier(queries, t.name), t.name.lower()))
    return pool[:limit]


def watched_by_both(profile_a, profile_b):
    """How many distinct titles both profiles have at least one play of -
    one query (a subquery, not two round trips and a Python intersection)."""
    return (
        WatchEvent.objects.filter(
            profile=profile_b,
            title_id__in=WatchEvent.objects.filter(profile=profile_a).values("title_id"),
        )
        .values("title_id")
        .distinct()
        .count()
    )


def days_or_hours(minutes):
    """Watch time the way the popup shows it - whole days from a day up,
    else whole hours, in words (mockup 43: "25 days"); never "25d 8h 26m"."""
    if minutes >= 24 * 60:
        n = round(minutes / 1440)
        return f"{n:,} day{'s' if n != 1 else ''}"
    n = round(minutes / 60)
    return f"{n:,} hour{'s' if n != 1 else ''}"


# The popup's "Recently watched" groups the latest plays by title; this many
# of the newest events are fetched (one query) and the newest few groups kept.
POPUP_RECENT_WINDOW = 60
POPUP_RECENT_GROUPS = 4


def popup_recent_groups(profile, now=None):
    """Newest plays grouped by title, newest group first. A show's repeated
    episodes become one row ("S9E1-E8 · 2 sittings", sittings by the same
    6-hour rule as the Activity tab); a movie row carries its latest
    rating. One query."""
    now = now or timezone.now()
    events = list(
        WatchEvent.objects.filter(profile=profile)
        .select_related("title", "episode")
        .order_by("-watched_at")[:POPUP_RECENT_WINDOW]
    )
    groups, order = {}, []
    for e in events:
        if e.title_id not in groups:
            groups[e.title_id] = []
            order.append(e.title_id)
        groups[e.title_id].append(e)
    rows = []
    for title_id in order[:POPUP_RECENT_GROUPS]:
        evs = groups[title_id]
        title = evs[0].title
        latest = evs[0].watched_at
        row = {"title": title, "ago": sittings.ago_text(now - latest), "rating": None, "detail": ""}
        if title.media_type == MediaType.MOVIE:
            row["rating"] = next((e.user_rating for e in evs if e.user_rating), None)
            row["detail"] = "Movie" + (f", rated {row['rating']} / 10" if row["rating"] else "")
        else:
            plays = [
                sittings.Play(e.watched_at, e.episode.season if e.episode else None, e.episode.episode if e.episode else None)
                for e in evs
            ]
            multi_season = len({p.season for p in plays if p.episode is not None}) > 1
            n = len(sittings.group_sittings(plays))
            # Always with the season, "S9E1 to S9E11" (0.208.2, mockup 43).
            label = sittings.episodes_label(plays, True, joiner=" to ")
            row["detail"] = ", ".join(
                part for part in (label, f"{n} sitting{'s' if n != 1 else ''}") if part
            )
        rows.append(row)
    return rows


def profile_popup_context(viewer, target):
    """Everything the household profile popup shows. A profile that keeps
    its activity private (share_activity off) gets only name and member-
    since - no stats call is made for it at all, so no count, match figure
    or recent play can leak. A fixed number of queries however much
    history either profile has."""
    context = {
        "target": target,
        "is_self": viewer.pk == target.pk,
        "joined_today": bool(target.created_at) and timezone.localtime(target.created_at).date() == timezone.localdate(),
    }
    if viewer.pk != target.pk and not target.share_activity:
        context["private"] = True
        return context

    overview = stats_overview(target)
    breakdown = watch_time_breakdown(target)

    def split(bucket):
        types = (MediaType.MOVIE, MediaType.TV, MediaType.ANIME)
        total = sum(bucket[t].get("minutes", 0) for t in types)
        rows = []
        for t, noun in ((MediaType.MOVIE, "play"), (MediaType.TV, "episode"), (MediaType.ANIME, "episode")):
            minutes = bucket[t].get("minutes", 0)
            count = bucket[t]["count"]
            rows.append(
                {
                    "type": t,
                    "label": {"movie": "Movies", "tv": "TV shows", "anime": "Anime"}[t],
                    "time": days_or_hours(minutes),
                    "count": f"{count:,} {noun}{'s' if count != 1 else ''}",
                    "pct": round(minutes / total * 100, 1) if total else 0,
                }
            )
        return rows if total else []

    context.update(
        {
            "movies_watched": overview["movies_watched"],
            "shows_completed": overview["shows_completed"],
            "watch_hours": f"{overview['total_watch_hours']:,} h",
            "watch_hours_n": overview["total_watch_hours"],
            "current_streak": overview["current_streak"],
            "longest_streak": overview["longest_streak"],
            "split_30": split(breakdown["last_30_days"]),
            "split_all": split(breakdown["all_time"]),
            "top_genres": top_genres(target, limit=3),
            "recent_groups": popup_recent_groups(target),
        }
    )
    if not context["is_self"]:
        taste = taste_compatibility(viewer, target)
        both = watched_by_both(viewer, target)
        you_and = {
            "match": taste["overlap_pct"] if taste else None,
            "both": both or None,
            "genre": taste["top_shared_genre"] if taste else None,
        }
        # Each figure is hidden when it can't be computed; nothing at all
        # to show means no section.
        if any(v is not None for v in you_and.values()):
            context["you_and"] = you_and
    return context


def format_duration_compact(total_minutes):
    """Single-unit duration for the genre chart's badges - "86d"/"18h"/
    "45m", picking the largest unit that's still >= 1. Distinct from
    format_duration's multi-unit "Xd Xh Xm", which is too long to sit
    inside a narrow genre-bar segment or a small MOST/LEAST badge."""
    days = int(total_minutes) // (24 * 60)
    if days:
        return f"{days}d"
    hours = int(total_minutes) // 60
    if hours:
        return f"{hours}h"
    return f"{int(total_minutes)}m"


def genre_breakdown(profile, media_type, metric="items", period="all"):
    """Per-genre breakdown for Stats' "Your top genres" panel (styled
    after Simkl's own genre chart) - by title/event count ("items") or
    total watch time ("duration"). Sorted descending, each genre's own
    share of the type's total as a rounded percentage - shares can be a
    point or two off summing to exactly 100, same rounding trade-off
    every other percentage breakdown in this app already makes.

    period ("30d", "year", "all"; stats_page.PERIODS) counts only the plays
    from its first local day on. A period's cached copy remembers that day,
    so tomorrow's page never reads yesterday's window.

    media_type None is every type at once (mockup 12's default): each row
    also carries its movies and episodes apart (movies / episodes,
    movie_pct of the row) for the split bar."""
    from .stats_page import period_start

    start = period_start(period, timezone.localdate())

    def _compute():
        qs = WatchEvent.objects.filter(profile=profile, title__genres__isnull=False)
        if media_type is not None:
            qs = qs.filter(title__media_type=media_type)
        if start is not None:
            first = timezone.make_aware(datetime.combine(start, time.min))
            qs = qs.filter(watched_at__gte=first)
            if period == "year":
                qs = qs.filter(watched_at__lt=timezone.make_aware(datetime.combine(date(start.year + 1, 1, 1), time.min)))
            else:
                qs = qs.filter(watched_at__lt=timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=1), time.min)))
        if media_type is None:
            value = Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)) if metric == "duration" else Count("id")
            by_genre = {}
            from django.db.models import BooleanField, ExpressionWrapper, Q

            grouped = (
                qs.annotate(is_movie=ExpressionWrapper(Q(episode__isnull=True), output_field=BooleanField()))
                .values_list("title__genres__name", "is_movie")
                .annotate(value=value)
                .order_by()
            )
            for name, is_movie, v in grouped:
                row = by_genre.setdefault(name, {"name": name, "movies": 0, "episodes": 0})
                row["movies" if is_movie else "episodes"] += v or 0
            rows = [r for r in by_genre.values() if r["movies"] + r["episodes"]]
            for r in rows:
                r["value"] = r["movies"] + r["episodes"]
            rows.sort(key=lambda r: (-r["value"], r["name"]))
            total = sum(r["value"] for r in rows)
            for r in rows:
                r["pct"] = round(r["value"] / total * 100) if total else 0
                r["movie_pct"] = round(r["movies"] * 100 / r["value"])
                r["episode_pct"] = 100 - r["movie_pct"]
                if metric == "duration":
                    r["display"] = format_duration_compact(r["value"])
                    r["split"] = f"{format_duration_compact(r['movies'])} of movies, {format_duration_compact(r['episodes'])} of episodes"
                else:
                    r["display"] = f"{r['value']:,} play{'s' if r['value'] != 1 else ''}"
                    r["split"] = f"{r['movies']:,} movie{'s' if r['movies'] != 1 else ''}, {r['episodes']:,} episode{'s' if r['episodes'] != 1 else ''}"
            return rows
        if metric == "duration":
            qs = (
                qs.values("title__genres__name")
                .annotate(value=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))
                .order_by("-value")
            )
        else:
            qs = qs.values("title__genres__name").annotate(value=Count("id")).order_by("-value")

        unit = ("movie", "movies") if media_type == MediaType.MOVIE else ("episode", "episodes")
        rows = [{"name": row["title__genres__name"], "value": row["value"]} for row in qs if row["value"]]
        total = sum(r["value"] for r in rows)
        for r in rows:
            r["pct"] = round(r["value"] / total * 100) if total else 0
            r["display"] = format_duration_compact(r["value"]) if metric == "duration" else f"{r['value']} {unit[0] if r['value'] == 1 else unit[1]}"
        return rows

    if start is None:
        return _cache_get_or_set(f"stats:genre:{profile.id}:{media_type}:{metric}", STATS_PAGE_TTL, _compute)
    cached = _cache_get_or_set(
        f"stats:genre:{profile.id}:{media_type}:{metric}:{period}", STATS_PAGE_TTL, lambda: (start.isoformat(), _compute())
    )
    if cached[0] != start.isoformat():
        from django.core.cache import cache

        cached = (start.isoformat(), _compute())
        try:
            cache.set(
                f"stats:genre:{profile.id}:{media_type}:{metric}:{period}",
                _StatsEntry(title_meta_generation(), cached),
                STATS_PAGE_TTL,
            )
        except Exception:
            logger.warning("Genre cache write failed for profile %s", profile.id, exc_info=True)
    return cached[1]


def top_genres(profile, limit=3):
    """Top N genres by watch count across every media type combined - the
    profile popup's compact chip row. Unlike genre_breakdown, which the
    full Stats page deliberately scopes to one media type at a time (with
    its own TV/Anime/Movies selector), the popup has no room for that
    selector, so this just combines everything into one ranking."""
    qs = (
        WatchEvent.objects.filter(profile=profile, title__genres__isnull=False)
        .values("title__genres__name")
        .annotate(value=Count("id"))
        .order_by("-value")[:limit]
    )
    return [{"name": row["title__genres__name"], "value": row["value"]} for row in qs if row["value"]]


def _genre_counts_by_profile(profiles):
    """{profile_id: {genre name: watch count}} for several profiles in one query."""
    counts = {p.id: {} for p in profiles}
    rows = (
        WatchEvent.objects.filter(profile__in=profiles, title__genres__isnull=False)
        .values("profile_id", "title__genres__name")
        .annotate(value=Count("id"))
        .values_list("profile_id", "title__genres__name", "value")
    )
    for profile_id, genre, value in rows:
        counts[profile_id][genre] = value
    return counts


def taste_compatibility_many(profile, others):
    """taste_compatibility(profile, other) for each of others. The pairs that
    aren't cached share one grouped query for everyone's genre counts, instead
    of two queries per pair (the Stats page's N+1 with a big household)."""
    others = list(others)
    loaded = []

    def counts_for(p):
        if not loaded:
            loaded.append(_genre_counts_by_profile([profile, *others]))
        return loaded[0].get(p.id, {})

    return [taste_compatibility(profile, other, counts_for=counts_for) for other in others]


def taste_compatibility(profile_a, profile_b, counts_for=None):
    """Stats page's "Taste Compatibility" panel - how much two profiles'
    genre tastes overlap, plus which shared genre they lean on most.
    Jaccard similarity (shared genres / either profile's total distinct
    genres) rather than a raw watch-count comparison, so a household
    member with a much bigger watch history doesn't automatically look
    "less compatible" just by virtue of a larger denominator. Returns
    None when either profile has no genre history at all - "0%
    overlap" would misleadingly read as "opposite tastes" when it
    really just means "nothing to compare yet".

    Cached (TTL-only, not signal-invalidated - see
    invalidate_profile_stats_cache's own docstring: this is a
    directional "compatibility score" between two profiles, not state,
    and there's no cheap way to enumerate "every pair involving profile
    X" to invalidate precisely without a registry). Only the symmetric
    overlap math (Jaccard similarity is order-independent) is cached
    under the sorted (a, b) pair key - the "profile" field below is
    directional (A viewing B's page needs profile_b=B, B viewing A's own
    page needs profile_b=A) and is always attached fresh outside the
    cache, so the two directions never collide on one cache entry."""

    def _compute():
        if counts_for is not None:
            counts_a, counts_b = counts_for(profile_a), counts_for(profile_b)
        else:
            both = _genre_counts_by_profile([profile_a, profile_b])
            counts_a, counts_b = both[profile_a.id], both[profile_b.id]
        genres_a, genres_b = set(counts_a), set(counts_b)
        if not genres_a or not genres_b:
            return None
        shared = genres_a & genres_b
        union = genres_a | genres_b
        top_shared_genre = max(shared, key=lambda g: counts_a[g] + counts_b[g]) if shared else None
        return {
            "overlap_pct": round(len(shared) / len(union) * 100),
            "top_shared_genre": top_shared_genre,
        }

    key_pair = tuple(sorted((profile_a.id, profile_b.id)))
    symmetric = _cache_get_or_set(f"stats:taste:{key_pair[0]}:{key_pair[1]}", STATS_PAGE_TTL, _compute)
    if symmetric is None:
        return None
    return {"profile": profile_b, **symmetric}


def year_breakdown(profile, media_type):
    qs = (
        WatchEvent.objects.filter(profile=profile, title__media_type=media_type)
        .values("title__year")
        .annotate(count=Count("id"))
        .order_by("title__year")
    )
    return [{"year": row["title__year"], "count": row["count"]} for row in qs]


def release_year_breakdown(profile):
    """Stats page's "Release years" panel - a decade histogram of every
    distinct title (movie, TV show, or anime) this profile has watched,
    bucketed by the title's own release year (Title.year - always set,
    never null), not watched_at. Distinct titles rather than events or
    duration, same reasoning as an achievement like Century Club: a
    handful of rewatches of one 90s movie shouldn't visually dominate
    the decade it's already counted once for. None when nothing's been
    watched yet, so the panel can show its own empty state instead of a
    zero-count chart."""

    def _compute():
        years = list(Title.objects.filter(watch_events__profile=profile).distinct().values_list("name", "year"))
        if not years:
            return None
        decade_counts = {}
        for _, year in years:
            decade_counts[(year // 10) * 10] = decade_counts.get((year // 10) * 10, 0) + 1
        max_count = max(decade_counts.values())
        oldest_name, oldest_year = min(years, key=lambda t: t[1])
        return {
            "decades": [
                {
                    "label": f"{decade % 100:02d}s",
                    "count": decade_counts[decade],
                    "pct": round(decade_counts[decade] / max_count * 100),
                }
                for decade in sorted(decade_counts)
            ],
            "oldest_name": oldest_name,
            "oldest_year": oldest_year,
            "latest_year": max(year for _, year in years),
        }

    return _cache_get_or_set(f"stats:release_years:{profile.id}", STATS_PAGE_TTL, _compute)


def heatmap_available_years(profile):
    years = {d.year for d in WatchEvent.objects.filter(profile=profile).dates("watched_at", "year")}
    years.add(timezone.localdate().year)
    return sorted(years, reverse=True)


def heatmap_counts_by_day(profile, year):
    qs = (
        WatchEvent.objects.filter(profile=profile, watched_at__year=year)
        .values("watched_at__date")
        .annotate(count=Count("id"))
    )
    return {row["watched_at__date"]: row["count"] for row in qs}


_WEEKDAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def daily_breakdown(profile, days=7):
    """Per-day watch duration for the last `days` days (today inclusive) -
    the Stats page's Daily Breakdown bar chart. Today's own label reads
    "Today" rather than its weekday name, and each day's height_pct is
    relative to the window's own peak day (not a fixed scale), matching
    the mockup's "12h 24m" label floating above the tallest bar."""

    def _compute():
        today = timezone.localdate()
        start = today - timedelta(days=days - 1)
        minutes_by_date = {
            row["watched_at__date"]: row["minutes"] or 0
            for row in (
                WatchEvent.objects.filter(profile=profile, watched_at__date__gte=start, watched_at__date__lte=today)
                .values("watched_at__date")
                .annotate(minutes=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))
            )
        }

        day_rows = []
        for i in range(days):
            d = start + timedelta(days=i)
            minutes = minutes_by_date.get(d, 0)
            day_rows.append(
                {
                    "label": "Today" if d == today else _WEEKDAY_LABELS[d.weekday()],
                    "date": d,
                    "minutes": minutes,
                    "duration": format_duration(minutes),
                    "hm": format_hm(minutes),
                }
            )

        peak_minutes = max((d["minutes"] for d in day_rows), default=0)
        for d in day_rows:
            d["height_pct"] = round(d["minutes"] / peak_minutes * 100) if peak_minutes else 0

        return {"days": day_rows, "peak_minutes": peak_minutes, "peak_duration": format_duration(peak_minutes)}

    return _cache_get_or_set(f"stats:daily_breakdown:v2:{profile.id}:{days}", STATS_PAGE_TTL, _compute)


def daily_average(profile, days=7):
    """Average per-day watch time over the last `days` days, with a delta
    vs. the preceding period of the same length (e.g. "+9m" - this
    window's daily average is 9 minutes higher than last window's)."""

    def _compute():
        today = timezone.localdate()

        def total_minutes(start, end):
            return (
                WatchEvent.objects.filter(profile=profile, watched_at__date__gte=start, watched_at__date__lte=end)
                .aggregate(total=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))["total"]
                or 0
            )

        current_start = today - timedelta(days=days - 1)
        previous_end = current_start - timedelta(days=1)
        previous_start = previous_end - timedelta(days=days - 1)

        current_avg = total_minutes(current_start, today) / days
        previous_avg = total_minutes(previous_start, previous_end) / days
        delta = round(current_avg) - round(previous_avg)

        return {
            "average_duration": format_duration(current_avg),
            "delta_positive": delta >= 0,
            "delta_label": f"{'+' if delta > 0 else '-'}{format_duration(abs(delta))}" if delta else None,
        }

    return _cache_get_or_set(f"stats:daily_average:{profile.id}:{days}", STATS_PAGE_TTL, _compute)


# (label, start_hour_inclusive, end_hour_exclusive) in the profile's local
# time - Night wraps past midnight (21:00-05:00), everything else doesn't.
_TIME_OF_DAY_BUCKETS = [
    ("Morning", 5, 12),
    ("Afternoon", 12, 17),
    ("Evening", 17, 21),
    ("Night", 21, 5),
]


def peak_hours(profile):
    """Lifetime distribution of watch events by time of day - which part
    of the day this household tends to watch in, for the Stats page's
    Peak Hours bars. Bucketed on watched_at's LOCAL hour (via ExtractHour's
    tzinfo param), not the UTC hour it's stored as - a single grouped
    query (at most 24 rows back) rather than fetching every WatchEvent."""

    def _compute():
        counts_by_hour = dict(
            WatchEvent.objects.filter(profile=profile)
            .annotate(hour=ExtractHour("watched_at", tzinfo=timezone.get_current_timezone()))
            .values("hour")
            .annotate(count=Count("id"))
            .values_list("hour", "count")
        )

        counts = {label: 0 for label, _, _ in _TIME_OF_DAY_BUCKETS}
        for hour, count in counts_by_hour.items():
            for label, start, end in _TIME_OF_DAY_BUCKETS:
                in_range = start <= hour < end if start < end else (hour >= start or hour < end)
                if in_range:
                    counts[label] += count
                    break

        max_count = max(counts.values(), default=0)
        return [
            {
                "label": label,
                "range": f"{start:02d}:00 - {end:02d}:00",
                "count": counts[label],
                "pct": round(counts[label] / max_count * 100) if max_count else 0,
            }
            for label, start, end in _TIME_OF_DAY_BUCKETS
        ]

    return _cache_get_or_set(f"stats:peak_hours:{profile.id}", STATS_PAGE_TTL, _compute)


def _feed_list_item_filter():
    """Who may see a list-add in the household feed - see activity_feed."""
    return (
        Q(added_by__isnull=True, watchlist__profile__share_activity=True)
        | Q(added_by=F("watchlist__profile"), added_by__share_activity=True)
        | (
            ~Q(added_by=F("watchlist__profile"))
            & Q(added_by__share_activity=True, watchlist__profile__share_activity=True, watchlist__is_shared=True)
        )
    )


def _feed_list_item_owner_filter(profile_id):
    return Q(added_by_id=profile_id) | Q(added_by__isnull=True, watchlist__profile_id=profile_id)


# The Activity page's Show menu (mockup 14): which kinds of row the feed holds.
FEED_SHOW = {
    "everything": None,
    "watched": {"watched", "rated"},
    "rated": {"rated"},
    "lists": {"added_to_list"},
    "badges": {"badge_tier", "level_up"},
}


def activity_days(profile_id=None, kinds=None, viewer=None):
    """Every local day with something in the household feed, newest first - what
    the Activity page pages over, so a busy day never pushes older days out (Q3).
    profile_id: only that member's days."""
    from django.db.models.functions import TruncDate

    from . import badges  # local: badges imports this module

    tz = timezone.get_current_timezone()
    events = WatchEvent.objects.filter(profile__share_activity=True)
    adds = WatchListItem.objects.filter(_feed_list_item_filter())
    if profile_id is not None:
        events = events.filter(profile_id=profile_id)
        adds = adds.filter(_feed_list_item_owner_filter(profile_id))
    if kinds is not None and "watched" not in kinds:
        events = events.filter(user_rating__isnull=False) if "rated" in kinds else events.none()
    days = set()
    if kinds is None or kinds & {"watched", "rated"}:
        days |= set(events.annotate(d=TruncDate("watched_at", tzinfo=tz)).values_list("d", flat=True).distinct().order_by())
    if kinds is None or "added_to_list" in kinds:
        days |= set(adds.annotate(d=TruncDate("added_at", tzinfo=tz)).values_list("d", flat=True).distinct().order_by())
    if kinds is None or kinds & {"badge_tier", "level_up"}:
        days |= {timezone.localtime(i["timestamp"], tz).date() for i in badges.feed_items(limit=500, profile_id=profile_id, viewer=viewer)}
    days.discard(None)
    return sorted(days, reverse=True)


def activity_feed(limit=30, profile_id=None, since=None, until=None, kinds=None, viewer=None):
    """What your household has been watching — merges two real, directly-
    derivable action types (watched/rated, added-to-list) across every
    profile. Only meaningful with >1 profile, which is exactly when the
    Activity page exists at all (spool-product-spec.md §5). Excludes any
    profile with share_activity=False (Settings → Privacy) entirely -
    not just muted, actually absent from the merged feed. Every episode
    watch/rate (grouped or standalone) carries completed_season/
    completed_series - see episode_totals_for_group's own docstring."""
    items, _capped = _feed_raw_items(limit, profile_id, since, until, kinds, viewer=viewer)
    return _finish_feed(items, limit)


def _feed_raw_items(limit, profile_id=None, since=None, until=None, kinds=None, viewer=None):
    """activity_feed's rows before grouping, newest first, and whether any
    source returned `limit` rows (so older ones may have been cut)."""
    items = []
    capped = False
    n_events = n_adds = 0
    events = WatchEvent.objects.filter(profile__share_activity=True)
    adds = WatchListItem.objects.filter(_feed_list_item_filter())
    if profile_id is not None:
        # The member filter runs in the query, before any cut (Q3).
        events = events.filter(profile_id=profile_id)
        adds = adds.filter(_feed_list_item_owner_filter(profile_id))
    if since is not None:
        events, adds = events.filter(watched_at__gte=since), adds.filter(added_at__gte=since)
    if until is not None:
        events, adds = events.filter(watched_at__lt=until), adds.filter(added_at__lt=until)
    if kinds is not None:
        # The Show menu (mockup 14) narrows in the query too.
        if "watched" not in kinds:
            events = events.filter(user_rating__isnull=False) if "rated" in kinds else events.none()
        if "added_to_list" not in kinds:
            adds = adds.none()
    for event in (
        events
        .select_related("profile", "title", "episode")
        .defer(*_FEED_DEFERRED)
        .order_by("-watched_at")[:limit]
    ):
        n_events += 1
        items.append(
            {
                "profile": event.profile,
                "timestamp": event.watched_at,
                "kind": "rated" if event.user_rating else "watched",
                "title": event.title,
                "episode": event.episode,
                "rating": event.user_rating,
                "source": event.source,
                "source_display": event.get_source_display() if event.source else "",
            }
        )
    # An item an editor added belongs to the editor and needs both people's
    # consent: the editor shares their activity, and the list's creator does
    # too and still has the list shared. Everything else (the creator's own
    # additions, items from before editors existed) belongs to the creator as before.
    for wli in (
        adds
        .select_related("watchlist__profile", "added_by", "title")
        .order_by("-added_at")[:limit]
    ):
        n_adds += 1
        items.append(
            {
                "profile": wli.added_by or wli.watchlist.profile,
                "timestamp": wli.added_at,
                "kind": "added_to_list",
                "title": wli.title,
                "watchlist": wli.watchlist,
            }
        )
    from . import badges  # local: badges imports this module

    if kinds is None or kinds & {"badge_tier", "level_up"}:
        badge_items = badges.feed_items(limit, profile_id=profile_id, since=since, until=until, viewer=viewer)
        capped = capped or len(badge_items) >= limit
        items.extend(badge_items)
    capped = capped or n_events >= limit or n_adds >= limit
    items.sort(key=lambda i: i["timestamp"], reverse=True)
    return items, capped


def _finish_feed(items, limit):
    """Group consecutive watches in the newest `limit` rows and mark season/
    series finales (the second half of activity_feed)."""
    grouped = _group_consecutive_watches(items[:limit])
    # A single (ungrouped) episode watch/rate never goes through
    # _build_group, so unlike watched_group it never got a completed_
    # season/completed_series check at all - a season or series finale
    # watched on its own (not as part of a binge run) showed no
    # indication of that. Computed here, after grouping, so this only
    # ever runs once per item that's actually going to be shown
    # standalone - a binge's own check already happened once, inside
    # _build_group, for the whole run.
    for item in grouped:
        if item.get("kind") in ("watched", "rated") and item.get("episode") is not None:
            _, item["completed_season"], item["completed_series"] = episode_totals_for_group(
                item["title"], (item["episode"].season, item["episode"].episode)
            )
    return grouped


def activity_feed_for_days(days, day_start, limit_per_day, profile_id=None, kinds=None, viewer=None):
    """The Household page's feed for a page of days (newest first): one fetch
    for the whole window, split by local day, each day cut to limit_per_day
    and grouped on its own - the same result as activity_feed() per day, with
    a fraction of the queries. When a source hits the window's cap (a very
    busy stretch), it falls back to one activity_feed() per day so no day can
    be crowded out (Q3)."""
    days = list(days)
    if not days:
        return []
    since, until = day_start(min(days)), day_start(max(days) + timedelta(days=1))
    items, capped = _feed_raw_items(limit_per_day * len(days), profile_id, since, until, kinds, viewer=viewer)
    feed = []
    if capped:
        for day in days:
            feed.extend(activity_feed(
                limit=limit_per_day, profile_id=profile_id,
                since=day_start(day), until=day_start(day + timedelta(days=1)), kinds=kinds, viewer=viewer,
            ))
        return feed
    by_day = {}
    for item in items:
        by_day.setdefault(timezone.localtime(item["timestamp"]).date(), []).append(item)
    for day in days:
        feed.extend(_finish_feed(by_day.get(day, []), limit_per_day))
    return feed


def _group_key(item):
    """What "run" an item could join, or None if this kind never groups.
    Episode watches group per (profile, title) - a show binge. Movie
    watches group per profile alone, not per title too - a movie marathon
    is almost always different films back to back, not the same one
    repeatedly. List-adds group per (profile, watchlist), not per title -
    the noisy case is bulk-adding many different titles to one list, same
    as the screenshot that prompted this. Ratings are always shown
    individually; each one is already a single meaningful entry."""
    if item["kind"] == "watched":
        if item["episode"] is not None:
            return ("episode", item["profile"].pk, item["title"].pk)
        return ("movie", item["profile"].pk)
    if item["kind"] == "added_to_list":
        return ("list", item["profile"].pk, item["watchlist"].pk)
    return None


MAX_GROUP_GAP = timedelta(hours=6)


def _group_consecutive_watches(items):
    """Collapses a run of consecutive (adjacent in the already-sorted feed,
    same _group_key, and no more than MAX_GROUP_GAP apart) events into one
    summary entry, so e.g. a 15-episode binge or a 13-title bulk list-add
    doesn't bury every other profile's activity under a wall of near-
    identical rows. The gap check matters as much as the key match: two
    real, hours-apart viewing sessions of the same show share the same
    _group_key (profile, title) but aren't the same sitting - without a
    cutoff they'd silently merge into one group whose single displayed
    timestamp is only honest for *some* of the episodes it claims to
    cover. Checked against the previous item in the run (a chain, not a
    span-from-the-start cap), so a long-but-continuous binge still stays
    one group as long as no single gap between consecutive episodes
    exceeds it."""
    grouped = []
    i = 0
    while i < len(items):
        item = items[i]
        key = _group_key(item)
        if key is None:
            grouped.append(item)
            i += 1
            continue
        run = [item]
        j = i + 1
        while (
            j < len(items)
            and _group_key(items[j]) == key
            and run[-1]["timestamp"] - items[j]["timestamp"] <= MAX_GROUP_GAP
        ):
            run.append(items[j])
            j += 1
        grouped.append(_build_group(key[0], run) if len(run) > 1 else item)
        i = j
    return grouped


def episode_totals_for_group(title, last_episode, details=None):
    """The real total_episodes/completed_season/completed_series triple for
    a show, shared by _build_group (Activity feed), activity_feed's own
    single-episode rows, and views._build_episode_group (History) - all
    three used to derive this from Episode.objects.filter(title=title), the
    locally-known episode rows, which only ever include whatever's actually
    been watched/browsed so far. That silently breaks the moment a show
    isn't 100% locally known: marking only Season 1 of Reacher (4 seasons)
    watched made "S1E8" both the last *locally created* episode and the
    count of them, so it read as "Series Completed" after a single season -
    confirmed live, not hypothetical. total_episodes now comes from TMDB's
    own count (get_tv_details, cached ~6h - already warm here in practice,
    since marking episodes watched just called completion.sync_show_
    completion, which fetches this exact same endpoint) with the old local-
    count as a fallback for a title with no tmdb id at all.

    `details` lets a caller that's already batch-fetched this show's own
    TMDB details (activity_feed, across its whole raw event list in one
    shared thread pool - see its own comment) pass them straight through
    instead of this doing its own call, which is otherwise still safe
    (cached) but wasteful to repeat per row. Every other caller leaves it
    None and this fetches it itself, same as before.

    last_episode is this specific group's own last episode by number,
    (season, episode) - completed_series is whether *that* is the show's
    real series finale (its last season's own last episode, per TMDB's
    season list), not "is the show fully watched as of right now" -
    reading current WatchProgress here instead (tried first, reverted)
    retroactively marked *every* History/Activity entry for a show
    "Series Completed" the instant it was eventually finished, including
    ones from long before that happened - confirmed live, a 2/64- and a
    16/64-episode entry, both from partway into season 1, both read
    "Series Completed" once the profile finished the whole 64-episode
    series much later. A past entry should only ever read that way if
    *it* was actually the one that finished the show. completed_season is
    the same idea scoped to just last_episode's own season, for a run/
    entry that ends a season without being the series finale."""
    if details is None:
        tmdb_id = title.external_ids.get("tmdb") if title.external_ids else None
        details = tmdb.get_tv_details(tmdb_id) if tmdb_id else None
    if details and details.get("number_of_episodes") and details.get("seasons"):
        total_episodes = details["number_of_episodes"]
        seasons = details["seasons"]
        final_season = max(seasons, key=lambda s: s["season_number"])
        completed_series = last_episode == (final_season["season_number"], final_season.get("episode_count"))
        this_season = next((s for s in seasons if s["season_number"] == last_episode[0]), None)
        completed_season = bool(this_season) and last_episode[1] == this_season.get("episode_count")
    else:
        # No TMDB data: the local Episode rows are only the episodes something
        # has touched, so they give neither a total nor a finale (0.208.2).
        total_episodes, completed_season, completed_series = None, False, False
    return total_episodes, completed_season, completed_series


def _build_group(group_type, run):
    """run is ordered newest-first (matches the feed's own sort)."""
    if group_type == "episode":
        episodes = [i["episode"] for i in run]
        first_by_ep = min(episodes, key=lambda e: (e.season, e.episode))
        last_by_ep = max(episodes, key=lambda e: (e.season, e.episode))
        range_label = f"S{first_by_ep.season}E{first_by_ep.episode}–S{last_by_ep.season}E{last_by_ep.episode}"
        total_runtime = sum(e.runtime_minutes for e in episodes if e.runtime_minutes)
        total_episodes, completed_season, completed_series = episode_totals_for_group(
            run[0]["title"], (last_by_ep.season, last_by_ep.episode)
        )
        return {
            "profile": run[0]["profile"],
            "timestamp": run[0]["timestamp"],
            "kind": "watched_group",
            "title": run[0]["title"],
            "count": len(run),
            "range_label": range_label,
            "episodes": run,
            "total_runtime_display": format_duration(total_runtime) if total_runtime else "",
            "total_episodes": total_episodes,
            "season": last_by_ep.season,
            "completed_season": completed_season,
            "completed_series": completed_series,
            "is_group": True,
        }
    if group_type == "movie":
        total_runtime = sum(i["title"].runtime_minutes for i in run if i["title"].runtime_minutes)
        return {
            "profile": run[0]["profile"],
            "timestamp": run[0]["timestamp"],
            "kind": "watched_movies_group",
            "count": len(run),
            "movies": run,
            "total_runtime_display": format_duration(total_runtime) if total_runtime else "",
            "is_group": True,
        }
    return {
        "profile": run[0]["profile"],
        "timestamp": run[0]["timestamp"],
        "kind": "added_to_list_group",
        "watchlist": run[0]["watchlist"],
        "count": len(run),
        "items": run,
        "is_group": True,
    }


def recently_watching_count(minutes=30):
    """Activity page header's "N watched recently" figure - profiles with
    a watch event logged in the last `minutes` minutes. Spool has no real
    presence/session tracking, so this is a loose "who's likely still
    around" proxy off existing WatchEvent timestamps, not a live signal -
    deliberately not called "actively watching" anywhere it's used."""
    since = timezone.now() - timedelta(minutes=minutes)
    return (
        WatchEvent.objects.filter(profile__share_activity=True, watched_at__gte=since)
        .values("profile_id")
        .distinct()
        .count()
    )


def household_leaderboard(period="week"):
    """Activity page's Household Leaderboard - every profile ranked by
    watch time over the selected window, each with a bar relative to
    whoever's on top. Same share_activity privacy gate as activity_feed()
    - a profile that's opted out of the shared feed isn't ranked against
    everyone else either. One query per profile rather than a single
    grouped aggregate - a household is a handful of profiles, not
    thousands, so the simpler per-profile form reads more clearly than a
    conditional-aggregate would for this little data."""
    since = timezone.now() - timedelta(days=365 if period == "year" else 7)
    rows = []
    for profile in Profile.objects.filter(share_activity=True):
        events = WatchEvent.objects.filter(profile=profile, watched_at__gte=since)
        minutes = (
            events.aggregate(total=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))["total"]
            or 0
        )
        if not minutes:
            continue
        rows.append(
            {
                "profile": profile,
                "minutes": minutes,
                "episode_count": events.filter(episode__isnull=False).count(),
                "movie_count": events.filter(episode__isnull=True, title__media_type=MediaType.MOVIE)
                .values("title_id")
                .distinct()
                .count(),
            }
        )
    rows.sort(key=lambda r: -r["minutes"])
    max_minutes = rows[0]["minutes"] if rows else 0
    for r in rows:
        r["duration"] = format_duration(r["minutes"])
        r["pct"] = round(r["minutes"] / max_minutes * 100) if max_minutes else 0
    return rows


def household_top_titles(limit=5, days=7):
    """Activity page's Household Top 5 - titles with the most WatchEvents
    logged by the household in the window, each with which profiles
    (small avatar dots) logged one, so a household member can see what's
    trending among everyone else without reading the whole feed."""
    since = timezone.now() - timedelta(days=days)
    counts = {}
    watcher_ids = {}
    for title_id, profile_id in WatchEvent.objects.filter(
        profile__share_activity=True, watched_at__gte=since
    ).values_list("title_id", "profile_id"):
        counts[title_id] = counts.get(title_id, 0) + 1
        watcher_ids.setdefault(title_id, set()).add(profile_id)
    if not counts:
        return []
    top_ids = sorted(counts, key=lambda t: -counts[t])[:limit]
    titles = Title.objects.in_bulk(top_ids)
    profiles = Profile.objects.in_bulk({pk for ids in watcher_ids.values() for pk in ids})
    return [
        {"title": titles[tid], "count": counts[tid], "watchers": [profiles[pk] for pk in watcher_ids[tid]]}
        for tid in top_ids
        if tid in titles
    ]


def plain_watch_count(profile, title):
    """How many episode-less WatchEvents this profile has logged for this
    title - deliberately narrower than "has any watch event at all" - a
    show with only individual episodes watched (no whole-title mark)
    shouldn't count toward the header's primary Watched toggle/popover,
    which would falsely claim the whole thing is done. Scoped to the
    plain events title_mark_watched/title_unmark_watched/
    title_unmark_last_watched actually own, not the episode browser's
    own separate, always-append rewatch log. A movie's own figure for
    title_watch_count/_badge_watch_counts below, and what the movie
    header popover's "Remove last/all watched" actions themselves
    operate on."""
    return WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=True).count()


def title_watch_count(profile, title):
    """Single-title version of _badge_watch_counts, for the title detail
    page's own header "Watched" button (title_local_context) - the
    library grids' poster card badge uses the batched version instead,
    but both need to agree on the same number for the same title. See
    _badge_watch_counts for exactly what this means for a show vs. a
    movie (a movie's plain-event count; a show's minimum watch count
    across every locally-known episode)."""
    if title.media_type == MediaType.MOVIE:
        return plain_watch_count(profile, title)
    counts = list(
        WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=False)
        .values("episode_id")
        .annotate(n=Count("id"))
        .values_list("n", flat=True)
    )
    return min(counts) if counts else plain_watch_count(profile, title)


def _badge_watch_counts(profile, titles, plain_counts=None):
    """Batched watched-button badge counts (the checkmark's ×N) for
    poster_action_context/discover_action_context - a movie's is its
    plain-event count (plain_watch_count, unchanged - also what the
    popover's "Remove last/all watched" actions themselves operate on).
    A show/anime has no equivalent single "watched" event (see
    title_mark_watched's movie-only gating in title_detail.html), so
    this instead takes the *minimum* watch count across every locally-
    known episode - an Episode row only exists once watched at least
    once (see episode_mark_watched), so this reads as "of the episodes
    you've engaged with, the least-rewatched one has been watched this
    many times." A DB-only approximation of "how many times have you
    watched this show start to finish" - the real thing would need
    TMDB's total episode count per title, a call this can't afford to
    make once per grid tile. Deliberately conservative: only partially
    rewatching a season keeps this low even if a few individual
    episodes were replayed many times. Falls back to the plain-event
    count for a show with no episode-level events at all (e.g.
    quick-marked via the plain checkmark instead of ever opening the
    episode browser), matching a movie's own behavior in that case."""
    title_ids = [t.pk for t in titles]
    if plain_counts is None:  # (discover_action_context counts them in its own title query)
        plain_counts = dict(
            WatchEvent.objects.filter(profile=profile, title_id__in=title_ids, episode__isnull=True)
            .values("title_id")
            .annotate(n=Count("id"))
            .values_list("title_id", "n")
        )
    show_ids = [t.pk for t in titles if t.media_type != MediaType.MOVIE]
    episode_counts_by_title = {}
    for title_id, n in (
        WatchEvent.objects.filter(profile=profile, title_id__in=show_ids, episode__isnull=False)
        .values("title_id", "episode_id")
        .annotate(n=Count("id"))
        .values_list("title_id", "n")
    ):
        episode_counts_by_title.setdefault(title_id, []).append(n)
    return {
        t.pk: min(episode_counts_by_title[t.pk]) if t.pk in episode_counts_by_title else plain_counts.get(t.pk, 0)
        for t in titles
    }


def title_watched(profile, title):
    """Whether this profile has ANY WatchEvent for this title - plain or
    per-episode. Wider than plain_watch_count>0 on purpose: a show watched
    entirely through the episode browser (see title_mark_season_watched/
    title_mark_all_seasons_watched) never logs a plain event, but is still
    genuinely watched for the poster card's own checkmark (poster_action_context's
    watched_by_title answers the same question for a grid; this is the
    single-title shape the watched-button fragment views need)."""
    return WatchEvent.objects.filter(profile=profile, title=title).exists()


def title_watch_history_context(profile, title):
    """The title detail page's "Your history" card - status line + recent
    plays - factored out of title_local_context so views that only change
    watch state (episode_mark_watched and friends) can re-render just this
    slice for an out-of-band swap without title_local_context's other,
    unrelated queries (ratings, lists)."""
    progress = WatchProgress.objects.filter(profile=profile, title=title).select_related("current_episode").first()
    events = list(
        WatchEvent.objects.filter(profile=profile, title=title)
        .select_related("episode")
        .order_by("-watched_at")
    )
    return {
        "title": title,
        "progress": progress,
        "recent_events": events[:10],
        "history_status": _history_status(title, progress, bool(events)),
        "timeline": _title_timeline(profile, title, events, progress),
        "activity": title_activity_you(profile, title, events),
        "household_enabled": household_enabled(profile),
    }


def title_household(viewer, title):
    """The title page's Household view: one row per profile that shares
    its activity (plus the viewer, always) - see household.py. A fixed
    handful of queries however many profiles there are (profiles, plays,
    progress, plus episode count for shows or watchlist membership for
    movies, plus the viewer's pending recommendations), grouped in
    Python. A profile with share_activity=False is never fetched at all,
    so it can't leak into a row, a lane, a count or an average."""
    tz = profile_zoneinfo(viewer)
    now = timezone.now().astimezone(tz)
    profiles = list(
        Profile.objects.filter(Q(pk=viewer.pk) | Q(share_activity=True)).order_by("display_name")
    )
    ids = [p.pk for p in profiles]

    plays = {pid: [] for pid in ids}
    ratings = {}
    for pid, watched_at, season, episode, is_rewatch, rating in (
        WatchEvent.objects.filter(title=title, profile_id__in=ids)
        .order_by("watched_at")
        .values_list("profile_id", "watched_at", "episode__season", "episode__episode", "is_rewatch", "user_rating")
    ):
        plays[pid].append(sittings.Play(watched_at.astimezone(tz), season, episode, is_rewatch))
        if rating:
            ratings[pid] = rating
    status = dict(
        WatchProgress.objects.filter(title=title, profile_id__in=ids).values_list("profile_id", "status")
    )
    recommended, replies = set(), {}
    reactions = dict(Recommendation.ReplyReaction.choices)
    for pid, replied_at, reaction, message in Recommendation.objects.filter(
        from_profile=viewer, title=title, to_profile_id__in=ids, status=Recommendation.Status.PENDING
    ).values_list("to_profile_id", "replied_at", "reply_reaction", "reply_message"):
        recommended.add(pid)
        if replied_at is not None:
            replies[pid] = {"reaction": reactions.get(reaction, ""), "message": message}
    is_movie = title.media_type == MediaType.MOVIE
    on_watchlist = (
        set(
            WatchListItem.objects.filter(
                title=title, watchlist__is_watchlist=True, watchlist__profile_id__in=ids
            ).values_list("watchlist__profile_id", flat=True)
        )
        if is_movie
        else set()
    )
    members = [
        {
            "profile": p,
            "plays": plays[p.pk],
            "rating": ratings.get(p.pk),
            "progress_status": status.get(p.pk),
            "on_watchlist": p.pk in on_watchlist,
            "recommended": p.pk in recommended,
            "reply": replies.get(p.pk),
        }
        for p in profiles
    ]
    if is_movie:
        return household.build_movie(members, viewer.pk, now)
    # The released total from TMDB (the progress bar's own figure), never the
    # count of local Episode rows, which can be far short of the real total.
    from .show_progress import released_total

    return household.build_tv(members, viewer.pk, released_total(title), now, tz)


def profile_zoneinfo(profile):
    """The profile's own Settings → Appearance timezone as a tzinfo, or the
    server's TIME_ZONE when blank/unknown - the same rule
    middleware.ProfileTimezoneMiddleware applies per request, so timeline
    times match every other time shown in the app."""
    for name in (getattr(profile, "timezone", ""), settings.TIME_ZONE):
        try:
            if name:
                return zoneinfo.ZoneInfo(name)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            continue
    return zoneinfo.ZoneInfo("UTC")


def household_enabled(profile):
    """Whether the title page shows the household view (and calls its tab
    "Activity"): there is at least one other profile to see or recommend
    to. Whether anyone's *activity* is visible there is a separate matter
    - profiles with share_activity off only ever appear as a
    "Recommend to" row. One cheap indexed query."""
    return Profile.objects.exclude(pk=profile.pk).exists()


_HISTORY_TONES = {
    WatchProgress.Status.COMPLETED: "success",
    WatchProgress.Status.WATCHING: "info",
    WatchProgress.Status.DROPPED: "error",
    WatchProgress.Status.PLANNED: "",
    WatchProgress.Status.ON_HOLD: "warning",
}


def _history_status(title, progress, has_events):
    """{"label", "tone"} for the Status chip - text always carries the
    meaning, tone is only the chip colour. Movies read "Watched" rather
    than "Completed"."""
    if progress is not None:
        label = progress.get_status_display()
        if title.media_type == MediaType.MOVIE and progress.status == WatchProgress.Status.COMPLETED:
            label = "Watched"
        return {"label": label, "tone": _HISTORY_TONES.get(progress.status, ""), "status": progress.status}
    if has_events and title.media_type == MediaType.MOVIE:
        return {"label": "Watched", "tone": "success", "status": "completed"}
    return None


def _title_timeline(profile, title, events, progress):
    plays = [
        sittings.Play(
            e.watched_at,
            e.episode.season if e.episode else None,
            e.episode.episode if e.episode else None,
            e.is_rewatch,
        )
        for e in events
    ]
    return sittings.build_timeline(
        title.media_type,
        plays,
        profile_zoneinfo(profile),
        timezone.now(),
        completed=progress is not None and progress.status == WatchProgress.Status.COMPLETED,
        h24=profile.time_format == Profile.TimeFormat.H24,
    )


def title_activity_you(profile, title, events=None, offset=0, after=None):
    """The Activity tab's "You" view (title_activity.py, mockups 47/48).
    events: the profile's WatchEvents for the title with their episode
    (title_watch_history_context already has them); fetched when None.
    offset > 0 or after (a title_activity.parse_cursor key) is a "Show more"
    page: only its rows are rendered."""
    from . import title_activity

    if events is None:
        events = list(
            WatchEvent.objects.filter(profile=profile, title=title).select_related("episode").order_by("-watched_at", "-id")
        )
    if not events:
        return None
    tz = profile_zoneinfo(profile)
    h24 = profile.time_format == Profile.TimeFormat.H24
    today = timezone.now().astimezone(tz).date()
    if title.media_type == MediaType.MOVIE:
        plays = [title_activity.APlay(e.id, e.watched_at.astimezone(tz), None, None, is_rewatch=e.is_rewatch) for e in events]
        return title_activity.build_movie(plays, title.runtime_minutes, h24, today, offset=offset, after=after)
    plays = [
        title_activity.APlay(
            e.id,
            e.watched_at.astimezone(tz),
            e.episode.season if e.episode else None,
            e.episode.episode if e.episode else None,
            name=(e.episode.name if e.episode else "") or "",
            runtime=(e.episode.runtime_minutes if e.episode else None) or title.runtime_minutes,
            is_rewatch=e.is_rewatch,
        )
        for e in events
    ]
    from . import show_progress

    data = title_activity.build_tv(plays, show_progress.released_total(title, cached_only=True), h24, 0, today, offset=offset, after=after)
    # Pictures and missing names for the episodes on this page only, from
    # TMDB's cached season data (never a network call while rendering).
    seasons = {i["season"] for r in data["rows"] for i in r["items"] if i["season"] is not None}
    eps = {}
    tmdb_id = (title.external_ids or {}).get("tmdb")
    if tmdb_id and seasons:
        with tmdb.cache_only():
            for s in seasons:
                for ep in (tmdb.get_season_details(tmdb_id, s) or {}).get("episodes") or []:
                    eps[(s, ep.get("episode_number"))] = ep
    for r in data["rows"]:
        for i in r["items"]:
            ep = eps.get((i["season"], i["episode"])) or {}
            i["still_url"] = ep.get("still_url")
            i["name"] = i["name"] or ep.get("name") or ""
    return data


def title_local_context(profile, title):
    """The title detail page's own-data half - watch/rating/list state -
    kept separate from the TMDB-sourced half (overview/cast/similar,
    fetched directly in the view) since this part never needs a network
    call and stays correct even without a TMDB_API_KEY configured."""
    latest_rating = (
        WatchEvent.objects.filter(profile=profile, title=title, user_rating__isnull=False)
        .order_by("-watched_at")
        .values_list("user_rating", flat=True)
        .first()
    )
    my_lists = addable_lists(profile)
    in_list_ids = set(
        WatchListItem.objects.filter(watchlist__in=[wl.pk for wl in my_lists], title=title).values_list("watchlist_id", flat=True)
    )
    watch_count = title_watch_count(profile, title)
    return {
        **title_watch_history_context(profile, title),
        "latest_rating": latest_rating,
        "my_lists": my_lists,
        "in_list_ids": in_list_ids,
        "is_watched": watch_count > 0,
        "watch_count": watch_count,
    }


def default_season_for_title(profile, title):
    """Which season the title detail page's episode browser should open
    on by default - the highest season number the profile has any
    watched episode in (picking up where they left off), or None if
    they haven't watched any episode of this show yet, in which case the
    view falls back to season 1."""
    return (
        WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=False)
        .order_by("-episode__season")
        .values_list("episode__season", flat=True)
        .first()
    )


def watched_episode_numbers(profile, title, season):
    """Episode numbers of the given season the profile has watched - for
    the episode browser's per-tile watched badge."""
    return set(
        WatchEvent.objects.filter(profile=profile, title=title, episode__season=season).values_list(
            "episode__episode", flat=True
        )
    )


def episode_watchers(viewer, title, season):
    """{episode_number: [Profile, ...]} for one season - the avatars on the
    title page's episode rows. Only the viewer and profiles that share
    their activity are ever looked at (same rule as title_household), so a
    profile with sharing off never shows up. Two queries, sorted by name."""
    profiles = {
        p.pk: p for p in Profile.objects.filter(Q(pk=viewer.pk) | Q(share_activity=True)).order_by("display_name")
    }
    seen = {}
    for pid, number in (
        WatchEvent.objects.filter(title=title, episode__season=season, profile_id__in=list(profiles))
        .values_list("profile_id", "episode__episode")
        .distinct()
    ):
        seen.setdefault(number, set()).add(pid)
    order = list(profiles)
    return {n: [profiles[pid] for pid in order if pid in ids] for n, ids in seen.items()}


def watched_episode_play_counts(profile, title, season):
    """{episode_number: play count} for the given season - the episode
    browser's per-tile ×N badge (episode_watched_button.html), same
    "how many times has this exact episode been played" figure the
    "manage plays" popover's own Watch again/Remove last/Remove all
    actions already operate on, just finally surfaced instead of only
    ever being a boolean checkmark."""
    return dict(
        WatchEvent.objects.filter(profile=profile, title=title, episode__season=season)
        .values_list("episode__episode")
        .annotate(n=Count("id"))
        .order_by()
    )


def watched_episode_counts_by_season(profile, title):
    """{season_number: distinct episode count watched}, across every
    season of this show - the season picker's own per-card progress bar
    (views._episode_panel_context). One grouped query (same
    .values_list().annotate(Count()) idiom used elsewhere in this
    module, e.g. stats' type_counts) instead of one query per season.
    distinct=True on the Count so a rewatch (a second WatchEvent for the
    same episode) doesn't inflate the count past that season's own
    actual episode total."""
    return dict(
        WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=False)
        .values_list("episode__season")
        .annotate(c=Count("episode", distinct=True))
        .order_by()
    )


def poster_action_context(profile, titles):
    """Batched version of title_local_context()'s watched/list-membership
    lookups, for a grid of poster cards (Dashboard's carousels, a list's
    item grid) - one query each instead of one-per-card, which title_local_context's
    single-title shape would turn into an N+1 if reused as-is here. Every
    title's pk is pre-seeded as a key in watched_by_title/list_membership
    (even with no matches), so poster_card.html's `|get_item:` lookups
    never hit a missing key."""
    title_ids = [t.pk for t in titles]
    watched_ids = set(
        WatchEvent.objects.filter(profile=profile, title_id__in=title_ids)
        .order_by()
        .values_list("title_id", flat=True)
        .distinct()
    )
    watched_by_title = {tid: tid in watched_ids for tid in title_ids}

    # The checkmark's ×N badge - see _badge_watch_counts for what this
    # means for a show vs. a movie. Note the popover's own "Remove
    # last/all watched" actions only ever touch *plain* events
    # regardless of what this badge shows - for a show watched via the
    # episode browser those stay harmless no-ops, same as before this
    # badge existed for shows at all.
    watch_count_by_title = _badge_watch_counts(profile, titles)

    # A show that's watched but not COMPLETED (mid-season, or a new
    # season aired since finishing an earlier one) shouldn't read as
    # "done" the same way a finished show or a watched movie does -
    # confirmed as real user feedback: the checkmark button gave no
    # visual difference between "watching S1E5 of 38" and "actually
    # finished the whole series", both a plain green check. A movie has
    # no such partial state (watched == fully watched, always), so this
    # is always False for one regardless of watched_by_title.
    completed_ids = set(
        WatchProgress.objects.filter(
            profile=profile, title_id__in=title_ids, status=WatchProgress.Status.COMPLETED
        ).values_list("title_id", flat=True)
    )
    in_progress_by_title = {
        t.pk: t.media_type != MediaType.MOVIE and watched_by_title[t.pk] and t.pk not in completed_ids
        for t in titles
    }

    my_lists = list(WatchList.objects.filter(profile=profile).order_by("name"))
    list_membership = {tid: set() for tid in title_ids}
    for title_id, list_id in WatchListItem.objects.filter(
        watchlist__profile=profile, title_id__in=title_ids
    ).values_list("title_id", "watchlist_id"):
        list_membership[title_id].add(list_id)

    # Movies that aren't out yet (0.213.0): their poster offers only "Add
    # to list" until watched. The date is TMDB's own release date, which
    # release_sync keeps as the MOVIE_RELEASE row; without a row it counts
    # as out, like the title page (views._awaiting_release).
    movie_ids = [t.pk for t in titles if t.media_type == MediaType.MOVIE]
    upcoming_titles = (
        set(
            ReleaseSchedule.objects.filter(
                title_id__in=movie_ids,
                release_type=ReleaseSchedule.ReleaseType.MOVIE_RELEASE,
                release_date__date__gt=timezone.localdate(),
            ).values_list("title_id", flat=True)
        )
        if movie_ids
        else set()
    )

    return {
        "watched_by_title": watched_by_title,
        "watch_count_by_title": watch_count_by_title,
        "in_progress_by_title": in_progress_by_title,
        "my_lists": my_lists,
        "list_membership": list_membership,
        "upcoming_titles": upcoming_titles,
    }


def discover_action_context(profile, items):
    """poster_action_context's counterpart for TMDB preview tiles
    (discover_tile.html - Movies & TV/Anime's grid, Dashboard's "Because
    you watched" row, title_detail's "similar" grid, search's TMDB-results
    section, a collection's movies) - these have no Title pk to key off,
    only a (media_type, tmdb_id) pair, and may or may not have a matching
    local Title row yet. Without this, a title already watched or listed
    (tracked previously, now reappearing on a Trending/Popular page or as
    a "similar" suggestion) always rendered as untracked - the whole
    reason this exists.

    Matched via two batched queries (one per tier below), not a per-item
    .filter().first() and not a plain __in either - see views.search's
    own per-result TMDB dedupe check for why __in itself is unsafe here:
    a JSONField key-transform's value round-trips through SQLite's
    json_extract typed, silently breaking a str-vs-id membership check.
    Each clause below stays an *exact* equality comparison (just OR'd
    together via Q objects instead of issued one query at a time), which
    doesn't hit that bug - confirmed live via Silk profiling: this used
    to run up to ~2 queries per item, measured at 263 queries on one real
    Discover page load (up to a page's worth of items, further widened by
    the "hide watched" display mode tripling the pool - see
    DISCOVER_HIDE_MODE_PAGE_SIZE), now 2 queries total regardless of page
    size.

    Matches on external_ids__tmdb_kind alongside external_ids__tmdb, not
    tmdb id alone - TMDB's movie and tv id numbering are separate
    namespaces, so an unrelated movie and tv show can share the same raw
    numeric id (confirmed live: a tv credit incorrectly matched, badged,
    and linked to an unrelated movie that happened to share its tmdb id
    before this check existed). tmdb_kind is set alongside tmdb on every
    Title that has one (trakt.py/simkl.py/nuvio.py/csv_import.py/
    _get_or_create_preview_title all pair them) - see media_type_for()'s
    own docstring for why tmdb_kind, not local media_type, is the
    authoritative "which TMDB catalog" signal (anime is tracked as
    media_type="anime" locally but matched via TMDB's tv catalog).

    Returns matched_title_by_key (Title or None - lets the template reuse
    poster_card_watched_button.html/poster_card_list_popover.html, the
    same partials a tracked title's own poster card uses, whenever a
    match exists) alongside the usual watched/list-membership dicts.

    Falls back to local media_type when tmdb_kind is missing entirely -
    titles matched/imported before tmdb_kind existed (or by any path that
    predates it) have a tmdb id but no tmdb_kind, and would otherwise
    never match here again, permanently showing as untracked on
    Trending/Popular/similar even though History shows them watched (a
    real reported case). Grouping TV and ANIME together for a "tv" item
    (not just an exact MediaType.TV match) keeps this safe against the
    exact bug tmdb_kind was added to prevent - a movie and a tv show
    sharing a raw numeric TMDB id - since both TV and ANIME only ever
    mean TMDB's tv catalog, never movie. Self-heals the match by writing
    the now-known tmdb_kind back, so this fallback is only ever needed
    once per title.
    """
    local_media_types_for_kind = {"movie": [MediaType.MOVIE], "tv": [MediaType.TV, MediaType.ANIME]}

    # Tier 1: titles that already carry the right tmdb_kind - one query
    # for every item at once, keyed on the exact (tmdb id, tmdb_kind) pair
    # each clause already checks, so multiple items never collide even
    # when a movie and a tv show share the same raw numeric tmdb id.
    tier1_by_key = {}
    # One "tmdb id IN (...)" on the indexed key (migration 0082) instead of
    # an OR of 100+ (id AND kind) pairs; the kind pairing is done in Python.
    wanted_pairs = {(str(item["tmdb_id"]), item["media_type"]) for item in items}
    if wanted_pairs:
        tmdb_ids = {tmdb_id for tmdb_id, _ in wanted_pairs}
        # The profile's own state rides along (0.213.0): watched at all, the
        # plain plays and completed, as subqueries of this one query instead
        # of three more round trips (the Discover hero asks this too now).
        plays = WatchEvent.objects.filter(profile=profile, title=OuterRef("pk"))
        for title in Title.objects.filter(external_ids__tmdb__in=tmdb_ids).annotate(
            seen_by_profile=Exists(plays),
            plain_plays=Coalesce(
                Subquery(plays.filter(episode__isnull=True).order_by().values("title").annotate(n=Count("id")).values("n")[:1]),
                0,
            ),
            completed_by_profile=Exists(
                WatchProgress.objects.filter(profile=profile, title=OuterRef("pk"), status=WatchProgress.Status.COMPLETED)
            ),
        ):
            pair = (title.external_ids.get("tmdb"), title.external_ids.get("tmdb_kind"))
            if pair in wanted_pairs:
                tier1_by_key[pair] = title

    matched_title_by_key = {}
    unmatched_items = []
    for item in items:
        key = f"{item['media_type']}:{item['tmdb_id']}"
        match = tier1_by_key.get((str(item["tmdb_id"]), item["media_type"]))
        matched_title_by_key[key] = match
        if match is None:
            unmatched_items.append((key, item))

    # Tier 2: the tmdb_kind-missing fallback (see the docstring above),
    # only for whatever tier 1 didn't find a match for - also one query
    # for every remaining item, keyed on tmdb id alone since tmdb_kind is
    # null on all of these candidates by definition; disambiguated by
    # media_type same as the original per-item filter did.
    if unmatched_items:
        tier2_candidates_by_tmdb_id = {}
        for title in Title.objects.filter(
            external_ids__tmdb__in={str(item["tmdb_id"]) for _, item in unmatched_items},
            external_ids__tmdb_kind__isnull=True,
        ):
            tier2_candidates_by_tmdb_id.setdefault(title.external_ids.get("tmdb"), []).append(title)

        for key, item in unmatched_items:
            allowed_media_types = local_media_types_for_kind.get(item["media_type"], [])
            candidates = tier2_candidates_by_tmdb_id.get(str(item["tmdb_id"]), [])
            match = next((t for t in candidates if t.media_type in allowed_media_types), None)
            if match is not None:
                match.external_ids = {**match.external_ids, "tmdb_kind": item["media_type"]}
                match.save(update_fields=["external_ids"])
                matched_title_by_key[key] = match

    matched_titles = [t for t in matched_title_by_key.values() if t is not None]
    title_ids = [t.pk for t in matched_titles]
    # Tier 1 titles carry their state already; the few tier 2 ones are asked.
    late_ids = [t.pk for t in matched_titles if not hasattr(t, "seen_by_profile")]
    watched_title_ids = {t.pk for t in matched_titles if getattr(t, "seen_by_profile", False)}
    plain_counts = {t.pk: t.plain_plays for t in matched_titles if getattr(t, "plain_plays", 0)}
    completed_title_ids = {t.pk for t in matched_titles if getattr(t, "completed_by_profile", False)}
    if late_ids:
        watched_title_ids |= set(
            WatchEvent.objects.filter(profile=profile, title_id__in=late_ids)
            .order_by()
            .values_list("title_id", flat=True)
            .distinct()
        )
        plain_counts.update(
            WatchEvent.objects.filter(profile=profile, title_id__in=late_ids, episode__isnull=True)
            .values("title_id")
            .annotate(n=Count("id"))
            .values_list("title_id", "n")
        )
    # The checkmark's ×N badge - same _badge_watch_counts poster_action_context
    # uses, see its own docstring for the movie/show distinction.
    badge_counts_by_title = _badge_watch_counts(profile, matched_titles, plain_counts=plain_counts)
    # Same "watched but not COMPLETED" distinction poster_action_context's
    # own in_progress_by_title makes (see its docstring) - kept here too
    # since discover_tile.html reuses that exact button/popover for any
    # matched title, same misleading "green check = done" issue applies
    # equally to a partway-through show surfacing again on Trending/
    # Popular or a "similar titles" row.
    if late_ids:
        completed_title_ids |= set(
            WatchProgress.objects.filter(
                profile=profile, title_id__in=late_ids, status=WatchProgress.Status.COMPLETED
            ).values_list("title_id", flat=True)
        )
    list_membership_by_title = {}
    for title_id, list_id in WatchListItem.objects.filter(
        watchlist__profile=profile, title_id__in=title_ids
    ).values_list("title_id", "watchlist_id"):
        list_membership_by_title.setdefault(title_id, set()).add(list_id)

    discover_watched = {}
    discover_watch_count = {}
    discover_in_progress = {}
    discover_list_membership = {}
    for key, title in matched_title_by_key.items():
        is_watched = bool(title and title.pk in watched_title_ids)
        discover_watched[key] = is_watched
        discover_watch_count[key] = badge_counts_by_title.get(title.pk, 0) if title else 0
        discover_in_progress[key] = bool(
            title and title.media_type != MediaType.MOVIE and is_watched and title.pk not in completed_title_ids
        )
        discover_list_membership[key] = list_membership_by_title.get(title.pk, set()) if title else set()

    # "15 of 20 episodes" under a show you're partway through (mockups 05
    # and 06): distinct episodes seen against TMDB's released total (cached
    # only, specials left out; 0.208.2 - the local Episode rows are not the
    # whole show). One grouped query, only for those shows.
    progress_ids = {matched_title_by_key[k].pk for k, v in discover_in_progress.items() if v}
    discover_progress = {}
    if progress_ids:
        from .show_progress import released_totals

        totals = released_totals(t for t in matched_title_by_key.values() if t is not None and t.pk in progress_ids)
        seen = dict(
            WatchEvent.objects.filter(profile=profile, title_id__in=progress_ids, episode__season__gt=0)
            .values("title_id").annotate(n=Count("episode_id", distinct=True)).values_list("title_id", "n")
        )
        for key, flag in discover_in_progress.items():
            pk = matched_title_by_key[key].pk if flag else None
            if pk and totals.get(pk):
                done = min(seen.get(pk, 0), totals[pk])
                discover_progress[key] = {"seen": done, "total": totals[pk], "pct": round(done * 100 / totals[pk])}

    return {
        "discover_title_by_key": matched_title_by_key,
        "discover_watched": discover_watched,
        "discover_watch_count": discover_watch_count,
        "discover_in_progress": discover_in_progress,
        "discover_list_membership": discover_list_membership,
        "discover_progress": discover_progress,
    }


def person_personal_stats(profile, items, action_context):
    """The person detail page's "N of M watched"/average rating/watch
    time/co-watcher stats - computed against this household's own watch
    history, not anything TMDB provides. items is a person's credits,
    already deduped by tmdb_id across their Acting/Directing/Writing
    sections by the caller (views.person_detail) - a title the person
    both acted in and directed must only be counted once here (unlike
    the filmography display itself, which deliberately shows it in both
    of that person's department sections), or its watch time/rating
    would double-count. action_context is discover_action_context(profile,
    items)'s own return value - computed once by the caller (which also
    needs it to render each filmography section) and reused here instead
    of a second per-item Title lookup pass."""
    matched_titles = [t for t in action_context["discover_title_by_key"].values() if t is not None]
    matched_title_ids = [t.pk for t in matched_titles]

    # One query for every watch of a matched title, newest first: gives the
    # watched set and each title's latest rating without a query per title.
    watched_title_ids = set()
    latest_rating_by_title = {}
    for title_id, rating in (
        WatchEvent.objects.filter(profile=profile, title_id__in=matched_title_ids)
        .order_by("-watched_at")
        .values_list("title_id", "user_rating")
    ):
        watched_title_ids.add(title_id)
        if rating is not None and title_id not in latest_rating_by_title:
            latest_rating_by_title[title_id] = rating
    latest_ratings = list(latest_rating_by_title.values())
    avg_rating = round(sum(latest_ratings) / len(latest_ratings), 1) if latest_ratings else None

    total_minutes = (
        WatchEvent.objects.filter(profile=profile, title_id__in=watched_title_ids)
        .aggregate(total=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))["total"]
        or 0
    )

    # share_activity-gated, same privacy convention social_activity() uses -
    # this stat exposes another profile's watch history, unlike
    # _recommend_context's unfiltered "other_profiles" (recommending
    # doesn't reveal what anyone's watched). One query for every housemate:
    # how many of this person's titles each has watched ("their_count") and
    # how many of those you have too ("count", the titles in common).
    co_watchers = []
    others = list(Profile.objects.exclude(pk=profile.pk).filter(share_activity=True).order_by("display_name"))
    if others and matched_title_ids:
        watched_by_profile = {}
        for profile_id, title_id in (
            WatchEvent.objects.filter(profile__in=others, title_id__in=matched_title_ids)
            .order_by()
            .values_list("profile_id", "title_id")
            .distinct()
        ):
            watched_by_profile.setdefault(profile_id, set()).add(title_id)
        for other in others:
            theirs = watched_by_profile.get(other.pk)
            if theirs:
                co_watchers.append(
                    {"profile": other, "count": len(watched_title_ids & theirs), "their_count": len(theirs)}
                )

    return {
        "watched_count": len(watched_title_ids),
        "total_count": len(items),
        "avg_rating": avg_rating,
        "total_watch_time": format_duration(total_minutes) if total_minutes else None,
        "co_watchers": co_watchers,
    }


def person_in_progress_details(profile, action_context):
    """{"tv:123": {"label": "S3 E4", "pct": 35}} for every credit on the
    person page that this profile is partway through: where they are (the
    current episode) and how much of the show is watched, from three
    queries in total however many credits there are."""
    title_by_key = {
        key: title
        for key, title in action_context["discover_title_by_key"].items()
        if title is not None and action_context["discover_in_progress"].get(key)
    }
    if not title_by_key:
        return {}
    title_ids = [t.pk for t in title_by_key.values()]
    current_by_title = {
        row.title_id: row.current_episode
        for row in WatchProgress.objects.filter(profile=profile, title_id__in=title_ids).select_related(
            "current_episode"
        )
    }
    # TMDB's released total (cached only), never the local Episode rows (0.208.2).
    from .show_progress import released_totals

    total_by_title = released_totals(title_by_key.values())
    seen_by_title = dict(
        WatchEvent.objects.filter(profile=profile, title_id__in=title_ids, episode__isnull=False)
        .values_list("title_id")
        .annotate(n=Count("episode", distinct=True))
    )
    details = {}
    for key, title in title_by_key.items():
        episode = current_by_title.get(title.pk)
        total = total_by_title.get(title.pk) or 0
        seen = seen_by_title.get(title.pk) or 0
        details[key] = {
            "label": f"S{episode.season} E{episode.episode}" if episode else "",
            "pct": min(100, round(100 * seen / total)) if total else 0,
        }
    return details


def compare_others(profile):
    """Every other profile on the server, alphabetically - the picker lists them
    all, greyed out when they do not share their activity."""
    return list(Profile.objects.exclude(pk=profile.pk).order_by("display_name"))


def compare_candidates(profile):
    """Profiles Stats can compare `profile` with: everyone else who shares
    their activity (Settings → Privacy), alphabetically."""
    return [p for p in compare_others(profile) if p.share_activity]


def _titles_by_type(profile):
    rows = (
        Title.objects.filter(watch_events__profile=profile)
        .values("media_type")
        .annotate(n=Count("id", distinct=True))
        .order_by()
    )
    counts = {row["media_type"]: row["n"] for row in rows}
    movie, tv, anime = (counts.get(t, 0) for t in (MediaType.MOVIE, MediaType.TV, MediaType.ANIME))
    return {"movie": movie, "tv": tv, "anime": anime, "total": movie + tv + anime}


def _compare_side(profile, genre_counts):
    overview = stats_overview(profile)
    titles = _titles_by_type(profile)
    genre_total = sum(genre_counts.values())
    years = release_year_breakdown(profile)
    decades = {d["label"]: d["count"] for d in years["decades"]} if years else {}
    return {
        "profile": profile,
        "watch_time": overview["total_watch_hours_display"],
        "watch_hours": overview["total_watch_hours"],
        "titles": titles,
        "titles_label": f"{titles['total']:,}",
        "has_history": titles["total"] > 0,
        "shows_finished": overview["shows_completed"],
        "streak": overview["current_streak"],
        "longest_streak": overview["longest_streak"],
        "top_genres": [g for g, _ in sorted(genre_counts.items(), key=lambda kv: -kv[1])[:3]],
        "genre_counts": genre_counts,
        "genre_total": genre_total,
        "decades": decades,
        "decade_total": sum(decades.values()),
    }


# A bar never gets thinner than this (percent of its track) unless the value is 0.
COMPARE_MIN_BAR = 3


def _two_sided(label, a, b, a_label, b_label, top=None):
    """One row of the head-to-head: both values, the bar widths (percent of the
    track, scaled to the higher of the two - or to `top` when a whole table
    shares one scale) and who leads."""
    top = top if top is not None else max(a, b)

    def width(value):
        if value <= 0 or top <= 0:
            return 0
        return max(COMPARE_MIN_BAR, round(value / top * 100, 1))

    return {
        "label": label,
        "a_label": a_label,
        "b_label": b_label,
        "a_w": width(a),
        "b_w": width(b),
        "leader": "a" if a > b else "b" if b > a else "tie",
    }


def _days(n):
    return f"{n} day{'' if n == 1 else 's'}"


def compare_rows(a, b):
    """The head-to-head rows for two compare sides."""
    return [
        _two_sided("Watch time", a["watch_hours"], b["watch_hours"], a["watch_time"], b["watch_time"]),
        _two_sided("Titles", a["titles"]["total"], b["titles"]["total"], a["titles_label"], b["titles_label"]),
        _two_sided("Shows finished", a["shows_finished"], b["shows_finished"], f"{a['shows_finished']:,}", f"{b['shows_finished']:,}"),
        _two_sided("Current streak", a["streak"], b["streak"], _days(a["streak"]), _days(b["streak"])),
        _two_sided("Longest streak", a["longest_streak"], b["longest_streak"], _days(a["longest_streak"]), _days(b["longest_streak"])),
    ]


def _decade_year(label):
    decade = int(label[:2])
    return 2000 + decade if decade < 30 else 1900 + decade


def _grouped_decades(decades):
    """{"Earlier": n, 1980: n, 1990: n, ...}: everything before the 80s is one group."""
    grouped = {}
    for label, n in decades.items():
        year = _decade_year(label)
        key = "Earlier" if year < 1980 else year
        grouped[key] = grouped.get(key, 0) + n
    return grouped


def _decade_columns(a, b):
    """Grouped columns for the release-decades chart: each profile's share of its
    own titles (one decimal), on one scale shared by every bar."""
    ga, gb = _grouped_decades(a["decades"]), _grouped_decades(b["decades"])
    years = sorted({k for k in (*ga, *gb) if k != "Earlier"})
    keys = (["Earlier"] if ga.get("Earlier") or gb.get("Earlier") else []) + (
        list(range(1980, years[-1] + 1, 10)) if years else []
    )
    a_total, b_total = a["decade_total"], b["decade_total"]

    def share(n, total):
        return round(n / total * 100, 1) if total else 0

    columns = [
        {
            "label": key if key == "Earlier" else f"{key % 100:02d}s",
            "a": ga.get(key, 0),
            "b": gb.get(key, 0),
            "a_share": share(ga.get(key, 0), a_total),
            "b_share": share(gb.get(key, 0), b_total),
        }
        for key in keys
    ]
    top = max([c["a_share"] for c in columns] + [c["b_share"] for c in columns] + [0])
    for c in columns:
        c["a_h"] = max(2, round(c["a_share"] / top * 100, 1)) if c["a_share"] and top else 0
        c["b_h"] = max(2, round(c["b_share"] / top * 100, 1)) if c["b_share"] and top else 0
    return columns


def compare_profiles(profile_a, profile_b, genre_limit=8):
    """Everything the Compare head-to-head draws for two profiles: both sides'
    figures, the genre rows (each profile's share of its own watching, one scale
    for the whole table), the release-decade columns and the genre match. Callers
    check `share_activity` first (compare_candidates)."""
    counts = _genre_counts_by_profile([profile_a, profile_b])
    a = _compare_side(profile_a, counts[profile_a.id])
    b = _compare_side(profile_b, counts[profile_b.id])
    combined = {}
    for side in (a, b):
        for genre, n in side["genre_counts"].items():
            combined[genre] = combined.get(genre, 0) + n

    def pct(side, genre):
        return round(side["genre_counts"].get(genre, 0) / side["genre_total"] * 100) if side["genre_total"] else 0

    names = sorted(combined, key=lambda g: -combined[g])[:genre_limit]
    top = max([pct(a, g) for g in names] + [pct(b, g) for g in names] + [0])
    genres = [
        _two_sided(g, pct(a, g), pct(b, g), f"{pct(a, g)}%", f"{pct(b, g)}%", top=top)
        for g in names
    ]
    return {
        "a": a,
        "b": b,
        "genres": genres,
        "decades": _decade_columns(a, b),
        "match": taste_compatibility(profile_a, profile_b),
    }


def month_grid(year, month, today, counts=None, picked=None):
    """The weeks of a month for ui/month_calendar.html, Monday first, with
    the neighbouring months' days filling the first and last week. counts
    maps a date to how many releases fall on it (up to three dots drawn)."""
    import calendar as _calendar
    from datetime import date as _date

    counts = counts or {}
    weeks = []
    for week in _calendar.Calendar(firstweekday=0).monthdatescalendar(year, month):
        weeks.append([
            {
                "day": d,
                "other": d.month != month,
                "today": d == today,
                "picked": picked is not None and d == picked and d != today,
                "count": counts.get(d, 0),
                "dots": range(min(3, counts.get(d, 0))),
            }
            for d in week
        ])
    return {
        "label": _date(year, month, 1).strftime("%B %Y"),
        "dows": ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"],
        "weeks": weeks,
    }



def names_phrase(names):
    """"Maja", "Maja and Nik", "Maja, Nik and Eva"."""
    names = [n for n in names if n]
    if len(names) <= 1:
        return names[0] if names else ""
    return f"{', '.join(names[:-1])} and {names[-1]}"


def household_popular(profile, limit=7):
    """Titles the rest of the household has watched, for a new profile's
    Dashboard (image 26): the titles most members watched first, then the
    most recent. Only profiles that share their activity count. Each item:
    {"title", "names": "Maja and Nik", "name_list": ["Maja", "Nik"]}. Local data only."""
    others = {p.pk: p.display_name for p in Profile.objects.filter(share_activity=True).exclude(pk=profile.pk)}
    if not others:
        return []
    rows = (
        WatchEvent.objects.filter(profile_id__in=list(others))
        .values("title_id", "profile_id")
        .annotate(last=Max("watched_at"))
        .order_by()
    )
    by_title = {}
    for r in rows:
        entry = by_title.setdefault(r["title_id"], {"profiles": set(), "last": r["last"]})
        entry["profiles"].add(r["profile_id"])
        entry["last"] = max(entry["last"], r["last"])
    ranked = sorted(by_title.items(), key=lambda kv: (-len(kv[1]["profiles"]), -kv[1]["last"].timestamp()))[: limit * 2]
    titles = {t.pk: t for t in Title.objects.filter(pk__in=[tid for tid, _ in ranked])}
    out = []
    for tid, entry in ranked:
        title = titles.get(tid)
        if title is None:
            continue
        names = sorted((others[pid] for pid in entry["profiles"]), key=str.lower)
        out.append({"title": title, "names": names_phrase(names), "name_list": names})
        if len(out) >= limit:
            break
    return out


def sync_failure_banners(profile):
    """The "sync stopped" banners across the top of every page (mockup 29).

    One per connected account whose latest finished runs in one direction
    are SYNC_FAILURES_BEFORE_ALERT failures in a row: the same rule as the
    sync-failed notification, so a one-off timeout stays in Logs only.
    Only runs since the account was (re)connected count. Each banner has a
    key made from the first failed run of the outage, so a dismissal (kept
    in the browser) lasts until the next outage. One query, plus one per
    connected account, and two more per banner shown."""
    from .models import ExternalAccount, SyncLog
    from .notifications import SYNC_FAILURES_BEFORE_ALERT

    if profile is None:
        return []
    accounts = list(ExternalAccount.objects.filter(profile=profile).only("provider", "connected_at", "token_expires_at"))
    names = dict(ExternalAccount.Provider.choices)
    finished = [SyncLog.Status.SUCCESS, SyncLog.Status.FAILED]
    from . import instance_config

    banners = []
    for account in accounts:
        provider, connected_at = account.provider, account.connected_at
        # A connection that can't sync without the server key skips quietly,
        # so old failures don't make a "sync stopped" banner.
        if not instance_config.account_can_sync(account):
            continue
        runs = list(
            SyncLog.objects.filter(profile=profile, provider=provider, status__in=finished, started_at__gte=connected_at)
            .order_by("-started_at", "-id")
            .values("direction", "status", "started_at")[:12]
        )
        for direction in sorted({run["direction"] for run in runs}):
            latest = [run for run in runs if run["direction"] == direction][:SYNC_FAILURES_BEFORE_ALERT]
            if len(latest) < SYNC_FAILURES_BEFORE_ALERT or any(run["status"] != SyncLog.Status.FAILED for run in latest):
                continue
            outage = SyncLog.objects.filter(profile=profile, provider=provider, direction=direction, started_at__gte=connected_at)
            last_ok = outage.filter(status=SyncLog.Status.SUCCESS).order_by("-started_at", "-id").values_list("started_at", flat=True).first()
            failed = outage.filter(status=SyncLog.Status.FAILED)
            if last_ok is not None:
                failed = failed.filter(started_at__gt=last_ok)
            first = failed.order_by("started_at", "id").values("id", "started_at").first()
            since = first["started_at"] if first else latest[-1]["started_at"]
            if timezone.now() - since < timedelta(minutes=1):
                since_text = "just now"
            else:
                from django.utils.timesince import timesince

                since_text = f"{timesince(since).split(',')[0]} ago"
            banners.append({
                "provider": provider,
                "name": names.get(provider, provider.title()),
                "failures": failed.count(),
                "since": since,
                "since_text": since_text,
                "key": f"sync-{provider}-{direction}-{first['id'] if first else 0}",
            })
            break  # one banner per account is enough
    return banners
