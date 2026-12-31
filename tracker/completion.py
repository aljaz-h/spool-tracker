"""Infers WatchProgress completion and backfills runtime_minutes using
TMDB show/movie details (tracker/integrations/tmdb.py). Best-effort: any
TMDB lookup failure just skips that title rather than raising, consistent
with the rest of the TMDB integration.

Nothing populated WatchProgress or runtime_minutes during Trakt/CSV import
before this existed, which is why "Shows completed" and total watch time
showed 0/nothing regardless of how much was actually watched - those
stats were never wrong, there was just never any data behind them.
"""

from collections import defaultdict
from contextvars import ContextVar

from django.db.models import Q
from django.utils import timezone

from .integrations import anifiller, tenrai, tmdb
from .models import Episode, MediaType, Profile, WatchEvent, WatchListItem, WatchlistClearing, WatchProgress


def _tmdb_id(title):
    return title.external_ids.get("tmdb")


def update_movie_runtime(title):
    tmdb_id = _tmdb_id(title)
    if not tmdb_id or title.runtime_minutes:
        return
    details = tmdb.get_movie_details(tmdb_id)
    if details and details.get("runtime"):
        title.runtime_minutes = details["runtime"]
        title.save(update_fields=["runtime_minutes"])


def _backfill_episode_runtimes(title, tmdb_id):
    """Fallback for episodes sync_show_completion's show-level pass didn't
    cover - TMDB's show-level episode_run_time is often empty (many shows,
    especially anime/foreign titles, never had it filled in) even when
    the season/episode endpoint has a real per-episode runtime, and this
    episode may also just be one of the show's own outliers the show-level
    "typical" figure doesn't represent. Only fetches seasons this profile
    actually has a still-missing episode in, not every season the show
    has ever aired, to keep this to a handful of calls per show."""
    # .order_by() clears Episode's own default Meta.ordering (by season,
    # then episode) before .distinct() - otherwise the episode column
    # rides along into the implicit ORDER BY/SELECT DISTINCT comparison,
    # and every episode number ends up its own "distinct" season.
    missing_seasons = sorted(
        Episode.objects.filter(title=title, runtime_minutes__isnull=True)
        .order_by()
        .values_list("season", flat=True)
        .distinct()
    )
    for season in missing_seasons:
        season_data = tmdb.get_season_details(tmdb_id, season)
        if not season_data:
            continue
        for ep in season_data["episodes"]:
            if ep.get("runtime"):
                Episode.objects.filter(
                    title=title, season=season, episode=ep["episode_number"], runtime_minutes__isnull=True
                ).update(runtime_minutes=ep["runtime"])


# --- the next episode to watch -------------------------------------------
#
# One answer for every page (show page, Dashboard, search, schedule, Up next):
# the first aired, unwatched episode after the most recently watched one,
# walked over TMDB's full season lists. The local Episode table is sparse (a
# row exists only for what was watched, synced or scheduled), so walking it
# jumps over every episode that has no row yet: watched up to S4E15 with only
# an S7E1 row stored, it answered S7E1. Local rows are used only for a show
# TMDB has no data for. Nothing here creates or changes a play.

UNKNOWN = object()  # cache-only mode and TMDB's data isn't cached yet


def episode_plays(profile, title):
    """[(season, episode, watched_at), ...] of a profile's episode plays."""
    return list(
        WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=False).values_list(
            "episode__season", "episode__episode", "watched_at"
        )
    )


def _parse_date(raw):
    import datetime

    try:
        return datetime.date.fromisoformat(raw[:10]) if raw else None
    except (TypeError, ValueError):
        return None


def watch_anchor(plays):
    """(anchor, done) from a profile's plays of one show.

    anchor is the (season, episode) watched most recently, specials
    (season 0) left out; plays logged at the same moment (a season marked
    at once) count their last episode. done is what counts as watched when
    looking past it: every episode ever played, so one old episode seen
    again leads back to where the first run stopped. On a real rewatch
    (the two episodes played last were both seen before) only this run's
    plays count, so the rewatch goes on with the episode after it."""
    regular = [p for p in plays if p[0]]
    if not regular:
        return None, set()
    latest = max(p[2] for p in regular)
    anchor = max((p[0], p[1]) for p in regular if p[2] == latest)
    times = defaultdict(list)
    for s, e, at in regular:
        times[(s, e)].append(at)
    # The two episodes played last, newest first, and when each was.
    recent = sorted(((max(t), key) for key, t in times.items()), reverse=True)[:2]
    rewatch = len(recent) == 2 and all(len(times[key]) > 1 for _, key in recent)
    if rewatch:
        since = recent[1][0]
        done = {(p[0], p[1]) for p in regular if p[2] >= since}
    else:
        done = {(p[0], p[1]) for p in regular}
    return anchor, done


def next_episode_key(title, plays, details=None, filler_keys=None, today=None):
    """The next episode to watch: {"season", "episode", "name", "runtime"},
    None when nothing aired is left (or nothing was watched yet), or UNKNOWN
    inside tmdb.cache_only() when TMDB's lists aren't cached (the caller then
    keeps what it had; the full request answers it).

    An aired episode that was never watched always comes first: the first one
    after the episode watched last. On a rewatch the next episode of the
    rewatch is offered only when every aired episode after it was already
    watched (Ted Lasso watched to S4E3, rewatching S2E2: S4E4, not S2E3)."""
    anchor, done = watch_anchor(plays)
    if anchor is None:
        return None
    today = today or timezone.localdate()
    fillers = set(filler_keys or ())
    ever = {(p[0], p[1]) for p in plays if p[0]}
    key = _walk_after(title, anchor, ever | fillers, details, today)
    if key is None and done != ever:
        # A rewatch, and nothing aired is left unwatched after it.
        key = _walk_after(title, anchor, done | fillers, details, today)
    return key


def _walk_after(title, anchor, skip, details, today):
    """The first aired episode after anchor that isn't in skip (TMDB's season
    lists; the local rows only for a show TMDB has nothing for), None, or
    UNKNOWN."""
    tmdb_id = _tmdb_id(title) if title.external_ids else None
    if tmdb_id:
        misses = tmdb._CACHE_ONLY.get()
        before = len(misses) if misses is not None else 0
        details = details or tmdb.get_tv_details(tmdb_id)
        seasons = sorted({s["season_number"] for s in (details or {}).get("seasons") or [] if s.get("season_number")})
        found_any = False
        for number in seasons:
            if number < anchor[0]:
                continue
            data = tmdb.get_season_outline(tmdb_id, number)
            if not data or not data.get("episodes"):
                if misses is not None and len(misses) > before:
                    return UNKNOWN
                continue
            found_any = True
            # An episode with no date is still to be announced, unless its
            # whole season has no dates (an obscure show) and something shows
            # it did air (see _aired_without_dates).
            dated = any(ep.get("air_date") for ep in data["episodes"])
            for ep in sorted(data["episodes"], key=lambda e: e.get("episode_number") or 0):
                key = (number, ep.get("episode_number"))
                if key[1] is None or key <= anchor or key in skip:
                    continue
                aired = _parse_date(ep.get("air_date"))
                if aired is None and (dated or not _aired_without_dates(details, key, today)):
                    return None
                if aired is not None and aired > today:
                    return None
                return {"season": key[0], "episode": key[1], "name": ep.get("name") or "", "runtime": ep.get("runtime")}
        if found_any:
            return None
        if misses is not None and len(misses) > before:
            return UNKNOWN
    # No TMDB data for this show: the local rows are all there is.
    for ep in Episode.objects.filter(title=title, season__gt=0).order_by("season", "episode"):
        key = (ep.season, ep.episode)
        if key <= anchor or key in skip:
            continue
        return {"season": ep.season, "episode": ep.episode, "name": ep.name, "runtime": ep.runtime_minutes}
    return None


ENDED_STATUSES = {"Ended", "Canceled", "Cancelled"}


def _aired_without_dates(details, key, today):
    """True when an episode in a season TMDB lists with no dates at all has
    still surely aired: the show has ended, a later season has aired, or
    TMDB's last episode to air is at or past it. Otherwise it is taken as
    not aired yet (IT: Welcome to Derry's season 2 is listed, undated,
    before it is released)."""
    details = details or {}
    if details.get("status") in ENDED_STATUSES:
        return True
    last = details.get("last_episode_to_air")
    if last and (last.get("season"), last.get("episode")) >= key:
        return True
    for season in details.get("seasons") or []:
        number, aired = season.get("season_number"), _parse_date(season.get("air_date"))
        if number and number > key[0] and aired is not None and aired <= today:
            return True
    return False


def episode_row(title, key):
    """The local Episode row for a next_episode_key() answer (made when it
    has none yet: an Episode row, never a play)."""
    episode, _ = Episode.objects.get_or_create(
        title=title, season=key["season"], episode=key["episode"],
        defaults={"name": key.get("name") or "", "runtime_minutes": key.get("runtime")},
    )
    return episode


def player_episode(progress, anchor, done):
    """The stored episode when a player really is partway through it (a
    position was reported, it isn't watched in this run and it comes after
    the last one watched), else None: that one is kept over the computed
    answer. A stored episode with no position is only Spool's own earlier
    guess and never wins."""
    ep = progress.current_episode if progress is not None and progress.current_episode_id else None
    if ep is None or not progress.position_seconds:
        return None
    key = (ep.season, ep.episode)
    if key in done or (anchor is not None and key <= anchor):
        return None
    return ep


def resolve_current_episode(profile, title, progress=None, plays=None, details=None, filler_keys=None):
    """(episode, changed) for a show's Watching row: the episode it should
    point at, and whether that differs from the stored one. The stored one
    stays when a player is partway through it, or when the answer is
    UNKNOWN (cache-only, not cached yet). None when nothing aired is left
    after the last episode watched; changed is then True when the stored
    episode isn't the last one watched (a stored episode that hasn't aired,
    like an undated S2E1, is cleared: the row goes back to the last one
    watched)."""
    plays = episode_plays(profile, title) if plays is None else plays
    anchor, done = watch_anchor(plays)
    stored = progress.current_episode if progress is not None and progress.current_episode_id else None
    if anchor is None:
        # No episode watched yet (a player's progress alone): nothing to
        # work out from, the stored one stands.
        return stored, False
    kept = player_episode(progress, anchor, done)
    if kept is not None:
        return kept, False
    if filler_keys is None and title.media_type == MediaType.ANIME and details:
        filler_keys = filler_episode_keys(title, details)
    key = next_episode_key(title, plays, details, filler_keys)
    if key is UNKNOWN:
        return stored, False
    if key is None:
        return None, stored is not None and (stored.season, stored.episode) != anchor
    if stored is not None and (stored.season, stored.episode) == (key["season"], key["episode"]):
        return stored, False
    return episode_row(title, key), True


def _ensure_watching(profile, title, details=None):
    """Puts a partially-watched show on the Dashboard's Watching row (a
    WATCHING WatchProgress row pointing at the next episode to watch,
    resolve_current_episode), so an episode marked in Spool alone shows up
    there without needing a player like Nuvio to have reported progress
    first. A player's real in-progress episode is kept; a stored guess
    that is wrong (ahead or behind) is corrected; a DROPPED row stays
    dropped. An ON_HOLD one (SPL-60) is picked up again: watching an
    episode of a paused show makes it Watching."""
    plays = episode_plays(profile, title)
    if not any(p[0] for p in plays):
        return
    progress = WatchProgress.objects.filter(profile=profile, title=title).select_related("current_episode").first()
    if progress is not None and progress.status == WatchProgress.Status.ON_HOLD:
        progress.status = WatchProgress.Status.WATCHING
        progress.last_activity_at = timezone.now()
        progress.save(update_fields=["status", "last_activity_at", "updated_at"])
    if progress is not None and progress.status != WatchProgress.Status.WATCHING:
        return
    episode, _changed = resolve_current_episode(profile, title, progress, plays, details)
    if episode is None:
        # Nothing aired left: point at the last episode watched, as before.
        anchor, _done = watch_anchor(plays)
        episode = Episode.objects.filter(title=title, season=anchor[0], episode=anchor[1]).first()
    if progress is None:
        WatchProgress.objects.create(
            profile=profile,
            title=title,
            status=WatchProgress.Status.WATCHING,
            current_episode=episode,
        )
        return
    if episode is not None and progress.current_episode_id != episode.id:
        progress.current_episode = episode
        progress.last_activity_at = timezone.now()
        # A player's position belonged to the episode the row pointed at.
        progress.position_seconds, progress.duration_seconds = 0, None
        progress.save(update_fields=["current_episode", "position_seconds", "duration_seconds", "updated_at", "last_activity_at"])


def _next_episode_after(title, episode, details=None):
    """The next episode in TMDB's list after ``episode`` regardless of what
    was watched (the local rows only when TMDB has nothing). Kept for the
    callers that step one episode on; the Watching row uses
    resolve_current_episode."""
    plays = [(episode.season, episode.episode, timezone.now())]
    key = next_episode_key(title, plays, details)
    if not key or key is UNKNOWN:
        return None
    return episode_row(title, key)


def _filler_numbers(title):
    """Absolute episode numbers of an anime's filler and recap episodes
    (Tenrai's flags, AniFiller's as a fallback), or an empty set when there is
    no MAL match or no filler data."""
    mal_id = tenrai.resolve_mal_id(title)
    if mal_id is None:
        return set()
    filler = {n for n, flags in tenrai.get_episode_filler_map(mal_id).items() if flags.get("filler") or flags.get("recap")}
    filler |= {n for n, kind in anifiller.get_episode_types(mal_id).items() if kind == "filler"}
    return filler


def _season_offsets(details):
    """({season_number: episodes in the seasons before it}, total across seasons).
    Filler data numbers episodes across the whole show, so a (season, episode)
    is turned into its absolute number by adding its offset."""
    offsets, running = {}, 0
    for season in sorted((s for s in (details or {}).get("seasons") or [] if s.get("season_number")), key=lambda s: s["season_number"]):
        offsets[season["season_number"]] = running
        running += season.get("episode_count") or 0
    return offsets, running


def season_first_episode(season_episodes):
    """The number TMDB gives a season's first episode: 1 for a show that
    starts every season again at 1, the running count for one that numbers
    on across seasons (Naruto's season 2 starts at 53, One Piece's at 62).
    1 when the list is missing or empty."""
    numbers = [e.get("episode_number") for e in season_episodes or [] if e.get("episode_number")]
    return min(numbers) if numbers else 1


def absolute_episode_number(offset, first, episode_number):
    """The show-wide number filler data uses for TMDB's (season, episode):
    the episodes in the seasons before it (offset) plus its place in its own
    season, whichever way TMDB numbers the season (first: see
    season_first_episode)."""
    return offset + episode_number - first + 1


def _absolute_numbers(title, details):
    """{(season, episode): absolute number} for every regular episode, with
    the keys TMDB really uses. A season whose list TMDB doesn't return is
    taken to start at 1. Season 1 always does, so it isn't fetched."""
    offsets, _ = _season_offsets(details)
    counts = {s["season_number"]: s.get("episode_count") or 0 for s in details["seasons"] if s.get("season_number")}
    tmdb_id = _tmdb_id(title)
    numbers = {}
    for season, offset in offsets.items():
        first = 1
        if season > 1 and tmdb_id:
            first = season_first_episode((tmdb.get_season_outline(tmdb_id, season) or {}).get("episodes"))
        for place in range(1, counts[season] + 1):
            numbers[(season, first + place - 1)] = offset + place
    return numbers


def _filler_and_numbers(title, details):
    """(filler keys, {(season, episode): absolute number}); both empty when
    there is nothing to go on (see filler_episode_keys)."""
    if title.media_type != MediaType.ANIME or not details:
        return set(), {}
    _offsets, running = _season_offsets(details)
    if not running or running != details.get("number_of_episodes"):
        return set(), {}
    filler = _filler_numbers(title)
    if not filler:
        return set(), {}
    numbers = _absolute_numbers(title, details)
    return {key for key, absolute in numbers.items() if absolute in filler}, numbers


def filler_episode_keys(title, details):
    """{(season, episode), ...} of an anime's filler and recap episodes, or an
    empty set for anything else, for an anime with no filler data, or when the
    seasons don't add up to TMDB's episode total (no guessing). The keys are
    TMDB's own, for both ways TMDB numbers seasons (see
    season_first_episode)."""
    return _filler_and_numbers(title, details)[0]


def canon_complete(profile, title, details, watched_keys=None):
    """True when an anime's every canon episode has been watched - the
    filler and recap episodes aren't needed to count the show as finished.
    Only ever True for an anime that has filler data (see filler_episode_keys).
    watched_keys, when given, is the already-loaded set of watched
    (season, episode) pairs, so no query is needed."""
    filler_keys, numbers = _filler_and_numbers(title, details)
    if not filler_keys:
        return False
    total = details["number_of_episodes"]
    filler = {numbers[key] for key in filler_keys}
    canon = set(range(1, total + 1)) - filler
    if not canon:
        return False
    if watched_keys is None:
        watched_keys = (
            WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=False)
            .values_list("episode__season", "episode__episode")
            .distinct()
        )
    watched = {numbers[key] for key in watched_keys if key in numbers}
    return canon <= watched


def mark_canon_complete(profile, title, details, watched_keys=None, known_watching=False):
    """Marks an anime COMPLETED once all its canon episodes are watched.
    Leaves a show that is already completed or that was dropped alone, and
    never un-completes anything. Returns True when it marked it completed.
    known_watching: the caller already knows the progress is WATCHING (the
    Continue watching row), so the completed-or-dropped check is skipped;
    watched_keys is passed on to canon_complete."""
    already = (
        not known_watching
        and WatchProgress.objects.filter(
            profile=profile, title=title, status__in=[WatchProgress.Status.COMPLETED, WatchProgress.Status.DROPPED]
        ).exists()
    )
    if not already and canon_complete(profile, title, details, watched_keys=watched_keys):
        WatchProgress.objects.update_or_create(
            profile=profile, title=title, defaults={"status": WatchProgress.Status.COMPLETED}
        )
        return True
    return False


def resume_if_played_since_hold(profile, title):
    """SPL-60: a show put On hold is Watching again once an episode of it is
    played after the hold - however the play arrives (in Spool, or from
    Nuvio, Trakt, Simkl and the other imports, which all come through
    sync_show_completion). A play from before the hold, read late, doesn't
    count."""
    row = WatchProgress.objects.filter(profile=profile, title=title, status=WatchProgress.Status.ON_HOLD).first()
    if row is None:
        return False
    if not WatchEvent.objects.filter(
        profile=profile, title=title, episode__isnull=False, watched_at__gt=row.updated_at
    ).exists():
        return False
    row.status = WatchProgress.Status.WATCHING
    row.last_activity_at = timezone.now()
    row.save(update_fields=["status", "last_activity_at", "updated_at"])
    return True


def sync_show_completion(profile, title, ensure_watching=False):
    """Marks WatchProgress COMPLETED once a profile has logged at least as
    many distinct episodes of a show as TMDB reports it has in total - or,
    for an anime, every one of its canon episodes (see canon_complete).
    Also backfills Episode.runtime_minutes from TMDB's show-level typical
    duration for any episode that doesn't have one yet, then falls back
    to each episode's own runtime from the season endpoint for whatever
    that coarse pass didn't cover (see _backfill_episode_runtimes).

    ensure_watching is only passed by the in-app "mark episode watched"
    actions - a partially-watched show then also lands on the Watching
    row (see _ensure_watching). Imports/syncs leave it off so a
    mid-series title pulled in from Trakt/Simkl/CSV doesn't suddenly
    flood the row, or resurrect one that was dismissed from it."""
    watched_episode_count = (
        WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=False)
        .values("episode_id")
        .distinct()
        .count()
    )
    resume_if_played_since_hold(profile, title)
    if watched_episode_count == 0:
        # Nothing left watched (every episode was unmarked/deleted): drop
        # the COMPLETED row that no longer qualifies, and any WATCHING row
        # with no playback position - that's the shape _ensure_watching
        # creates for an episode marked in-app, whereas a player like
        # Nuvio always reports a real position. Without this, the leftover
        # row keeps the show in Up Next/Calendar (scoped to "any
        # WatchProgress row") so its upcoming episodes appear for a show
        # with no watch history at all. DROPPED rows are left alone.
        # Runs before the TMDB lookups so it also works with no tmdb_id or
        # no TMDB response.
        WatchProgress.objects.filter(
            profile=profile,
            title=title,
            status__in=[WatchProgress.Status.COMPLETED, WatchProgress.Status.WATCHING],
            position_seconds=0,
        ).delete()
    tmdb_id = _tmdb_id(title)
    if not tmdb_id:
        if ensure_watching:
            _ensure_watching(profile, title)
        return
    details = tmdb.get_tv_details(tmdb_id)
    if not details:
        if ensure_watching:
            _ensure_watching(profile, title)
        return

    episode_run_time = details.get("episode_run_time")
    if episode_run_time:
        Episode.objects.filter(title=title, runtime_minutes__isnull=True).update(runtime_minutes=episode_run_time)
    _backfill_episode_runtimes(title, tmdb_id)

    total_episodes = details.get("number_of_episodes")
    if not total_episodes:
        if ensure_watching:
            _ensure_watching(profile, title, details)
        return
    if watched_episode_count >= total_episodes or canon_complete(profile, title, details):
        WatchProgress.objects.update_or_create(
            profile=profile, title=title, defaults={"status": WatchProgress.Status.COMPLETED}
        )
    elif watched_episode_count:
        WatchProgress.objects.filter(profile=profile, title=title, status=WatchProgress.Status.COMPLETED).update(
            status=WatchProgress.Status.WATCHING, status_changed_at=timezone.now()
        )
        if ensure_watching:
            _ensure_watching(profile, title, details)


def resync_completed_profiles(title):
    """Re-validates every profile's WatchProgress.COMPLETED for title
    against TMDB's *current* episode count - sync_show_completion above
    only ever runs when a profile takes a fresh watch action (marks/
    unmarks an episode), so a show correctly marked COMPLETED at the
    time stays marked that way even once TMDB reports more episodes
    later (a currently-airing show renewed, or simply continuing to air
    past where a profile had caught up) - nothing re-checks it until
    that profile happens to watch something new for this exact title.
    Confirmed as a real, reported case, not hypothetical: a show marked
    complete when it only had N aired episodes kept showing the same
    "fully watched" treatment after being picked up for N+more, despite
    the profile demonstrably not being caught up anymore.

    Hooked into tasks.sync_title_release (the nightly per-title release
    sync, which already re-fetches this exact title's fresh TMDB details
    for every title with any WatchProgress row at all - see
    selectors.titles_needing_release_sync) rather than run on its own
    schedule - piggybacking on a sync that already has to happen anyway
    for the same titles, instead of a second nightly TMDB pass over the
    same set. The per-profile sync_show_completion call below still
    makes its own get_tv_details call - a second one for the same title
    on the same run - but that hits get_tv_details' own 6h cache instead
    of a second live request, not worth threading the already-fetched
    details dict through just to skip a cache hit."""
    completed_profile_ids = WatchProgress.objects.filter(
        title=title, status=WatchProgress.Status.COMPLETED
    ).values_list("profile_id", flat=True)
    for profile in Profile.objects.filter(id__in=completed_profile_ids):
        sync_show_completion(profile, title)


def finish_movie_progress(profile, title):
    """A movie marked watched in the app is no longer in progress: its
    Continue watching row (and the Home hero, "161 min left") go away, the
    same way a scrobble that reaches the end clears it. Shows settle through
    sync_show_completion instead; a movie that was dropped or only planned is
    left alone."""
    if title.media_type == MediaType.MOVIE:
        WatchProgress.objects.filter(profile=profile, title=title, status=WatchProgress.Status.WATCHING).delete()


# The Watchlist rows sync_watchlist_removal took away during this request, as (title pk, list pk):
# middleware.WatchlistRemovalMiddleware tells an htmx page about them (HX-Trigger), so the
# posters' list buttons follow without a reload (0.213.0). None outside such a request.
watchlist_removals = ContextVar("watchlist_removals", default=None)


def sync_watchlist_removal(profile, title):
    """Trakt/Simkl-style behavior: once a title is finished - a movie
    watched at least once, or a show/anime fully watched per
    sync_show_completion's WatchProgress.COMPLETED - it comes off the
    profile's auto-managed Watchlist automatically. Only ever touches the
    WatchList flagged is_watchlist=True; custom lists (whatever they're
    named) are untouched, since this filters on the flag, not on name."""
    if title.media_type == MediaType.MOVIE:
        finished = WatchEvent.objects.filter(profile=profile, title=title).exists()
    else:
        finished = WatchProgress.objects.filter(
            profile=profile, title=title, status=WatchProgress.Status.COMPLETED
        ).exists()
    if finished:
        rows = WatchListItem.objects.filter(watchlist__profile=profile, watchlist__is_watchlist=True, title=title)
        noted = watchlist_removals.get()
        if noted is not None:
            noted.extend((title.pk, list_id) for list_id in rows.values_list("watchlist_id", flat=True))
        removed, _ = rows.delete()
        if removed:
            # The row is gone, so keep a note of it for Wrapped's "Watchlist progress".
            WatchlistClearing.objects.create(profile=profile, title=title)
