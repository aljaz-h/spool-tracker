"""Fills in the title details the badges count (0.214.0).

Most titles never had their country, studios, directors, writers or cast:
an import path saved them only when it created the title, and the
enrich_titles_reports_metadata command that fills in the rest only ran when
someone ran it by hand. tasks.fill_title_details now does it by itself, in
small batches, after an update (bootstrap_periodic_tasks), after an import
and every night, until nothing is left:

- one TMDB request per title (details with the credits appended), well
  below TMDB's limit (REQUEST_GAP between requests);
- what it saves: every country and studio, the original language, the
  collection, the release date, a show's status and its seasons
  (TitleSeason), plus the old single country / studio / network / cast /
  directors / writers where those are still empty (Wrapped and the API use
  them, so a value already there is kept);
- a title TMDB has nothing for is tried again after RETRY_MISSING;
- each collection's released movies once, refreshed after
  COLLECTION_REFRESH (TmdbCollection), for "Full set";
- after each batch, the profiles that watched those titles are recounted
  quietly (no pop-ups, notifications, level-ups or feed posts).

Where it stands is in the titles themselves (details_checked_at /
details_found), so a restart just carries on with the next batch.
"""

import datetime
import logging
import time

from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from . import tmdb_copies
from .integrations import tmdb
from .models import MediaType, Title, TitleSeason, TmdbCollection, WatchEvent

logger = logging.getLogger(__name__)

BATCH_SIZE = 40
REQUEST_GAP = 0.25  # seconds between TMDB requests: 4 a second, TMDB allows about 40
RETRY_MISSING = datetime.timedelta(days=30)
# A show still on the air is looked up again this often, so its seasons'
# aired episodes (Clean season, Up to date) keep up.
REFRESH_AIRING = datetime.timedelta(days=7)
ENDED_STATUSES = ("Ended", "Canceled")
COLLECTION_REFRESH = datetime.timedelta(days=30)
LOCK_KEY = "title-details-fill"
LOCK_SECONDS = 15 * 60


def _has_tmdb_id():
    return Q(external_ids__has_key="tmdb")


def first_pass(now=None):
    """Titles whose details are still missing: never looked up, or TMDB had
    nothing last time and that was RETRY_MISSING ago. (What Settings >
    Maintenance counts as left.)"""
    now = now or timezone.now()
    return (
        Title.objects.filter(_has_tmdb_id())
        .filter(Q(details_checked_at__isnull=True) | Q(details_found=False, details_checked_at__lt=now - RETRY_MISSING))
        .exclude(external_ids__tmdb="")
    )


def pending(now=None):
    """first_pass, plus shows still on the air last looked up REFRESH_AIRING ago.
    Not the shows another episode list answers for (0.215.2,
    other_sources.py): their seasons are saved when the list is."""
    from . import other_sources

    now = now or timezone.now()
    airing = (
        Title.objects.filter(_has_tmdb_id(), details_found=True, details_checked_at__lt=now - REFRESH_AIRING)
        .exclude(media_type=MediaType.MOVIE)
        .exclude(show_status__in=ENDED_STATUSES)
        .exclude(external_ids__tmdb="")
    )
    return (first_pass(now) | airing).exclude(id__in=other_sources.title_ids())


def progress(now=None):
    """Settings > Maintenance: {"total", "done", "missing", "left", "no_id", "running"}."""
    with_id = Title.objects.filter(_has_tmdb_id()).exclude(external_ids__tmdb="")
    total = with_id.count()
    done = with_id.filter(details_found=True).count()
    missing = with_id.filter(details_found=False).count()
    try:
        running = bool(cache.get(LOCK_KEY))
    except Exception:
        running = False
    return {
        "total": total,
        "done": done,
        "missing": missing,
        "left": first_pass(now).count(),
        "no_id": Title.objects.count() - total,
        "running": running,
    }


def _date(value):
    try:
        return datetime.date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def _seasons(details):
    """[(season, episode_count, aired_count, air_date)] for a show: every
    season before the one TMDB's last aired episode is in is fully out, that
    one up to that episode, later ones not yet (a show with nothing aired
    yet has nothing out). Specials (season 0) are left out."""
    last = details.get("last_episode_to_air") or {}
    last_season, last_number = last.get("season_number"), last.get("episode_number") or 0
    air_dates = details.get("season_air_dates") or {}
    rows = []
    for season, count in details.get("seasons") or []:
        if not season:
            continue
        if last_season is None:
            aired = 0
        elif season < last_season:
            aired = count
        elif season == last_season:
            aired = min(count, last_number) if count else last_number
        else:
            aired = 0
        rows.append((season, count, aired, _date(air_dates.get(season))))
    return rows


def apply_details(title, details):
    """Saves what get_full_details(..., with_credits=True) returned."""
    is_movie = details.get("media_type") == "movie"
    countries = [c for c in details.get("countries") or [] if c]
    studios = [c for c in details.get("production_companies") or [] if c]
    networks = [n for n in details.get("networks") or [] if n]
    credits = details.get("reports_credits") or {}
    title.countries = countries
    title.studios = studios
    title.original_language = (details.get("original_language") or "")[:16]
    title.collection_tmdb_id = details.get("collection_id") or None
    title.collection_name = (details.get("collection_name") or "")[:255]
    title.release_date = _date(details.get("release_date") if is_movie else details.get("first_air_date"))
    title.show_status = "" if is_movie else (details.get("status") or "")[:40]
    # The old single fields: only where still empty.
    if not title.country and countries:
        title.country = countries[0][:100]
    if is_movie and not title.studio and studios:
        title.studio = studios[0][:150]
    if not is_movie and not title.network and networks:
        title.network = networks[0][:150]
    if not title.cast and credits.get("cast"):
        title.cast = credits["cast"]
        title.cast_genders = credits.get("cast_genders") or {}
    # Directors: every one of them (0.214.0). A list saved before then
    # holds only the first; it is completed when it is part of TMDB's list.
    new_directors = credits.get("directors") or []
    old_directors = title.directors or []
    if new_directors and (
        not old_directors or (len(new_directors) > len(old_directors) and set(old_directors) <= set(new_directors))
    ):
        title.directors = new_directors
    if not title.writers and credits.get("writers"):
        title.writers = credits["writers"]
    title.details_found = True
    title.details_checked_at = timezone.now()
    with transaction.atomic():
        title.save(update_fields=[
            "countries", "studios", "original_language", "collection_tmdb_id", "collection_name", "release_date",
            "show_status", "country", "studio", "network", "cast", "cast_genders", "directors", "writers",
            "details_found", "details_checked_at",
        ])
        if not is_movie:
            rows = _seasons(details)
            keep = [r[0] for r in rows]
            TitleSeason.objects.filter(title=title).exclude(season__in=keep).delete()
            for season, count, aired, air_date in rows:
                TitleSeason.objects.update_or_create(
                    title=title, season=season,
                    defaults={"episode_count": count, "aired_count": aired, "air_date": air_date},
                )


def refresh_collection(collection_id, now=None):
    """Saves (or refreshes) one collection's released movies. Returns True
    when TMDB answered."""
    now = now or timezone.now()
    with tmdb.real_answers():
        data = tmdb._list_request(f"collection/{collection_id}")
    if not data or data.get("id") is None:
        return False
    today = timezone.localdate()
    released = sorted(
        part["id"] for part in data.get("parts") or []
        if part.get("id") and _date(part.get("release_date")) and _date(part.get("release_date")) <= today
    )
    TmdbCollection.objects.update_or_create(
        tmdb_id=collection_id,
        defaults={"name": (data.get("name") or "")[:255], "released_movie_ids": released, "refreshed_at": now},
    )
    return True


def _collections_due(now):
    """Collection ids the titles point at that are missing or due a refresh."""
    wanted = set(Title.objects.filter(collection_tmdb_id__isnull=False).values_list("collection_tmdb_id", flat=True))
    fresh = set(
        TmdbCollection.objects.filter(refreshed_at__gte=now - COLLECTION_REFRESH).values_list("tmdb_id", flat=True)
    )
    return sorted(wanted - fresh)


def flag_time_unknown(profile_id=None):
    """Plays a date-only import saved (no source, or MyAnimeList, at exactly
    midnight in the server's time zone - what those imports store when there
    is no time) are marked time_unknown, so the time-of-day badges skip them.
    The `__time` lookup is in the server's time zone (TIME_ZONE), the one the
    imports used. Returns how many were marked."""
    # Pinned to the server's zone: a request may have activated the
    # profile's own zone, which is not the one the imports used.
    with timezone.override(timezone.get_default_timezone()):
        events = WatchEvent.objects.filter(
            time_unknown=False, source__in=["", WatchEvent.Source.MAL], watched_at__time=datetime.time(0, 0)
        )
        if profile_id is not None:
            events = events.filter(profile_id=profile_id)
        return events.update(time_unknown=True)


class TmdbUnavailable(Exception):
    pass


def run_batch(size=BATCH_SIZE, gap=REQUEST_GAP, now=None):
    """Looks up one batch, then the collections that need it. Returns
    (checked, found, title_ids)."""
    now = now or timezone.now()
    if not tmdb._api_key():
        return 0, 0, []
    # Missing details first, then the airing shows' refresh.
    titles = list(pending(now).order_by(F("details_checked_at").asc(nulls_first=True), "id")[:size])
    found = 0
    misses = []  # nothing came back, reason unknown
    gone = []  # TMDB answered 404: it no longer has the title
    for i, title in enumerate(titles):
        if i and gap:
            time.sleep(gap)
        tmdb_id = str((title.external_ids or {}).get("tmdb") or "")
        # real_answers: what is saved here is TMDB's own answer, never a
        # copy Spool kept of a title TMDB removed (0.215.0, tmdb_copies.py).
        with tmdb.real_answers(), tmdb.track_not_found() as not_found:
            try:
                details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id, with_credits=True)
            except Exception:
                logger.exception("Title details for title %s failed", title.pk)
                details = None
        if details:
            apply_details(title, details)
            tmdb_copies.note_found(title)
            found += 1
        elif not_found:
            gone.append(title.pk)
            tmdb_copies.note_404(title)
        else:
            misses.append(title.pk)
    # A 404 is always an answer: marked, and tried again only after RETRY_MISSING.
    if gone:
        Title.objects.filter(pk__in=gone).update(details_found=False, details_checked_at=timezone.now())
    if misses and (found or gone or len(misses) < 3):
        Title.objects.filter(pk__in=misses).update(details_found=False, details_checked_at=timezone.now())
    elif misses:
        # Nothing came back for a whole batch: TMDB is down or the key is
        # wrong, not "TMDB has nothing for these". Mark nothing; the next run
        # tries again.
        raise TmdbUnavailable(f"No details for any of {len(misses)} titles")
    for collection_id in _collections_due(now)[:size]:
        if gap:
            time.sleep(gap)
        try:
            refresh_collection(collection_id, now)
        except Exception:
            logger.exception("Collection %s failed", collection_id)
    return len(titles), found, [t.pk for t in titles]


def queue_fill():
    """Starts the fill (tasks.fill_title_details) when there is something
    to fill and it isn't running already. Never raises."""
    from django.conf import settings

    if not getattr(settings, "BADGE_REBUILD_IN_BACKGROUND", True):
        return False  # the test suite: no broker
    try:
        if cache.get(LOCK_KEY) or not pending().exists():
            return False
        from .tasks import fill_title_details

        fill_title_details.apply_async(countdown=10, retry=False)
        return True
    except Exception:
        logger.exception("Queueing the title-details fill failed")
        return False


def recount_quietly(title_ids):
    """The profiles that watched these titles, recounted without a sound."""
    from . import badges

    if not title_ids:
        return 0
    ids = set(WatchEvent.objects.filter(title_id__in=title_ids).values_list("profile_id", flat=True).distinct())
    return badges.refresh_profiles(ids)
