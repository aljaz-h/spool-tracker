"""Spool's copies of tracked titles, for when TMDB removes one (0.215.0).

TMDB deletes titles now and then (fan edits like One Pace, duplicates,
entries it decides don't belong). Everything Spool shows about a title
comes from TMDB, so a deleted one used to lose its page, its episode list
and its Up next. This module keeps it working:

- The copy. With Settings > Server > Integrations > "Keep a copy of titles
  in case TMDB removes them" on, every title someone watched, is watching or
  has on a list gets a copy of TMDB's last good answer: its details (with
  credits, videos, backdrops, keywords, external ids and age ratings merged
  in) and every season with its episodes, trimmed to what the pages show
  and compressed (TmdbCopy, one row per part). Mostly built from answers
  Spool loaded anyway (a page view queues capture(); nightly refresh()
  after the release sync); only what isn't cached is asked for, a few
  seasons per request, below TMDB's limit. Airing shows are refreshed
  nightly, everything else at least every REFRESH_AFTER, spread out over
  the nights. A copy goes when nobody tracks the title any more.

- Detection (check_removed). Only TMDB's own 404 counts, never an outage,
  a timeout, a wrong key or a rate limit. A title is marked removed after
  404s on two different days. It is then looked up once by its IMDb id: if
  TMDB has exactly one title of the same type under it, Spool switches to
  that id (or, when the new id is already in Spool, shows it to the server
  owner instead of merging). Removed titles are looked at again every
  RECHECK_AFTER; one that is back loses the mark.

- The answers (answer). tmdb._list_request asks here when TMDB answered
  404, or could not be reached and nothing is cached: the copy answers in
  TMDB's own shape, so every page, badge and statistic works unchanged.
  A removed title without a copy gets a stand-in built from what Spool
  itself has (name, poster, year, genres, cast, seasons, episodes).
"""

import datetime
import json
import logging
import re
import threading
import time
import zlib

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

# The details request a copy is made from: everything the title page,
# its Details panel and the badges read from TMDB in one answer.
SUB_PARTS = ("credits", "videos", "images", "keywords", "external_ids")
RATINGS_PART = {"movie": "release_dates", "tv": "content_ratings"}
# What pages show but a copy leaves out (similar titles, where to watch).
LEFT_OUT = ("recommendations", "similar", "watch/providers")

REFRESH_AFTER = datetime.timedelta(days=140)  # about 5 months
MAX_AGE = datetime.timedelta(days=180)  # never older than this for a title still on TMDB
RECHECK_AFTER = datetime.timedelta(days=30)
REQUEST_GAP = 0.25  # seconds between TMDB requests (4 a second, TMDB allows about 40)
NIGHTLY_NEW = 400  # new copies a night: the first fill takes a few nights
NIGHTLY_CHECKS = 200  # titles looked at for detection a night
SEASONS_PER_REQUEST = 19  # TMDB appends up to 20 items to one request
CAPTURE_LOCK = "tmdb-copy-capture:{}"
NIGHTLY_LOCK = "tmdb-copies-nightly"
AIRING_STATUSES = ("Returning Series", "In Production", "Planned", "Pilot")

_PATH = re.compile(r"^(movie|tv)/(\d+)(?:/(.+))?$")
_SEASON = re.compile(r"^season/(\d+)$")
_EPISODE_CREW_JOBS = ("Director", "Writer", "Screenplay", "Teleplay", "Story")


# --- Storage --------------------------------------------------------------


def encode(doc):
    return zlib.compress(json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode(), 9)


def decode(blob):
    return json.loads(zlib.decompress(bytes(blob)).decode())


def enabled():
    """The server owner's switch (off by default)."""
    from .models import InstanceConfig

    try:
        return bool(InstanceConfig.load().keep_tmdb_copies)
    except Exception:
        logger.warning("Could not read the TMDB copy setting", exc_info=True)
        return False


def tmdb_ref(title):
    """("movie"|"tv", int tmdb id) or None."""
    from .integrations import tmdb

    raw = str((title.external_ids or {}).get("tmdb") or "").strip()
    if not raw.isdigit():
        return None
    return tmdb.media_type_for(title), int(raw)


def tracked_titles():
    """What gets a copy: titles someone watched, is watching or has on a list."""
    from .selectors import titles_needing_release_sync

    return titles_needing_release_sync().filter(external_ids__has_key="tmdb").exclude(external_ids__tmdb="")


# --- The in-process index -------------------------------------------------
#
# answer() is asked on every failed or uncached TMDB read, often from a
# view's thread pool, so it mustn't query the database each time: the set
# of (kind, id) that have a copy or are marked removed is kept here and
# reloaded every MEMO_SECONDS (and at once in this process after a change).
# Parts read are kept for the same time, so a page's pool threads read
# what its own thread loaded (prepare()).

MEMO_SECONDS = 60
_memo_lock = threading.Lock()
_memo = {"at": None, "copies": frozenset(), "removed": {}, "sources": {}}
_parts = {}  # (kind, id, part) -> (loaded_at, doc or None)


def invalidate():
    with _memo_lock:
        _memo["at"] = None
        _parts.clear()


_thread = threading.local()


def _request_started(**kwargs):
    _thread.request = True


def _request_finished(**kwargs):
    _thread.request = False


def _connect_signals():
    from django.core.signals import request_finished, request_started

    request_started.connect(_request_started, dispatch_uid="tmdb_copies_request_started")
    request_finished.connect(_request_finished, dispatch_uid="tmdb_copies_request_finished")


_connect_signals()


def _in_pool_thread():
    """A worker thread a page started for its TMDB reads (a view's
    ThreadPoolExecutor), which must not touch the database. Not by thread
    name: gunicorn's own request threads are ThreadPoolExecutor threads
    too. A request's thread is marked by Django's request_started."""
    if threading.current_thread() is threading.main_thread():
        return False
    return not getattr(_thread, "request", False)


def _index():
    now = time.monotonic()
    with _memo_lock:
        if _memo["at"] is not None and now - _memo["at"] < MEMO_SECONDS:
            return _memo
        if _in_pool_thread():
            # Never the database from a pool thread: what was loaded, or nothing.
            return _memo if _memo["at"] is not None else None
    from .integrations import tmdb
    from .models import Title, TmdbCopy

    copies = frozenset(TmdbCopy.objects.filter(part="").values_list("kind", "tmdb_id"))
    # 0.215.2 (other_sources.py): shows answered from another episode list.
    sources = {
        (kind, tmdb_id): title_id
        for kind, tmdb_id, title_id in TmdbCopy.objects.filter(part="src:").values_list("kind", "tmdb_id", "title_id")
    }
    removed = {}
    for title in Title.objects.filter(tmdb_removed_on__isnull=False).only("id", "external_ids", "media_type"):
        ref = tmdb_ref(title)
        if ref:
            removed[ref] = title.pk
    with _memo_lock:
        _memo.update(at=now, copies=copies, removed=removed, sources=sources)
    return _memo


def _load_part(kind, tmdb_id, part):
    key = (kind, tmdb_id, part)
    now = time.monotonic()
    with _memo_lock:
        hit = _parts.get(key)
        if hit and (now - hit[0] < MEMO_SECONDS or _in_pool_thread()):
            return hit[1]
    if _in_pool_thread():
        return None
    from .models import TmdbCopy

    row = TmdbCopy.objects.filter(kind=kind, tmdb_id=tmdb_id, part=part).only("data").first()
    doc = decode(row.data) if row else None
    with _memo_lock:
        if len(_parts) > 512:
            _parts.clear()
        _parts[key] = (now, doc)
    return doc


def prepare(kind, tmdb_id):
    """Loads a title's copy into this process before a page starts its
    thread pool (whose threads then never touch the database). Cheap when
    there is no copy."""
    try:
        from . import other_sources

        other_sources.prepare(kind, tmdb_id)
        index = _index()
        if (kind, tmdb_id) not in index["copies"] and (kind, tmdb_id) not in index["removed"]:
            return
        _load_part(kind, tmdb_id, "")
        _load_part(kind, tmdb_id, "images")
        title_id = index["removed"].get((kind, tmdb_id))
        if title_id is not None and (kind, tmdb_id) not in index["copies"]:
            from .models import Title

            title = Title.objects.filter(pk=title_id).prefetch_related("genres").first()
            if title is not None:
                with _memo_lock:
                    _parts[(kind, tmdb_id, "standin")] = (time.monotonic(), _standin_base(kind, tmdb_id, title))
    except Exception:
        logger.warning("Loading the TMDB copy of %s/%s failed", kind, tmdb_id, exc_info=True)


# --- Answering ------------------------------------------------------------


def answer(path, params, reason):
    """TMDB's answer for path from the copy, or None. reason: "404" (TMDB
    says it's gone), "down" (TMDB couldn't be reached, nothing cached) or
    "cache_only" (a page that only reads the cache). A removed title
    without a copy is answered from Spool's own records."""
    match = _PATH.match(path)
    if not match:
        return None
    kind, tmdb_id, sub = match.group(1), int(match.group(2)), match.group(3) or ""
    if sub in LEFT_OUT:
        return None
    try:
        index = _index()
        if index is None:
            return None
        has_copy = (kind, tmdb_id) in index["copies"]
        removed_id = index["removed"].get((kind, tmdb_id))
        if not has_copy and removed_id is None:
            return None
        doc = _answer(kind, tmdb_id, sub, has_copy, removed_id)
    except Exception:
        logger.warning("Reading the TMDB copy for %s failed", path, exc_info=True)
        return None
    return doc


def _answer(kind, tmdb_id, sub, has_copy, removed_id):
    season = _SEASON.match(sub)
    if has_copy:
        if season:
            doc = _load_part(kind, tmdb_id, sub)
            if doc is not None and doc.get("id") is None:
                doc = dict(doc, id=0)  # saved before 0.215.0 kept the season's id
        else:
            base = _load_part(kind, tmdb_id, "")
            doc = base if not sub else _sub_answer(kind, base, sub)
    else:
        doc = None
    if removed_id is not None:
        doc = _with_local_rows(kind, tmdb_id, sub, doc, removed_id)
    if doc is None:
        return None
    pictures = (_load_part(kind, tmdb_id, "images") or {}).get("files") if has_copy or removed_id else None
    return _rewrite_pictures(doc, pictures) if pictures else doc


def _sub_answer(kind, base, sub):
    if base is None:
        return None
    if sub in SUB_PARTS or sub == RATINGS_PART.get(kind):
        part = base.get(sub)
        return part if isinstance(part, dict) else None
    return None


def _rewrite_pictures(doc, files):
    """Every TMDB picture path the server saved, as its local address."""
    if isinstance(doc, dict):
        return {k: _rewrite_pictures(v, files) for k, v in doc.items()}
    if isinstance(doc, list):
        return [_rewrite_pictures(v, files) for v in doc]
    if isinstance(doc, str) and doc in files:
        return files[doc]
    return doc


def _with_local_rows(kind, tmdb_id, sub, doc, title_id):
    """A removed title: Spool's own episodes merged into the copy (added by
    hand or from TVmaze/AniList/Tenrai), or, with no copy, a stand-in from
    what Spool has."""
    from .models import Episode, Title, TitleSeason

    season = _SEASON.match(sub)
    if sub and not season:
        # The credits, videos... of the copy, or of the stand-in.
        if doc is not None:
            return doc
        if sub not in ("credits", "external_ids"):
            return None
        standin = _load_part(kind, tmdb_id, "standin") if _in_pool_thread() else None
        if standin is None and not _in_pool_thread():
            title = Title.objects.filter(pk=title_id).prefetch_related("genres").first()
            standin = _standin_base(kind, tmdb_id, title) if title else None
        return (standin or {}).get(sub)
    if _in_pool_thread():
        return doc if doc is not None else _load_part(kind, tmdb_id, "standin")
    title = Title.objects.filter(pk=title_id).prefetch_related("genres").first()
    if title is None:
        return doc
    if season:
        number = int(season.group(1))
        local = list(Episode.objects.filter(title_id=title_id, season=number).order_by("episode"))
        if doc is None:
            if not local and not TitleSeason.objects.filter(title_id=title_id, season=number).exists():
                return None
            doc = {"id": 0, "season_number": number, "name": f"Season {number}", "episodes": []}
        else:
            doc = dict(doc, episodes=list(doc.get("episodes") or []))
        have = {ep.get("episode_number") for ep in doc["episodes"]}
        for ep in local:
            if ep.episode not in have:
                doc["episodes"].append({
                    "episode_number": ep.episode, "season_number": number, "name": ep.name,
                    "runtime": ep.runtime_minutes, "air_date": None, "overview": "", "still_path": None,
                })
        doc["episodes"].sort(key=lambda e: e.get("episode_number") or 0)
        return doc
    base = doc if doc is not None else _standin_base(kind, tmdb_id, title)
    return _merge_local_seasons(kind, base, title_id)


def _merge_local_seasons(kind, base, title_id):
    if kind != "tv":
        return base
    from django.db.models import Max

    from .models import Episode, TitleSeason

    counts = dict(TitleSeason.objects.filter(title_id=title_id).values_list("season", "episode_count"))
    for season, top in Episode.objects.filter(title_id=title_id, season__gt=0).values_list("season").annotate(
        top=Max("episode")
    ):
        counts[season] = max(counts.get(season) or 0, top or 0)
    seasons = {s.get("season_number"): dict(s) for s in base.get("seasons") or []}
    for number, count in counts.items():
        entry = seasons.setdefault(number, {"season_number": number, "name": f"Season {number}", "air_date": None})
        entry["episode_count"] = max(entry.get("episode_count") or 0, count or 0)
    ordered = [seasons[n] for n in sorted(seasons, key=lambda n: (n is None, n))]
    regular = [s for s in ordered if s.get("season_number")]
    return dict(
        base,
        seasons=ordered,
        number_of_seasons=max(base.get("number_of_seasons") or 0, len(regular)),
        number_of_episodes=max(base.get("number_of_episodes") or 0, sum(s.get("episode_count") or 0 for s in regular)),
    )


def _standin_base(kind, tmdb_id, title):
    """TMDB's details shape from Spool's own records. Never saved as a copy."""
    from .models import TitleSeason

    date = title.release_date.isoformat() if title.release_date else None
    cast = [
        {"name": name, "character": "", "gender": (title.cast_genders or {}).get(name) or 0, "order": i}
        for i, name in enumerate(title.cast or [])
    ]
    crew = [{"name": n, "job": "Director", "department": "Directing"} for n in title.directors or []]
    crew += [{"name": n, "job": "Writer", "department": "Writing"} for n in title.writers or []]
    doc = {
        "id": tmdb_id,
        "poster_path": title.poster_url or None,
        "backdrop_path": None,
        "overview": "",
        "genres": [{"name": g.name} for g in title.genres.all()],
        "original_language": title.original_language or None,
        "status": title.show_status or None,
        "credits": {"cast": cast, "crew": crew},
        "external_ids": {"imdb_id": (title.external_ids or {}).get("imdb")},
        "spool_standin": True,
        "spool_year": title.year,
    }
    if kind == "movie":
        doc.update(title=title.name, release_date=date, runtime=title.runtime_minutes)
    else:
        seasons = [
            {
                "season_number": s.season, "name": f"Season {s.season}", "episode_count": s.episode_count,
                "air_date": s.air_date.isoformat() if s.air_date else None,
            }
            for s in TitleSeason.objects.filter(title=title).order_by("season")
        ]
        doc.update(
            name=title.name, first_air_date=date, seasons=seasons,
            networks=[{"name": title.network}] if title.network else [],
        )
    return doc


# --- Trimming -------------------------------------------------------------


def _pick(item, *fields):
    return {f: item[f] for f in fields if item.get(f) not in (None, "", [])}


def trim_base(data):
    """The details answer cut to what Spool's pages read."""
    doc = {k: v for k, v in data.items() if k not in LEFT_OUT and k not in ("production_companies", "seasons")}
    doc["production_companies"] = [_pick(c, "id", "name") for c in data.get("production_companies") or []]
    doc["seasons"] = [
        _pick(s, "id", "season_number", "name", "episode_count", "air_date", "poster_path")
        for s in data.get("seasons") or []
    ]
    for key in ("networks", "created_by"):
        if key in data:
            doc[key] = [_pick(n, "id", "name") for n in data.get(key) or []]
    credits = data.get("credits")
    if isinstance(credits, dict):
        doc["credits"] = {
            "cast": [
                _pick(c, "id", "name", "character", "profile_path", "gender", "order", "known_for_department")
                for c in (credits.get("cast") or [])[:60]
            ],
            "crew": [
                _pick(c, "id", "name", "job", "department", "profile_path", "gender")
                for c in credits.get("crew") or []
            ][:120],
        }
    videos = data.get("videos")
    if isinstance(videos, dict):
        doc["videos"] = {"results": [
            _pick(v, "key", "site", "type", "official", "name", "published_at", "iso_639_1")
            for v in videos.get("results") or []
            if v.get("site") == "YouTube" and v.get("key")
        ][:12]}
    images = data.get("images")
    if isinstance(images, dict):
        backdrops = sorted(images.get("backdrops") or [], key=lambda b: b.get("vote_average") or 0, reverse=True)
        doc["images"] = {"backdrops": [_pick(b, "file_path", "vote_average", "aspect_ratio") for b in backdrops[:12]]}
    return doc


def trim_season(data, season_id=None):
    episodes = []
    for ep in data.get("episodes") or []:
        item = _pick(
            ep, "id", "episode_number", "season_number", "name", "overview", "still_path", "air_date",
            "runtime", "vote_average", "episode_type",
        )
        crew = [_pick(c, "id", "name", "job") for c in ep.get("crew") or [] if c.get("job") in _EPISODE_CREW_JOBS]
        guests = [_pick(g, "id", "name", "character", "profile_path") for g in (ep.get("guest_stars") or [])[:30]]
        if crew:
            item["crew"] = crew
        if guests:
            item["guest_stars"] = guests
        episodes.append(item)
    doc = _pick(data, "id", "_id", "name", "season_number", "air_date", "poster_path", "overview")
    # A season appended to the details request has no "id" (only "_id");
    # the season's own id comes from the details' season list then.
    doc["id"] = data.get("id") or season_id or 0
    doc["episodes"] = episodes
    return doc


# --- Saving ---------------------------------------------------------------


def _save_part(title, kind, tmdb_id, part, doc, now):
    from .models import TmdbCopy

    blob = encode(doc)
    row = TmdbCopy.objects.filter(kind=kind, tmdb_id=tmdb_id, part=part).first()
    if row is None:
        TmdbCopy.objects.create(
            title=title, kind=kind, tmdb_id=tmdb_id, part=part, data=blob, size=len(blob), saved_at=now, checked_at=now
        )
        return
    changed = bytes(row.data) != blob
    row.title = title
    row.checked_at = now
    fields = ["title", "checked_at"]
    if changed:
        row.data, row.size, row.saved_at = blob, len(blob), now
        fields += ["data", "size", "saved_at"]
    row.save(update_fields=fields)


def _cached(path, params=None):
    from .integrations import tmdb

    try:
        return cache.get(tmdb._cache_key(path, params or {}))
    except Exception:
        return None


def _base_from_cache(kind, tmdb_id):
    """The details and its parts as already cached by page views, the
    release sync and the details task; None when the details themselves
    aren't cached."""
    path = f"{kind}/{tmdb_id}"
    ratings = RATINGS_PART[kind]
    base = None
    for params in (
        {"append_to_response": f"{ratings},credits,videos,images,keywords,external_ids"},
        {"append_to_response": f"{ratings},credits"},
        {"append_to_response": ratings},
        {},
    ):
        found = _cached(path, params)
        if found and found.get("id") is not None:
            base = dict(found)
            break
    if base is None:
        return None, list(SUB_PARTS) + [ratings]
    missing = []
    for sub in SUB_PARTS + (ratings,):
        if isinstance(base.get(sub), dict):
            continue
        found = _cached(f"{path}/{sub}")
        if found and (found.get("id") is not None or sub in ("credits", "videos", "images", "keywords")):
            base[sub] = found
        else:
            missing.append(sub)
    return base, missing


class Gone(Exception):
    """TMDB answered 404 for the title itself."""


def _fetch(path, params=None):
    """One real request (no copies, no fail cache short-cut). Raises Gone on
    TMDB's own 404; returns None when TMDB couldn't be reached."""
    from .integrations import tmdb

    with tmdb.real_answers(), tmdb.track_not_found() as gone:
        data = tmdb._list_request(path, params or {}, ttl=None)
    if gone and path in gone:
        raise Gone(path)
    if not data or data.get("id") is None:
        return None
    return data


def build(title, network=True, now=None, gap=REQUEST_GAP):
    """Saves (or refreshes) a title's copy. Cached answers first; with
    network, whatever is missing is asked for: the details with every
    missing part appended in one request, and missing seasons up to
    SEASONS_PER_REQUEST at a time. Returns "saved", "partial" (not cached
    and network off), "gone" (TMDB 404) or "down". A 200 clears a first
    404 day."""
    ref = tmdb_ref(title)
    if not ref:
        return "no id"
    kind, tmdb_id = ref
    now = now or timezone.now()
    base, missing = _base_from_cache(kind, tmdb_id)
    requests_made = 0

    def ask(items):
        nonlocal requests_made
        if gap and requests_made:
            time.sleep(gap)
        requests_made += 1
        return _fetch(f"{kind}/{tmdb_id}", {"append_to_response": ",".join(items)} if items else {})

    try:
        if base is None or (missing and kind == "movie"):
            # The details themselves (and their missing parts) first: a
            # show's seasons are listed there.
            if not network:
                return "partial"
            fresh = ask(missing)
            if fresh is None:
                return "down"
            base, missing = {**(base or {}), **fresh}, []
        seasons = {}
        need = []
        if kind == "tv":
            for number in [s.get("season_number") for s in base.get("seasons") or []]:
                if number is None:
                    continue
                found = _cached(f"tv/{tmdb_id}/season/{number}")
                if found and found.get("id") is not None:
                    seasons[number] = found
                else:
                    need.append(f"season/{number}")
        # What is still missing rides along with the seasons: a show whose
        # details and seasons were all cached costs nothing.
        items = list(missing) + need
        if items and not network:
            return "partial"
        for start in range(0, len(items), SEASONS_PER_REQUEST):
            chunk = items[start:start + SEASONS_PER_REQUEST]
            fresh = ask(chunk)
            if fresh is None:
                return "down"
            for item in chunk:
                part = fresh.get(item)
                if not isinstance(part, dict):
                    continue
                if item.startswith("season/"):
                    if part.get("episodes") is not None:
                        seasons[int(item.split("/", 1)[1])] = part
                else:
                    base[item] = part
            if start == 0:
                # The newest top-level fields too (status, next episode...).
                base.update({k: v for k, v in fresh.items() if "/" not in k and k not in SUB_PARTS})
    except Gone:
        note_404(title, now)
        return "gone"
    with transaction.atomic():
        _save_part(title, kind, tmdb_id, "", trim_base(base), now)
        season_ids = {s.get("season_number"): s.get("id") for s in base.get("seasons") or []}
        for number, data in seasons.items():
            _save_part(title, kind, tmdb_id, f"season/{number}", trim_season(data, season_ids.get(number)), now)
        from .models import TmdbCopy

        kept = [f"season/{n}" for n in seasons]
        stale = TmdbCopy.objects.filter(kind=kind, tmdb_id=tmdb_id, part__startswith="season/").exclude(part__in=kept)
        if kind == "tv" and seasons:
            stale.delete()
    note_found(title)
    invalidate()
    return "saved"


def queue_capture(title):
    """A page view: save the copy from what the page just loaded, in the
    worker. Only when the switch is on and the copy is missing or due."""
    from django.conf import settings

    from .models import TmdbCopy

    if title is None or title.tmdb_removed_on or not enabled():
        return False
    ref = tmdb_ref(title)
    if not ref:
        return False
    row = TmdbCopy.objects.filter(kind=ref[0], tmdb_id=ref[1], part="").only("checked_at").first()
    if row and row.checked_at > timezone.now() - datetime.timedelta(days=30):
        return False
    try:
        if not cache.add(CAPTURE_LOCK.format(title.pk), 1, 3600):
            return False
    except Exception:
        return False
    if not getattr(settings, "BADGE_REBUILD_IN_BACKGROUND", True):
        return False  # the test suite: no worker
    try:
        from .tasks import capture_tmdb_copy

        capture_tmdb_copy.apply_async((title.pk,), countdown=30, retry=False)
        return True
    except Exception:
        logger.warning("Queueing the TMDB copy of title %s failed", title.pk, exc_info=True)
        return False


# --- Detection ------------------------------------------------------------


def note_404(title, now=None):
    """TMDB said 404 for the title itself today. The first day is kept; a
    404 on a later day marks it removed (mark_removed)."""
    from .models import Title

    today = timezone.localdate(now) if now else timezone.localdate()
    if title.tmdb_removed_on:
        return False
    if title.tmdb_404_on is None:
        title.tmdb_404_on = today
        Title.objects.filter(pk=title.pk).update(tmdb_404_on=today)
        return False
    if title.tmdb_404_on < today:
        mark_removed(title, now)
        return True
    return False


def note_found(title):
    """TMDB answered 200 for the title: a first 404 day is forgotten."""
    from .models import Title

    if title.tmdb_404_on and not title.tmdb_removed_on:
        title.tmdb_404_on = None
        Title.objects.filter(pk=title.pk).update(tmdb_404_on=None)


def note_base_paths(gone_paths, titles_by_ref, now=None):
    """After a block in tmdb.track_not_found(): notes a 404 for every title
    whose own details path is among the paths that 404'd."""
    for path in set(gone_paths or ()):
        match = _PATH.match(path)
        if match and not match.group(3):
            title = titles_by_ref.get((match.group(1), int(match.group(2))))
            if title is not None:
                note_404(title, now)


def _find_by_imdb(kind, imdb_id):
    """TMDB's /find for an IMDb id: the ids of this kind it lists, or None
    when TMDB couldn't be reached."""
    from .integrations import tmdb

    if not imdb_id:
        return []
    with tmdb.real_answers():
        data = tmdb._list_request(f"find/{imdb_id}", {"external_source": "imdb_id"}, ttl=3600)
    if not data or ("movie_results" not in data and "tv_results" not in data):
        return None
    return [r.get("id") for r in data.get(f"{kind}_results") or [] if r.get("id")]


def mark_removed(title, now=None):
    """The second 404 day: try the IMDb id, else mark it removed, save its
    pictures, log it and tell the people who watch it or have it on a list."""
    from . import other_sources
    from .models import Title

    now = now or timezone.now()
    if other_sources.for_title(title):
        return other_sources.mark_removed(title, now)  # 0.215.2: quietly, its list answers
    ref = tmdb_ref(title)
    if ref and switch_by_imdb(title, ref, now):
        return "moved"
    title.tmdb_removed_on = timezone.localdate(now)
    title.tmdb_rechecked_at = now
    Title.objects.filter(pk=title.pk).update(
        tmdb_removed_on=title.tmdb_removed_on, tmdb_rechecked_at=now, tmdb_candidate_id=title.tmdb_candidate_id
    )
    invalidate()
    if enabled():
        try:
            save_pictures(title)
            use_saved_poster(title)
        except Exception:
            logger.exception("Saving the pictures of removed title %s failed", title.pk)
    if copy_saved_on(title) is None:
        try:
            fill_episodes(title)
        except Exception:
            logger.exception("Filling the episodes of removed title %s failed", title.pk)
    _announce(title)
    return "removed"


def switch_by_imdb(title, ref, now):
    """TMDB lists exactly one title of the same type under the IMDb id: the
    title moves to that id. When that id is already in Spool it isn't
    merged; the owner sees it in Settings > Maintenance."""
    from .models import Title

    kind, tmdb_id = ref
    imdb_id = (title.external_ids or {}).get("imdb")
    ids = _find_by_imdb(kind, imdb_id)
    ids = [i for i in ids or [] if i != tmdb_id]
    if len(ids) != 1:
        return False
    new_id = ids[0]
    taken = Title.objects.filter(external_ids__tmdb=str(new_id)).exclude(pk=title.pk)
    taken = [t for t in taken if tmdb_ref(t) and tmdb_ref(t)[0] == kind]
    if taken:
        title.tmdb_candidate_id = new_id
        return False
    move_to(title, kind, tmdb_id, new_id, now)
    return True


def move_to(title, kind, old_id, new_id, now=None):
    """Points the title at another TMDB id: the old one is kept as an alias,
    its details are fetched again and the old copy goes."""
    from .models import Title, TitleSeason, TmdbCopy

    ids = dict(title.external_ids or {})
    old = [str(i) for i in ids.get("tmdb_old") or []]
    if str(old_id) not in old:
        old.append(str(old_id))
    ids.update(tmdb=str(new_id), tmdb_old=old, tmdb_kind=kind)
    with transaction.atomic():
        Title.objects.filter(pk=title.pk).update(
            external_ids=ids, tmdb_404_on=None, tmdb_removed_on=None, tmdb_rechecked_at=None,
            tmdb_candidate_id=None, details_checked_at=None, details_found=None,
        )
        TmdbCopy.objects.filter(kind=kind, tmdb_id=old_id).delete()
        TitleSeason.objects.filter(title=title).delete()
    title.external_ids = ids
    title.tmdb_404_on = title.tmdb_removed_on = title.tmdb_rechecked_at = title.tmdb_candidate_id = None
    title.details_checked_at = title.details_found = None
    use_tmdb_poster(title, kind, new_id)
    _log(title, f"{title.name}: TMDB moved it from {kind}/{old_id} to {kind}/{new_id}.")
    invalidate()
    from . import title_details

    title_details.queue_fill()


def unmark(title):
    from .models import Title

    Title.objects.filter(pk=title.pk).update(
        tmdb_404_on=None, tmdb_removed_on=None, tmdb_rechecked_at=None, tmdb_candidate_id=None
    )
    title.tmdb_404_on = title.tmdb_removed_on = title.tmdb_rechecked_at = title.tmdb_candidate_id = None
    _log(title, f"{title.name} is back on TMDB.")
    invalidate()


def look_again(title, now=None):
    """Settings > Maintenance's "Look again" and the 30-day check: is the
    title back on TMDB? Returns "back", "moved", "gone" or "down"."""
    from . import other_sources
    from .models import Title

    now = now or timezone.now()
    ref = tmdb_ref(title)
    if not ref or other_sources.for_title(title):
        return "gone"  # 0.215.2: a show another list answers for stays with it
    try:
        data = _fetch(f"{ref[0]}/{ref[1]}")
    except Gone:
        data = False
    if data is None:
        return "down"
    if data:
        unmark(title)
        use_tmdb_poster(title, ref[0], ref[1], data.get("poster_path") if isinstance(data, dict) else None)
        if enabled():
            build(title, network=True, now=now)
        return "back"
    title.tmdb_rechecked_at = now
    if switch_by_imdb(title, ref, now):
        return "moved"
    Title.objects.filter(pk=title.pk).update(tmdb_rechecked_at=now, tmdb_candidate_id=title.tmdb_candidate_id)
    return "gone"


def _log(title, detail):
    from .models import DataLog
    from .tasks import _log_system_datalog

    try:
        _log_system_datalog(DataLog.Action.TMDB_REMOVED, 1, [title.name], detail)
    except Exception:
        logger.exception("Logging the TMDB change for title %s failed", title.pk)


def recipients(title):
    """People watching it (in progress or planned) or with it on a list -
    not those who only have it in their history."""
    from .models import Profile, WatchListItem, WatchProgress

    ids = set(
        WatchProgress.objects.filter(title=title)
        .exclude(status__in=[WatchProgress.Status.COMPLETED, WatchProgress.Status.DROPPED])
        .values_list("profile_id", flat=True)
    )
    ids |= set(
        WatchListItem.objects.filter(title=title, watchlist__is_shared=False).values_list(
            "watchlist__profile_id", flat=True
        )
    )
    if WatchListItem.objects.filter(title=title, watchlist__is_shared=True).exists():
        ids |= set(Profile.objects.values_list("id", flat=True))
    return Profile.objects.filter(id__in=ids)


def _announce(title):
    from .models import Notification
    from .notifications import notify

    _log(title, f"{title.name} is no longer on TMDB.")
    message = f"{title.name} is no longer on TMDB. Your history and Spool's saved copy stay."[:255]
    for profile in recipients(title):
        try:
            notify(profile, Notification.Kind.TMDB_REMOVED, lookup={"title": title}, message=message)
        except Exception:
            logger.exception("Notifying profile %s about removed title %s failed", profile.pk, title.pk)


# --- Pictures -------------------------------------------------------------

PICTURE_DIR = "tmdb_saved"
_PICTURE_SIZES = {"poster": "w500", "backdrop": "w1280", "still": "w500", "profile": "w185"}


def _picture_paths(kind, tmdb_id):
    """(path, size) for the poster, backdrop, season posters and episode
    stills in the copy."""
    paths = []
    base = _load_part(kind, tmdb_id, "") or {}
    if base.get("poster_path"):
        paths.append((base["poster_path"], "poster"))
    if base.get("backdrop_path"):
        paths.append((base["backdrop_path"], "backdrop"))
    for season in base.get("seasons") or []:
        if season.get("poster_path"):
            paths.append((season["poster_path"], "poster"))
        part = _load_part(kind, tmdb_id, f"season/{season.get('season_number')}") or {}
        for ep in part.get("episodes") or []:
            if ep.get("still_path"):
                paths.append((ep["still_path"], "still"))
    return [(p, s) for p, s in paths if isinstance(p, str) and p.startswith("/") and not p.startswith("/media/")]


def save_pictures(title, fetch=None):
    """Downloads the removed title's pictures to the server (MEDIA_ROOT),
    skipping ones TMDB already deleted, and records them in the "images"
    part. Returns how many were saved."""
    import os

    import requests
    from django.conf import settings

    from .models import TmdbCopy

    ref = tmdb_ref(title)
    if not ref:
        return 0
    kind, tmdb_id = ref
    invalidate()
    if not TmdbCopy.objects.filter(kind=kind, tmdb_id=tmdb_id, part="").exists():
        return 0
    existing = (_load_part(kind, tmdb_id, "images") or {}).get("files") or {}
    files = dict(existing)
    folder = os.path.join(settings.MEDIA_ROOT, PICTURE_DIR, kind, str(tmdb_id))
    fetch = fetch or (lambda url: requests.get(url, timeout=15))
    saved = 0
    for path, size in _picture_paths(kind, tmdb_id):
        if path in files:
            continue
        name = os.path.basename(path)
        if not re.fullmatch(r"[A-Za-z0-9_\-]+\.(jpg|jpeg|png|webp)", name):
            continue
        try:
            resp = fetch(f"https://image.tmdb.org/t/p/{_PICTURE_SIZES[size]}{path}")
        except Exception:
            continue
        if getattr(resp, "status_code", 0) != 200 or not resp.content:
            continue  # already gone at TMDB
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(resp.content)
        files[path] = f"{settings.MEDIA_URL.rstrip('/')}/{PICTURE_DIR}/{kind}/{tmdb_id}/{name}"
        saved += 1
    if files != existing:
        _save_part(title, kind, tmdb_id, "images", {"files": files}, timezone.now())
        invalidate()
    return saved


def delete_pictures(kind, tmdb_id):
    import os
    import shutil

    from django.conf import settings

    folder = os.path.join(settings.MEDIA_ROOT, PICTURE_DIR, kind, str(tmdb_id))
    if os.path.isdir(folder):
        shutil.rmtree(folder, ignore_errors=True)


def _is_saved_picture(url):
    return bool(url) and url.startswith(_saved_prefix())


def _set_poster(title, url):
    from .models import Title

    if url and url != title.poster_url:
        Title.objects.filter(pk=title.pk).update(poster_url=url)
        title.poster_url = url
        return True
    return False


def use_saved_poster(title):
    """A removed title's poster everywhere (lists, History, Home) becomes the
    saved one, because TMDB's file may disappear too. Nothing changes when
    no poster was saved. Returns True when the poster changed."""
    ref = tmdb_ref(title)
    if not ref:
        return False
    kind, tmdb_id = ref
    path = (_load_part(kind, tmdb_id, "") or {}).get("poster_path")
    files = (_load_part(kind, tmdb_id, "images") or {}).get("files") or {}
    return _set_poster(title, files.get(path) if path else None)


def use_tmdb_poster(title, kind, tmdb_id, poster_path=None):
    """The title is on TMDB again (back, or moved to another id): a saved
    poster gives way to TMDB's. poster_path is TMDB's current one when the
    caller has it; otherwise it comes from the saved pictures or, for a new
    id, from TMDB. A poster that isn't a saved one is left alone."""
    from .integrations import tmdb

    if not _is_saved_picture(title.poster_url):
        return False
    if not poster_path:
        files = (_load_part(kind, tmdb_id, "images") or {}).get("files") or {}
        poster_path = next((p for p, url in files.items() if url == title.poster_url), None)
    if poster_path:
        return _set_poster(title, f"{tmdb.IMAGE_BASE}{poster_path}")
    try:
        with tmdb.real_answers():
            details = tmdb.get_full_details(kind, tmdb_id)
    except Exception:
        logger.exception("Fetching the TMDB poster of title %s failed", title.pk)
        return False
    return _set_poster(title, (details or {}).get("poster_url"))


# --- Nightly --------------------------------------------------------------


def prune(now=None):
    """Copies of titles nobody tracks any more go, and with the switch off
    so do copies of titles still on TMDB (a removed title's copy stays).
    Returns how many parts were deleted."""
    from .models import TmdbCopy

    tracked = tracked_titles().values("id")
    gone = TmdbCopy.objects.exclude(title_id__in=tracked)
    if not enabled():
        gone = TmdbCopy.objects.filter(Q(title__tmdb_removed_on__isnull=True) | ~Q(title_id__in=tracked))
    # 0.215.2: another list's episodes stay (other_sources.py), whoever has the show.
    gone = gone.exclude(part__startswith="src:")
    pairs = set(gone.values_list("kind", "tmdb_id"))
    count, _ = gone.delete()
    for kind, tmdb_id in pairs:
        if not TmdbCopy.objects.filter(kind=kind, tmdb_id=tmdb_id).exists():
            delete_pictures(kind, tmdb_id)
    sweep_pictures()
    if count:
        invalidate()
    return count


def sweep_pictures():
    """Deletes saved-picture folders whose title has no copy any more (a
    folder left behind by a crash or a manual database change)."""
    import os

    from django.conf import settings

    from .models import TmdbCopy

    root = os.path.join(settings.MEDIA_ROOT, PICTURE_DIR)
    if not os.path.isdir(root):
        return 0
    removed = 0
    for kind in ("movie", "tv"):
        folder = os.path.join(root, kind)
        if not os.path.isdir(folder):
            continue
        for name in os.listdir(folder):
            if name.isdigit() and not TmdbCopy.objects.filter(kind=kind, tmdb_id=int(name), part="images").exists():
                delete_pictures(kind, int(name))
                removed += 1
    return removed


def due_new():
    """Tracked titles still on TMDB with no copy yet."""
    from . import other_sources
    from .models import TmdbCopy

    return (
        tracked_titles()
        .filter(tmdb_removed_on__isnull=True)
        .exclude(id__in=TmdbCopy.objects.filter(part="").values("title_id"))
        .exclude(id__in=other_sources.title_ids())
    )


def due_refresh(now=None):
    """Copies to refresh tonight: airing shows checked before today, every
    copy older than REFRESH_AFTER, and a share of the oldest so the
    refreshes spread over the nights instead of all falling due together."""
    from .models import TmdbCopy

    now = now or timezone.now()
    live = TmdbCopy.objects.filter(part="", title__tmdb_removed_on__isnull=True)
    start_of_day = now - datetime.timedelta(hours=20)
    airing = list(
        live.filter(kind="tv", checked_at__lt=start_of_day, title__show_status__in=AIRING_STATUSES).values_list(
            "title_id", flat=True
        )
    )
    old = list(live.filter(checked_at__lt=now - REFRESH_AFTER).values_list("title_id", flat=True))
    share = max(1, -(-live.count() // REFRESH_AFTER.days))
    oldest = list(
        live.filter(checked_at__lt=now - datetime.timedelta(days=30)).order_by("checked_at").values_list(
            "title_id", flat=True
        )[:share]
    )
    seen, ids = set(), []
    for title_id in airing + old + oldest:
        if title_id not in seen:
            seen.add(title_id)
            ids.append(title_id)
    return ids


def due_checks(now=None):
    """Titles to look at for detection: a first 404 day before today (or a
    title the details task found nothing for), and removed titles not
    looked at for RECHECK_AFTER."""
    from . import other_sources
    from .models import Title

    now = now or timezone.now()
    today = timezone.localdate(now)
    sourced = other_sources.title_ids()  # 0.215.2: answered by another list
    suspects = (
        Title.objects.filter(tmdb_removed_on__isnull=True)
        .filter(Q(tmdb_404_on__lt=today) | Q(tmdb_404_on__isnull=True, details_found=False))
        .filter(external_ids__has_key="tmdb")
        .exclude(id__in=sourced)
    )
    recheck = Title.objects.filter(tmdb_removed_on__isnull=False).filter(
        Q(tmdb_rechecked_at__isnull=True) | Q(tmdb_rechecked_at__lt=now - RECHECK_AFTER)
    ).exclude(id__in=sourced)
    return suspects, recheck


def check_title(title, now=None):
    """One real request for the title's details: 404 counts towards removal,
    a 200 clears it. Returns "404", "found" or "down"."""
    ref = tmdb_ref(title)
    if not ref:
        return "down"
    try:
        data = _fetch(f"{ref[0]}/{ref[1]}")
    except Gone:
        note_404(title, now)
        return "404"
    if data is None:
        return "down"
    note_found(title)
    return "found"


def nightly(now=None, gap=REQUEST_GAP, limit_new=NIGHTLY_NEW, limit_checks=NIGHTLY_CHECKS):
    """The nightly run: detection, re-checks, refreshes, new copies, prune.
    Stops early when TMDB stops answering. Returns counts."""
    from .integrations import tmdb

    now = now or timezone.now()
    stats = {"checked": 0, "removed": 0, "back": 0, "refreshed": 0, "new": 0, "pruned": 0, "down": 0}
    if not tmdb._api_key():
        return stats
    downs = 0

    def pause():
        if gap:
            time.sleep(gap)

    suspects, recheck = due_checks(now)
    for title in list(suspects.order_by("tmdb_404_on", "id")[:limit_checks]):
        pause()
        result = check_title(title, now)
        stats["checked"] += 1
        if result == "down":
            downs += 1
            if downs >= 3:
                stats["down"] = downs
                return stats
        if title.tmdb_removed_on:
            stats["removed"] += 1
    for title in list(recheck.order_by("tmdb_rechecked_at")[:limit_checks]):
        pause()
        if look_again(title, now) == "back":
            stats["back"] += 1
    if enabled():
        from .models import Title

        for title_id in due_refresh(now):
            title = Title.objects.filter(pk=title_id).first()
            if title is None:
                continue
            pause()
            result = build(title, network=True, now=now, gap=gap)
            if result == "saved":
                stats["refreshed"] += 1
            elif result == "down":
                downs += 1
                if downs >= 3:
                    break
        for title in list(due_new().order_by("id")[:limit_new]):
            if downs >= 3:
                break
            pause()
            result = build(title, network=True, now=now, gap=gap)
            if result == "saved":
                stats["new"] += 1
            elif result == "down":
                downs += 1
    stats["pruned"] = prune(now)
    stats["down"] = downs
    # Titles removed before their poster was swapped (or before 0.215.1).
    invalidate()
    for title in removed_titles().exclude(poster_url__startswith=_saved_prefix()):
        use_saved_poster(title)
    return stats


def _saved_prefix():
    from django.conf import settings

    return f"{settings.MEDIA_URL.rstrip('/')}/{PICTURE_DIR}/"


def removed_titles():
    from .models import Title

    return Title.objects.filter(tmdb_removed_on__isnull=False).order_by("name")


def copy_saved_on(title):
    """The date of the title's saved copy (its details part), or None."""
    from .models import TmdbCopy

    ref = tmdb_ref(title)
    if not ref:
        return None
    row = TmdbCopy.objects.filter(kind=ref[0], tmdb_id=ref[1], part="").only("checked_at").first()
    return timezone.localtime(row.checked_at).date() if row else None


def size_report():
    """{"titles", "parts", "bytes"} of every copy."""
    from django.db.models import Count, Sum

    from .models import TmdbCopy

    totals = TmdbCopy.objects.aggregate(parts=Count("id"), bytes=Sum("size"))
    return {
        "titles": TmdbCopy.objects.filter(part="").count(),
        "parts": totals["parts"] or 0,
        "bytes": totals["bytes"] or 0,
    }


# --- Episodes from elsewhere (a removed title without a copy) -------------


def _tvmaze_episodes(imdb_id):
    """[(season, number, name, runtime)] from TVmaze for the show it lists
    under exactly this IMDb id, or []."""
    from .integrations import tvmaze

    show = tvmaze.lookup_by_imdb(imdb_id)
    if not show or not show.get("id") or ((show.get("externals") or {}).get("imdb") not in (None, imdb_id)):
        return []
    return [
        (ep.get("season"), ep.get("number"), ep.get("name") or "", ep.get("runtime"))
        for ep in tvmaze.get_episodes(show["id"])
        if ep.get("season") and ep.get("number")
    ]


def _tenrai_episodes(mal_id):
    """[(1, number, name, None)] from Tenrai for exactly this MyAnimeList id."""
    from .integrations import tenrai

    episodes, page = [], 1
    while page <= 20:
        try:
            resp = tenrai._get(f"{tenrai.API_BASE}/anime/{mal_id}/episodes", params={"page": page})
            if resp.status_code != 200:
                break
            payload = resp.json()
        except Exception:
            break
        for ep in payload.get("data") or []:
            if ep.get("mal_id"):
                episodes.append((1, ep["mal_id"], ep.get("title") or "", None))
        if not (payload.get("pagination") or {}).get("has_next_page"):
            break
        page += 1
    return episodes


def _anilist_episodes(mal_id):
    """[(1, number, "", None)] for the episode count AniList lists under
    exactly this MyAnimeList id (AniList has no episode names)."""
    import requests

    from .integrations.animelist import ANILIST_URL, USER_AGENT

    query = "query ($id: Int) { Media(idMal: $id, type: ANIME) { idMal episodes } }"
    try:
        resp = requests.post(
            ANILIST_URL, json={"query": query, "variables": {"id": int(mal_id)}},
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=15,
        )
        media = ((resp.json() or {}).get("data") or {}).get("Media") or {} if resp.status_code == 200 else {}
    except Exception:
        return []
    if str(media.get("idMal")) != str(mal_id) or not media.get("episodes"):
        return []
    return [(1, n, "", None) for n in range(1, int(media["episodes"]) + 1)]


def fill_episodes(title, sources=None):
    """A removed show without a copy: its episode list from TVmaze (by its
    IMDb id), else Tenrai, else AniList (by its MyAnimeList id) - only on an
    exact id match, and only episodes Spool doesn't have yet. A one-season
    source (Tenrai, AniList) is used only for a show with one season.
    Returns how many episodes were added."""
    from .models import Episode, MediaType, TitleSeason

    if title.media_type == MediaType.MOVIE or tmdb_ref(title) is None or tmdb_ref(title)[0] != "tv":
        return 0
    ids = title.external_ids or {}
    imdb_id, mal_id = ids.get("imdb"), str(ids.get("mal") or "")
    sources = sources or {"tvmaze": _tvmaze_episodes, "tenrai": _tenrai_episodes, "anilist": _anilist_episodes}
    found, source = [], ""
    if imdb_id and str(imdb_id).startswith("tt"):
        found, source = sources["tvmaze"](imdb_id), Episode.Source.TVMAZE
    if not found and mal_id.isdigit():
        seasons = set(TitleSeason.objects.filter(title=title, season__gt=0).values_list("season", flat=True))
        seasons |= set(Episode.objects.filter(title=title, season__gt=0).values_list("season", flat=True))
        if seasons <= {1}:
            found, source = sources["tenrai"](mal_id), Episode.Source.TENRAI
            if not found:
                found, source = sources["anilist"](mal_id), Episode.Source.ANILIST
    have = set(Episode.objects.filter(title=title).values_list("season", "episode"))
    new = [
        Episode(title=title, season=s, episode=n, name=(name or "")[:255],
                runtime_minutes=runtime if isinstance(runtime, int) and 0 < runtime < 1000 else None, source=source)
        for s, n, name, runtime in found
        if isinstance(s, int) and isinstance(n, int) and (s, n) not in have
    ]
    Episode.objects.bulk_create(new, ignore_conflicts=True)
    if new:
        forget_outlines(title)
    return len(new)


def forget_outlines(title):
    """Drops the cached season outlines of a removed title, so episodes
    added to it show at once."""
    from .integrations import tmdb
    from .models import Episode, TitleSeason

    ref = tmdb_ref(title)
    if not ref:
        return
    seasons = set(TitleSeason.objects.filter(title=title).values_list("season", flat=True))
    seasons |= set(Episode.objects.filter(title=title).values_list("season", flat=True))
    keys = [tmdb._cache_key(f"tv/{ref[1]}/season/{n}", {}) + ":outline" for n in seasons]
    try:
        cache.delete_many(keys)
    except Exception:
        pass
    invalidate()
