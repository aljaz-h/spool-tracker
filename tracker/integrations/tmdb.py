"""TMDB lookups — best-effort, matched by title/year search. Used to
populate Title.poster_url and Title.external_ids["tmdb"] for titles
created via Trakt/Simkl sync or CSV import, none of which carry a TMDB id
of their own, plus (once that id is known) episode/movie runtime and
watch-completion inference - see tracker/completion.py.

Verified against TMDB's current docs (api_key query-param auth still
works alongside the newer v4 bearer-token style, poster_path e.g.
"/xyz.jpg" appends directly onto https://image.tmdb.org/t/p/w500,
/tv/{id} returns number_of_episodes/episode_run_time/a seasons[] array
with per-season episode_count, /movie/{id} returns runtime), but not
against a live account from this environment. Every function here
silently returns None on any failure - no TMDB_API_KEY configured, no
match found, network error - so a lookup failure never blocks whatever
it's attached to.
"""

import contextlib
import contextvars
import datetime
import hashlib
import itertools
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from tracker import search_text

logger = logging.getLogger(__name__)


def _log_failure(exc, message, *args):
    """Logs a failed TMDB request. A 404 (a title TMDB has removed) is one
    short line; anything else keeps its traceback. Never the URL: it carries
    the api_key (the logging filter hides it too, tracker/redact.py)."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status == 404:
        logger.warning(message + ": not found on TMDB (404)", *args)
    elif status is not None:
        logger.warning(message + ": HTTP %s", *args, status, exc_info=True)
    else:
        logger.warning(message + ": %s", *args, type(exc).__name__, exc_info=True)

API_BASE = "https://api.themoviedb.org/3"
IMAGE_BASE = "https://image.tmdb.org/t/p/w500"


def image_url(base, path):
    """A TMDB picture's address: base + path ("/abc.jpg"). 0.215.0: a path
    that is already an address (a picture Spool saved on the server for a
    title TMDB removed, see tmdb_copies.py, or a stored poster URL standing
    in for one) is used as it is."""
    if not path:
        return None
    if path.startswith(("http://", "https://", "/media/", "/static/")):
        return path
    return f"{base}{path}"

# Shared across every _list_request call (list, detail, credits, search,
# ...) so requests to api.themoviedb.org reuse pooled/keep-alive TCP+TLS
# connections instead of paying a fresh handshake per call - bare
# requests.get(...) is a module-level convenience wrapper that opens and
# discards its own Session every time, so this is a real, free win. Safe
# to share across discover()'s own ThreadPoolExecutor workers below:
# no cookies/auth state is ever mutated on it (the api_key is a plain
# per-call query param), and urllib3's connection pool underneath a
# Session is itself thread-safe.
_http_session = requests.Session()

# TMDB has no separate "anime" category - anime shows and anime movies both
# just live in its ordinary tv/movie search, so anime tries both, tv first
# since most tracked anime is episodic. "kind" says which one actually
# matched, since for anime that can differ from our own media_type.
_SEARCH_PATHS = {
    "movie": [("search/movie", "year", "movie")],
    "tv": [("search/tv", "first_air_date_year", "tv")],
    "anime": [("search/tv", "first_air_date_year", "tv"), ("search/movie", "year", "movie")],
}


def _api_key():
    from tracker.instance_config import get_tmdb_api_key

    return get_tmdb_api_key()


def find_match(media_type, name, year):
    """Returns {"id": tmdb_id, "kind": "movie"|"tv", "poster_url": str|None}
    for the best search match, or None if no key is configured or nothing
    matched."""
    api_key = _api_key()
    if not api_key:
        return None
    for path, year_param, kind in _SEARCH_PATHS.get(media_type, []):
        params = {"api_key": api_key, "query": name}
        if year:
            params[year_param] = year
        try:
            resp = requests.get(f"{API_BASE}/{path}", params=params, timeout=10)
            resp.raise_for_status()
        except requests.RequestException as exc:
            _log_failure(exc, "TMDB search failed for %r (%s, %s)", name, media_type, year)
            continue
        results = resp.json().get("results") or []
        if not results:
            continue
        result = results[0]
        poster_path = result.get("poster_path")
        return {
            "id": result.get("id"),
            "kind": kind,
            "poster_url": image_url(IMAGE_BASE, poster_path) if poster_path else None,
        }
    return None


def find_exact_match(media_type, name, year):
    """The TMDB id of the title called exactly `name` (ignoring case and
    surrounding space) that came out in exactly `year`, among the search
    results for the same kind of title (a movie for a movie, a series for a
    show or anime). {"id": int, "kind": "movie"|"tv"} or None: a close but not
    exact match is no match, so nothing wrong is ever filled in. Needs a year.
    Raises requests.RequestException when TMDB cannot be reached."""
    api_key = _api_key()
    if not api_key or not name or not year:
        return None
    wanted = name.strip().casefold()
    for path, year_param, kind in _SEARCH_PATHS.get(media_type, []):
        if media_type == "anime" and kind != "tv":
            continue  # an anime is looked up as a series only
        resp = requests.get(
            f"{API_BASE}/{path}", params={"api_key": api_key, "query": name, year_param: year}, timeout=10
        )
        resp.raise_for_status()  # a failed search raises: it must not read as "no match"
        title_key, date_key = ("title", "release_date") if kind == "movie" else ("name", "first_air_date")
        for result in resp.json().get("results") or []:
            same_name = (result.get(title_key) or "").strip().casefold() == wanted
            same_year = str(result.get(date_key) or "")[:4] == str(year)
            if same_name and same_year and result.get("id"):
                return {"id": result["id"], "kind": kind}
    return None


_FIND_RESULT_KEYS = {
    "movie": [("movie_results", "movie")],
    "tv": [("tv_results", "tv")],
    "anime": [("tv_results", "tv"), ("movie_results", "movie")],
}


def find_by_imdb_id(imdb_id, media_type):
    """TMDB's /find endpoint, looking up by IMDb id instead of a fuzzy
    title/year search - for a source that hands over an IMDb id directly
    (currently Nuvio - see tracker/integrations/nuvio.py) rather than
    just a title. Returns the same {"id", "kind", "poster_url"} shape
    find_match() does, or None if no key is configured or nothing
    matched."""
    api_key = _api_key()
    if not api_key or not imdb_id:
        return None
    try:
        resp = requests.get(
            f"{API_BASE}/find/{imdb_id}",
            params={"api_key": api_key, "external_source": "imdb_id"},
            timeout=10,
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        _log_failure(exc, "TMDB find-by-imdb failed for %r (%s)", imdb_id, media_type)
        return None
    data = resp.json()
    for result_key, kind in _FIND_RESULT_KEYS.get(media_type, []):
        results = data.get(result_key) or []
        if not results:
            continue
        result = results[0]
        poster_path = result.get("poster_path")
        return {
            "id": result.get("id"),
            "kind": kind,
            "poster_url": image_url(IMAGE_BASE, poster_path) if poster_path else None,
        }
    return None


def get_tv_external_ids(tmdb_id):
    """TMDB's /tv/{id}/external_ids - the only way to get a show's TheTVDB
    id (Fanart.tv's TV endpoint is keyed by that instead of tmdb_id, see
    tracker/integrations/fanart.py's own module docstring) and IMDb id
    (needed to resolve a show's TVmaze id, see
    tracker/integrations/tvmaze.py's own module docstring) - both come
    back in this one response, so both integrations share this single
    call rather than each making their own. A separate, additive call
    rather than folding into get_full_details' own append_to_response -
    that function's return shape is already relied on by many callers
    with an extensively-documented contract, and this is only ever
    needed once per title, the first time Fanart/TVmaze data is fetched
    for it. Returns {"tvdb_id": int|None, "imdb_id": str|None} - both
    None if no api key, no tmdb id, TMDB has nothing, or the request
    fails (a movie has no such endpoint at all - this is TV-only, never
    call it for a movie)."""
    empty = {"tvdb_id": None, "imdb_id": None}
    api_key = _api_key()
    if not api_key or not tmdb_id:
        return empty
    try:
        resp = requests.get(
            f"{API_BASE}/tv/{tmdb_id}/external_ids", params={"api_key": api_key}, timeout=10
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        # Not exc_info=True (the rest of this module's own established
        # convention, e.g. find_match/find_by_imdb_id/_list_request above) -
        # api_key travels as a query param on every TMDB call here, and a
        # full traceback echoes the request URL straight into this logger,
        # which is a pre-existing issue across this whole file worth its
        # own cleanup pass; this one new call avoids repeating it.
        status = getattr(getattr(e, "response", None), "status_code", None)
        logger.warning("TMDB external_ids lookup failed for tv:%s (HTTP %s, %s)", tmdb_id, status, type(e).__name__)
        kept = _copy_answer(f"tv/{tmdb_id}/external_ids", {}, "404" if _tmdb_404(e) else "down")
        if kept:
            return {"tvdb_id": kept.get("tvdb_id"), "imdb_id": kept.get("imdb_id")}
        return empty
    try:
        data = resp.json()
    except ValueError:
        return empty
    return {"tvdb_id": data.get("tvdb_id"), "imdb_id": data.get("imdb_id")}


def get_external_ids(kind, tmdb_id):
    """/movie|tv/{id}/external_ids for the IMDb-id fill-in (SPL-55). Unlike
    get_tv_external_ids, a failed lookup is told apart from "TMDB has no
    IMDb id": None means it could not be checked (no key, network, HTTP
    error), a dict (imdb_id may be None) means TMDB answered."""
    api_key = _api_key()
    if not api_key or not tmdb_id or kind not in ("movie", "tv"):
        return None
    try:
        resp = requests.get(f"{API_BASE}/{kind}/{tmdb_id}/external_ids", params={"api_key": api_key}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        status = getattr(getattr(e, "response", None), "status_code", None)  # no traceback: the URL has the key
        logger.warning("TMDB external_ids lookup failed for %s:%s (HTTP %s, %s)", kind, tmdb_id, status, type(e).__name__)
        return None
    return {"tvdb_id": data.get("tvdb_id"), "imdb_id": data.get("imdb_id")}


def get_movie_details(tmdb_id):
    """Returns {"runtime": int|None} or None on failure. Routed through
    _list_request (same 6h cache as every other TMDB lookup here) since
    completion.py's own runtime backfill already self-limits to once per
    title (see update_movie_runtime's title.runtime_minutes guard), but
    this is also called from title_detail's episode panel context on
    every page view of a show - see get_tv_details below. data.get("id")
    is None on failure the same way get_full_details checks it - a real
    TMDB movie/tv object always carries its own id, unlike _list_request's
    {"results": [], "total_pages": 0} fallback."""
    data = _list_request(f"movie/{tmdb_id}")
    if not data or data.get("id") is None:
        return None
    return {"runtime": data.get("runtime")}


def get_tv_details(tmdb_id, api_key=None):
    """Returns {"number_of_episodes": int|None, "episode_run_time": int|None,
    "seasons": [{"season_number": int, "episode_count": int, "vote_average": float|None,
    "poster_url": str|None, "air_date": "YYYY-MM-DD"|None}, ...], "status": str|None (TMDB's
    "Returning Series", "Ended", "Canceled"...), "last_episode_to_air": {"season", "episode"}|None}
    or None on failure. episode_run_time is
    TMDB's show-level typical duration (first value of its episode_run_time
    array, when present) - not a precise per-episode figure, which would
    need one API call per episode and isn't worth it just for a watch-time
    estimate. Each season's own vote_average is TMDB's rating for that
    season's own page (voted on directly, not a mean of its episodes' own
    ratings) - cheap per-season rating data from this one call, vs. the
    per-episode average get_season_details' episodes would need a whole
    extra call per season to compute. poster_url is that season's own
    (often different from the show's own poster_path on details) - the
    season picker's card grid uses this directly rather than needing its
    own per-season endpoint call. Routed through _list_request (same 6h
    cache as every other TMDB lookup here) - this is called on every page
    view of a show's detail/episode-browser page (see views._episode_panel_
    context), previously an uncached request per view.

    api_key: see _list_request's own docstring - a caller firing several
    of these from worker threads at once (selectors.continue_watching)
    must resolve it once and pass it through, same reason discover()'s
    own parallel page fetches do, so worker threads never hit
    InstanceConfig.load() concurrently/independently."""
    return _shape_tv_details(_list_request(f"tv/{tmdb_id}", api_key=api_key))


def cached_tv_details_many(tmdb_ids):
    """{tmdb_id: get_tv_details(tmdb_id)} for the shows whose TMDB answer is
    already cached, read in one cache round trip (the Home page's Continue
    watching row reads one per show in progress - over a hundred for a big
    history). Shows not in the cache are left out, for get_tv_details."""
    from django.core.cache import cache

    keys = {_cache_key(f"tv/{tmdb_id}", {}): tmdb_id for tmdb_id in tmdb_ids}
    if not keys:
        return {}
    try:
        found = cache.get_many(list(keys))
    except Exception:
        logger.debug("TMDB tv details cache read failed", exc_info=True)
        return {}
    out = {}
    for key, data in found.items():
        shaped = _shape_tv_details(data)
        if shaped is not None:
            out[keys[key]] = shaped
    return out


def _shape_tv_details(data):
    if not data or data.get("id") is None:
        return None
    episode_run_times = data.get("episode_run_time") or []
    last = data.get("last_episode_to_air") or {}
    return {
        "status": data.get("status"),
        "last_episode_to_air": (
            {"season": last["season_number"], "episode": last["episode_number"]}
            if last.get("season_number") is not None and last.get("episode_number") is not None
            else None
        ),
        "number_of_episodes": data.get("number_of_episodes"),
        "episode_run_time": episode_run_times[0] if episode_run_times else None,
        "seasons": [
            {
                "season_number": s.get("season_number"),
                "episode_count": s.get("episode_count"),
                "vote_average": s.get("vote_average"),
                "poster_url": image_url(IMAGE_BASE, s['poster_path']) if s.get("poster_path") else None,
                "air_date": s.get("air_date") or None,
            }
            for s in (data.get("seasons") or [])
        ],
    }


# --- Discovery (Movies & TV / Anime "browse new things" pages) ----------
#
# Trending/Popular/Upcoming/Top Rated are all implemented via
# /discover/{movie|tv} with a category-specific sort/date preset, rather
# than TMDB's separate dedicated endpoints (/trending/..., /movie/popular,
# etc). That sacrifices TMDB's own proprietary "trending" scoring
# algorithm in favor of "recent + high popularity", but the payoff is that
# every category composes with the filter panel (genre/year/runtime/
# rating/language) for free, since they're all the same endpoint - the
# dedicated endpoints don't accept those filter params at all, so a
# faithful "Trending, filtered by Horror" wouldn't otherwise be possible.

ANIMATION_GENRE_ID = 16  # stable TMDB genre id, same for movie and tv

# TMDB's own "adult" flag is not a reliable content filter on its own -
# verified against the live API: well-known explicit hentai titles
# ("Overflow", "Adam's Sweet Agony", "Souryo to Majiwaru Shikiyoku no
# Yoru ni...") all come back adult=false, genre_ids indistinguishable
# from ordinary anime (just [16], same as everything else). Each of
# those three is only actually tagged by a *different* one of the
# keywords below (hentai/erotic/ecchi respectively - checked each
# title's own /keywords endpoint directly, not guessed), which is why
# this list has to be this broad rather than just "hentai" alone.
# "ecchi" (195669) is included deliberately even though it also tags
# some mainstream, not-actually-explicit fan-service anime (High School
# DxD, Mushoku Tensei) - for a content-safety filter, a false positive
# (hiding a legitimate show) is a far smaller problem than a false
# negative (showing porn to someone who asked not to see it), so this
# errs toward over-filtering. Still not exhaustive - some explicit
# titles on TMDB carry no matching keyword at all, a genuine gap in
# TMDB's own community-maintained data that server-side filtering can't
# fully close - but it materially cuts down what surfaces while browsing.
_UNSAFE_KEYWORD_IDS = "198385|195669|360629|284535|161919|315444|325693|256466|356759|378118"
# hentai, ecchi, adult, adult video, adult animation, adult cartoon, erotica, erotic, porn, 18+

# TMDB's US movie certification order, for the discover filter panel's
# rating dropdown and the detail page's own certification badge -
# TV shows use their own per-network rating strings (TV-Y, TV-14, TV-MA,
# ...) that don't share this scale, and /discover/tv has no certification
# filter param at all (a TMDB API gap, not something this app can work
# around) - the certification badge still renders for TV (fetched
# straight off the title, not through discover), only the *filter*
# is movie-only.
MOVIE_CERTIFICATIONS = ["G", "PG", "PG-13", "R", "NC-17"]

# TMDB's own /discover/tv with_status codes (verified live: applying one to
# /discover/movie is silently ignored, total_results unchanged) - the mirror
# image of MOVIE_CERTIFICATIONS above, just flipped to TV since /discover/movie
# has no status-filter equivalent at all.
TV_STATUSES = {
    "Returning Series": 0,
    "Planned": 1,
    "In Production": 2,
    "Ended": 3,
    "Canceled": 4,
    "Pilot": 5,
}

# TMDB's with_watch_monetization_types values, grouped into the two choices
# that are actually meaningful to offer here. AVAILABILITY_WATCH_REGION is
# only the *fallback* now - discover()'s own region param (Profile.
# preferred_region) takes priority whenever a profile is available; this
# constant just covers the no-profile/no-preference case, same as
# certification_country's own hardcoded "US" above.
# "streaming" = watchable right now without paying per-title (subscription/
# free/ad-supported); "digital" widens that to anything with a digital
# release at all, rent/buy included. Verified live against the real API
# that both meaningfully shrink result counts for movies and TV alike.
AVAILABILITY_WATCH_REGION = "US"
AVAILABILITY_CHOICES = {
    "streaming": "flatrate|free|ads",
    "digital": "flatrate|free|ads|rent|buy",
}

_CACHE_TTL = 6 * 3600  # trending/popular lists don't need to be fresher than this
_FAILURE_TTL = 60  # failed upstream call: short, so recovery is noticed fast
_LOCK_TTL = 15  # a crashed holder can't block a key longer than this
_LOCK_WAIT = 3  # how long a losing worker waits for the winner's result

# First match wins; unmatched paths use _CACHE_TTL. tv/{id} and season
# endpoints are deliberately absent - airing shows change.
_TTL_RULES = [
    (re.compile(r"^search/"), 15 * 60),
    (re.compile(r"watch/providers"), 12 * 3600),
    (re.compile(r"^genre/"), 7 * 86400),
    (re.compile(r"^(movie|tv)/\d+/(credits|recommendations|videos|images)$"), 24 * 3600),
    (re.compile(r"^(person|collection)/\d+"), 24 * 3600),
    (re.compile(r"^movie/\d+$"), 24 * 3600),
]

# TMDB returns 20 results per page - too little to fill a wide grid (barely
# 2 rows at desktop widths). discover() merges this many consecutive TMDB
# pages into one logical "page" instead (3 * 20 = 60, which fills roughly 6
# rows at typical desktop column counts). Each underlying TMDB page is still
# cached/requested individually, so this doesn't change caching behavior.
RESULTS_PAGE_SIZE = 3
TMDB_PAGE_LENGTH = 20  # results TMDB itself returns per page


def _cache_key(path, params):
    normalized = json.dumps(params, sort_keys=True)
    return "tmdb:" + hashlib.sha1(f"{path}:{normalized}".encode()).hexdigest()


def _ttl_for(path):
    """Cache lifetime by endpoint. Anything that can still change for a
    show/movie that hasn't finished (tv details, season/episode lists,
    lists, discover) stays at the 6h default - the content type isn't known
    here, so only endpoints that barely change get longer."""
    for pattern, ttl in _TTL_RULES:
        if pattern.search(path):
            return ttl
    return _CACHE_TTL


# Cache-only mode (cache_only() below): while it is active, a request whose
# result isn't cached returns the same "nothing came back" value a failed
# request does, without touching the network, and records the path. The
# Dashboard renders inside it so a cold TMDB cache never holds the page up;
# it then loads the full version of whatever missed afterwards.
_CACHE_ONLY = contextvars.ContextVar("tmdb_cache_only", default=None)


@contextlib.contextmanager
def cache_only():
    """with tmdb.cache_only() as misses: ... - inside, TMDB calls answer from
    the cache or not at all; misses is the list of paths that weren't
    cached. Thread pools must run their jobs with contextvars.copy_context()
    for the mode to reach worker threads."""
    misses = []
    token = _CACHE_ONLY.set(misses)
    try:
        yield misses
    finally:
        _CACHE_ONLY.reset(token)


_NOT_FOUND = contextvars.ContextVar("tmdb_not_found", default=None)


@contextlib.contextmanager
def track_not_found():
    """with tmdb.track_not_found() as gone: ... - gone lists the paths TMDB
    answered 404 for inside the block (also from the short failure cache),
    so a caller can tell "TMDB no longer has this title" from "TMDB could
    not be reached" (title_details)."""
    gone = []
    token = _NOT_FOUND.set(gone)
    try:
        yield gone
    finally:
        _NOT_FOUND.reset(token)


def _note_not_found(path):
    gone = _NOT_FOUND.get()
    if gone is not None:
        gone.append(path)


# 0.215.0 (tmdb_copies.py): when TMDB has nothing for a tracked title -
# a 404, an outage, or nothing cached in cache-only mode - the answer comes
# from Spool's saved copy instead, so every page, badge and statistic keeps
# working without its own special case. real_answers() turns that off for
# the code that must see what TMDB itself says (making and refreshing
# copies, noticing a removal, looking again).
_REAL_ONLY = contextvars.ContextVar("tmdb_real_only", default=False)


@contextlib.contextmanager
def real_answers():
    token = _REAL_ONLY.set(True)
    try:
        yield
    finally:
        _REAL_ONLY.reset(token)


def _tmdb_404(exc):
    """True only for TMDB's own 404 ("The resource you requested could not
    be found", status_code 34), not a proxy's or a gateway's error page."""
    response = getattr(exc, "response", None)
    if getattr(response, "status_code", None) != 404:
        return False
    try:
        return (response.json() or {}).get("status_code") == 34
    except ValueError:
        return False


def _copy_answer(path, params, reason):
    """The saved copy's answer for a TMDB path, or None. reason: "404"
    (TMDB said the title is gone) or "down" (no answer and nothing
    cached). Never raises: a copy that can't be read is no copy."""
    if _REAL_ONLY.get():
        return None
    try:
        from tracker import tmdb_copies

        return tmdb_copies.answer(path, params or {}, reason)
    except Exception:
        logger.warning("TMDB copy lookup failed for %s", path, exc_info=True)
        return None


def _source_answer(path):
    """other_sources.answer, never raising: a list that can't be read is no list."""
    try:
        from tracker import other_sources

        return other_sources.answer(path)
    except Exception:
        logger.warning("Other episode list lookup failed for %s", path, exc_info=True)
        return None


def _list_request(path, params=None, api_key=None, ttl=None):
    """ttl overrides the per-endpoint default from _ttl_for(). api_key lets a caller resolve it once and pass it through, rather
    than each call hitting _api_key()'s own InstanceConfig.load() DB read -
    discover()'s parallel page fetches (below) rely on this so their worker
    threads never touch the DB independently/concurrently, only the
    already-pooled cache/HTTP clients."""
    from django.core.cache import cache

    # 0.215.2 (other_sources.py): a show TMDB doesn't have, answered from
    # another episode list first - even with no TMDB key, and without
    # asking TMDB. Not for real_answers(), which wants TMDB's own word.
    if not _REAL_ONLY.get():
        sourced = _source_answer(path)
        if sourced is not None:
            return sourced
    api_key = api_key if api_key is not None else _api_key()
    if not api_key:
        return {"results": [], "total_pages": 0}
    params = params or {}
    key = _cache_key(path, params)
    fail_key, lock_key = key + ":fail", key + ":lock"
    empty = {"results": [], "total_pages": 0}

    # A down/unreachable cache backend should degrade to "no caching" for
    # this request, not fail the whole discovery page - same reasoning as
    # the Celery broker timeout fix elsewhere in this project. One failure
    # turns the cache off for the rest of this call, so a dead Redis costs
    # its connect timeout once, not once per get/add/set below.
    cache_ok = True
    try:
        cached = cache.get(key)
        if cached is None:
            failed = cache.get(fail_key)
            if failed:
                if failed == 404:
                    _note_not_found(path)
                return _copy_answer(path, params, "404" if failed == 404 else "down") or empty
    except Exception:
        logger.warning("TMDB result cache read failed, continuing without cache", exc_info=True)
        cached, cache_ok = None, False
    if cached is not None:
        return cached
    misses = _CACHE_ONLY.get()
    if misses is not None:
        # A removed title's copy is the answer, not a miss to load later.
        kept = _copy_answer(path, params, "cache_only")
        if kept is not None:
            return kept
        misses.append(path)
        return empty

    # Request coalescing: gunicorn runs several workers/threads, so a cold
    # key would otherwise be fetched by all of them at once. Whoever wins
    # the add() fetches; the rest poll briefly for its result and only
    # fall through to their own fetch if it never shows up.
    holds_lock = False
    if cache_ok:
        try:
            holds_lock = cache.add(lock_key, 1, _LOCK_TTL)
            if not holds_lock:
                deadline = time.monotonic() + _LOCK_WAIT
                while time.monotonic() < deadline:
                    time.sleep(0.1)
                    cached = cache.get(key)
                    if cached is not None:
                        return cached
                    failed = cache.get(fail_key)
                    if failed:
                        if failed == 404:
                            _note_not_found(path)
                        return _copy_answer(path, params, "404" if failed == 404 else "down") or empty
        except Exception:
            logger.warning("TMDB request lock failed, continuing without coalescing", exc_info=True)
            cache_ok = False

    # DEBUG only (invisible under normal production logging) - a live-call
    # timing trail for diagnosing future regressions without needing to
    # reach for django-silk first.
    start = time.monotonic()
    try:
        try:
            resp = _http_session.get(f"{API_BASE}/{path}", params={"api_key": api_key, **params}, timeout=10)
            resp.raise_for_status()
        except requests.RequestException as exc:
            _log_failure(exc, "TMDB list request failed for %s", path)
            # Only TMDB's own 404 means "gone"; anything else (a proxy's
            # 404 page, an outage, a timeout, a bad key, a rate limit) is
            # "could not be reached".
            gone = _tmdb_404(exc)
            if gone:
                _note_not_found(path)
            # Negative cache: during an outage every request would
            # otherwise retry (and wait out the timeout) on its own.
            if cache_ok:
                try:
                    cache.set(fail_key, 404 if gone else 1, _FAILURE_TTL)
                except Exception:
                    logger.warning("TMDB result cache write failed, continuing without cache", exc_info=True)
            return _copy_answer(path, params, "404" if gone else "down") or empty
        logger.debug("TMDB GET %s took %.0fms", path, (time.monotonic() - start) * 1000)
        data = resp.json()

        if cache_ok:
            try:
                cache.set(key, data, ttl if ttl is not None else _ttl_for(path))
            except Exception:
                logger.warning("TMDB result cache write failed, continuing without cache", exc_info=True)
        return data
    finally:
        if holds_lock:
            try:
                cache.delete(lock_key)
            except Exception:
                pass


def test_api_key(api_key):
    """Settings' "Test connection" button - TMDB's own dedicated key-check
    endpoint, unlike Trakt/Simkl's test_credentials() this is a full check
    (TMDB has just the one secret, no separate id/secret pair). Raises
    requests.RequestException on failure; returns the endpoint's own
    "success" flag on a 200 rather than assuming 200 always means valid."""
    resp = requests.get(f"{API_BASE}/authentication", params={"api_key": api_key}, timeout=10)
    resp.raise_for_status()
    return bool(resp.json().get("success"))


def _normalize_result(item, media_type):
    is_movie = media_type == "movie"
    title = item.get("title") if is_movie else item.get("name")
    date = item.get("release_date") if is_movie else item.get("first_air_date")
    poster_path = item.get("poster_path")
    return {
        "tmdb_id": item.get("id"),
        "media_type": media_type,
        # Same signal discover()'s own anime filter uses (Animation genre +
        # Japanese origin), just read off the fields a list/search result
        # already carries (genre_ids, original_language) instead of the
        # with_genres/with_origin_country params a /discover call takes -
        # search/multi has no anime-specific endpoint to ask instead.
        "is_anime": ANIMATION_GENRE_ID in (item.get("genre_ids") or []) and item.get("original_language") == "ja",
        # Raw TMDB genre ids, not names - a list/search/discover result
        # carries no genre *names* at all, only ids (with_genres is an
        # id-based filter too), so resolving them to names is left to
        # whichever caller already has (or can cheaply fetch) a
        # genre/{media_type}/list catalog for the current page - see
        # views.discover's own genre_names stamping.
        "genre_ids": item.get("genre_ids") or [],
        "name": title or "Untitled",
        "year": date[:4] if date else None,
        # The raw date, for a movie that isn't out yet (tracker_extras.not_out_yet).
        "release_date": date or None,
        "poster_url": image_url(IMAGE_BASE, poster_path) if poster_path else None,
        "backdrop_url": image_url(BACKDROP_BASE, item['backdrop_path']) if item.get("backdrop_path") else None,
        "vote_average": item.get("vote_average"),
        # Only read by search()'s re-ranking (search_text.match_tier ties
        # break on popularity; zero-vote entries sink).
        "vote_count": item.get("vote_count") or 0,
        "popularity": item.get("popularity") or 0,
        "overview": item.get("overview", ""),
    }


_YEAR_RE = re.compile(r"^(.*\S)\s+((?:19|20)\d{2})$")

_spell = None


def _get_spellchecker():
    global _spell
    if _spell is None:
        from spellchecker import SpellChecker

        _spell = SpellChecker()
    return _spell


def _autocorrected_query(text):
    """Best-effort spelling fix, one word at a time - TMDB's own search has
    none (confirmed against the live API: a single typo like "avangers" or
    "interstellr" returns zero results or, worse, a single irrelevant
    literal match, never the intended title). Any word the dictionary
    doesn't recognize (proper nouns, foreign titles - "Sakamoto", "Silo")
    is left exactly as typed rather than forced into an unrelated
    dictionary word - correction() returns None for those, not a guess.
    Returns None (not the unchanged text) when nothing would actually
    change, so search() can skip a redundant second TMDB call for a query
    that was already spelled fine."""
    words = text.split()
    if not words:
        return None
    try:
        spell = _get_spellchecker()
        corrected = " ".join(spell.correction(w) or w for w in words)
    except Exception:
        logger.warning("Spellchecker unavailable, skipping autocorrect", exc_info=True)
        return None
    return corrected if corrected.lower() != text.lower() else None


# search() fires at most this many query spellings (the typed text counts as
# one, a spelling correction as another) at TMDB.
MAX_QUERY_VARIANTS = 4

_HYPHENS = re.compile(r"[-\u2010-\u2015]+")


def _dedupe_variants(candidates):
    seen, out = set(), []
    for candidate in candidates:
        candidate = " ".join(candidate.split())
        key = candidate.casefold()
        if candidate and key not in seen:
            seen.add(key)
            out.append(candidate)
    return out


def _query_variants(text):
    """The other ways a person might have written the same title, so a
    search finds it however TMDB happens to have it spelled ("spider man",
    "spider-man" and "spiderman" are one title; so are "fast & furious" and
    "fast and furious", "pokemon" and "pokémon"). At most MAX_QUERY_VARIANTS,
    deduplicated, as typed first, then: hyphens read as spaces, words joined
    by hyphens, spaces removed, accents/punctuation stripped, and "&" <->
    "and". Pure string work - no network, no dictionary."""
    typed = " ".join(text.split())
    if not typed:
        return []
    spaced = " ".join(_HYPHENS.sub(" ", typed).split())
    words = spaced.split()
    plain = len(words) > 1 and all(w.isalnum() for w in words)
    candidates = [typed, spaced]
    if plain:
        candidates += ["-".join(words), "".join(words)]
    candidates.append(search_text.normalize(typed))
    # `typed` has single spaces only (collapsed above), so plain string and
    # word handling does what a regex would - without a regex run over
    # user input (CodeQL: polynomial regular expression on uncontrolled data).
    candidates.append(typed.replace(" & ", " and "))
    parts = typed.split(" ")
    candidates.append(
        " ".join("&" if 0 < i < len(parts) - 1 and w.lower() == "and" else w for i, w in enumerate(parts))
    )
    return _dedupe_variants(candidates)[:MAX_QUERY_VARIANTS]


def _split_query_year(query):
    """Pulls a trailing 4-digit year off a query like "avengers 2012" - a
    same-named movie and show (or a franchise's several entries) need a
    year to disambiguate, the way most sites let you. /search/multi has no
    year param at all, so search() only uses this to run an *additional*
    year-qualified lookup via /search/movie and /search/tv (which do have
    one) alongside the plain full-text search, never in place of it - a
    title that's genuinely just a number, like "Blade Runner 2049" or
    "1917", still gets found via the unmodified full-text query either
    way."""
    m = _YEAR_RE.match(query.strip())
    if not m:
        return query, None
    return m.group(1), int(m.group(2))


def _merge_normalized(results, seen, raw_items, media_type):
    """media_type=None pulls each item's own "media_type" field (a
    /search/multi response, where it varies per item) - otherwise every
    item is normalized under the given fixed type (a /search/movie or
    /search/tv response, which has no such field of its own)."""
    for item in raw_items:
        item_media_type = media_type or item.get("media_type")
        normalized = _normalize_result(item, item_media_type)
        key = (normalized["tmdb_id"], normalized["media_type"])
        if key not in seen:
            seen.add(key)
            results.append(normalized)


def rank_results(results, queries, primary=None):
    """Best answer first: exact normalised title match, then title starts
    with the query, then every query word present (search_text.match_tier,
    judged against every spelling in `queries`), then TMDB popularity.
    `primary` is the query exactly as typed: a title that matches *that*
    exactly outranks one that only matches a variant or the year-stripped
    text ("Blade Runner 2049" over "Blade Runner" for a search for
    "Blade Runner 2049"). Entries nobody has voted on sink to the bottom,
    whatever they match. Stable, so ties keep TMDB's own order."""

    def key(r):
        tier = search_text.match_tier(queries, r["name"])
        if primary and search_text.match_tier([primary], r["name"]) == search_text.EXACT:
            tier = -1
        return (not r.get("vote_count"), tier, -(r.get("popularity") or 0))

    return sorted(results, key=key)


def search(query, page=1, autocorrect=True):
    """The navbar search box's TMDB half - /search/multi covers movies and
    TV in one call (a search box has no natural "which section" context
    the way Discover's per-page tabs do), person results dropped since
    this only ever backs a title-cards grid. Normalized to the exact
    shape discover() returns, so results render with the same
    discover_tile.html card. Unlike discover(), only TMDB's own first
    page (up to 20 results) is fetched - a search box doesn't need
    discover()'s multi-page merge, and callers wanting more can pass a
    higher page number themselves.

    Layers extra lookups on top of the baseline full-text search, each
    only firing when it'd actually add something: a year-qualified retry
    via /search/movie + /search/tv when the query ends in a year
    (_split_query_year - /search/multi has no year param at all to give
    this to directly), and a spelling-corrected retry when autocorrection
    actually changed a word (_autocorrected_query). Each merges new
    candidates in behind the baseline results rather than replacing them -
    the baseline already covers everything TMDB's own multi-search gets
    right, including a title that's genuinely just a number ("Blade
    Runner 2049", "1917"), which _split_query_year would otherwise
    misparse as a year qualifier and strip. When a year was given,
    exact-year matches are stably sorted to the front afterward - "the
    one with that exact release year" - without discarding the rest if
    the year turns out to be wrong.

    Every call this can fire - the baseline /search/multi, a year-
    qualified /search/movie + /search/tv pair per variant, a spelling-
    corrected /search/multi retry - is independent of every other (none
    needs another's result), so all of them are issued from one shared
    worker pool instead of one after another, same ThreadPoolExecutor-
    per-call pattern discover()'s own parallel page fetches use. On a
    cold cache, up to 4 of these could stack up serially before this
    fix (a query with both a year and an autocorrection) - confirmed
    via Silk profiling, ~2.5s outside the DB for one real /search/
    request. api_key resolved once up front for the same reason
    discover() does - each call independently hitting InstanceConfig's
    own DB read from its own worker thread risks concurrent-SQLite-
    access errors. Fetches happen in parallel; the merge below still
    runs in the exact same fixed order the old sequential code used, so
    results come out identical regardless of which call finishes first.

    Also tries the other spellings of the title (_query_variants - hyphen,
    no space, no accent, "&" vs "and"), ranks the merged results
    (rank_results), and reports "corrected_query" when the spelling
    correction produced the top hit. autocorrect=False skips the spelling
    correction (the "Search instead for" link)."""
    text, year = _split_query_year(query)
    corrected_text = _autocorrected_query(text) if autocorrect else None
    # The typed text first, a spelling correction second, then the other
    # spellings of the typed text - capped, so a search never costs more
    # than MAX_QUERY_VARIANTS distinct queries (each still cached, locked
    # and negative-cached by _list_request like any other call).
    text_variants = _dedupe_variants(
        [text, *([corrected_text] if corrected_text else []), *_query_variants(text)[1:]]
    )[:MAX_QUERY_VARIANTS]
    api_key = _api_key()

    # include_adult=false is already TMDB's own default for every one of
    # these endpoints - passed explicitly anyway so that's never silently
    # dependent on TMDB not changing it. Unlike discover(), there's no
    # without_keywords equivalent available on /search/* at all, so this
    # is weaker protection than the browse pages get (see _UNSAFE_KEYWORD_IDS).
    jobs = [("baseline", "search/multi", {"query": query, "page": page, "include_adult": "false"}, text)]
    for variant in text_variants:
        if year:
            jobs.append(("movie", "search/movie", {"query": variant, "year": year, "page": page, "include_adult": "false"}, variant))
            jobs.append(
                ("tv", "search/tv", {"query": variant, "first_air_date_year": year, "page": page, "include_adult": "false"}, variant)
            )
        elif variant != query:
            # No year: the as-typed variant equals query, already
            # covered by the baseline /search/multi job above - every
            # other variant needs its own extra lookup.
            jobs.append(("multi", "search/multi", {"query": variant, "page": page, "include_adult": "false"}, variant))

    job_results = [None] * len(jobs)
    with ThreadPoolExecutor(max_workers=len(jobs)) as executor:
        future_to_index = {
            executor.submit(_list_request, path, params, api_key): i for i, (_kind, path, params, _v) in enumerate(jobs)
        }
        for future, index in future_to_index.items():
            job_results[index] = future.result()

    data = job_results[0]
    results = [
        {**_normalize_result(item, item["media_type"]), "_variant": text}
        for item in (data.get("results") or [])
        if item.get("media_type") in ("movie", "tv")
    ]
    seen = {(r["tmdb_id"], r["media_type"]) for r in results}

    for (kind, _path, _params, variant), result in zip(jobs[1:], job_results[1:]):
        before = len(results)
        if kind == "movie":
            _merge_normalized(results, seen, result.get("results") or [], "movie")
        elif kind == "tv":
            _merge_normalized(results, seen, result.get("results") or [], "tv")
        else:  # "multi" - another spelling of the query, no year
            _merge_normalized(
                results,
                seen,
                (item for item in (result.get("results") or []) if item.get("media_type") in ("movie", "tv")),
                None,
            )
        for r in results[before:]:
            r["_variant"] = variant

    results = rank_results(results, [text, *text_variants], primary=query)
    if year:
        results.sort(key=lambda r: r["year"] != str(year))

    # Only worth telling the person when the spelling correction is what
    # actually produced the top hit ("Showing results for avengers").
    corrected_query = None
    if corrected_text and results and results[0]["_variant"] == corrected_text:
        corrected_query = f"{corrected_text} {year}" if year else corrected_text
    for r in results:
        r.pop("_variant", None)
    return {
        "results": results,
        "total_pages": data.get("total_pages") or 0,
        "corrected_query": corrected_query,
    }


def genres(media_type, api_key=None):
    """[{"id": 16, "name": "Animation"}, ...] - populates the filter
    panel's genre picker (TMDB's with_genres param takes ids, not names).
    api_key - see get_credits' own docstring."""
    data = _list_request(f"genre/{media_type}/list", api_key=api_key)
    return data.get("genres") or []


_ANIME_SEASONS = ((1, "Winter"), (4, "Spring"), (7, "Summer"), (10, "Fall"))


def next_anime_season(today=None):
    """("Winter 2027", first day, last day): the anime season after the one
    `today` falls in - Winter is January to March, Spring April to June,
    Summer July to September, Fall October to December."""
    import datetime

    today = today or datetime.date.today()
    index = (today.month - 1) // 3 + 1
    year = today.year + index // 4
    month, name = _ANIME_SEASONS[index % 4]
    start = datetime.date(year, month, 1)
    end = datetime.date(year + (month + 3) // 13, (month + 2) % 12 + 1, 1) - datetime.timedelta(days=1)
    return f"{name} {year}", start, end


def discover(media_type, category="popular", page=1, genre_ids=None, year_from=None, year_to=None,
             runtime_from=None, runtime_to=None, rating_from=None, rating_to=None,
             original_language=None, origin_country=None, with_companies=None, certification=None,
             status=None, availability=None, watch_providers=None, region=None, page_size=RESULTS_PAGE_SIZE,
             item_count=None, air_days=0, api_key=None, sort=None):
    """Returns {"results": [...normalized, up to page_size*20...], "page": int,
    "total_pages": int}. category picks a sort/date preset (see module docstring);
    every other param is an optional filter layered on top of that preset, all of
    them straight from TMDB's own documented /discover parameter set.

    watch_providers (a list of TMDB provider ids) requires watch_region
    alongside it, same as availability below - region falls back to
    AVAILABILITY_WATCH_REGION when not given, so an old call site that
    never passes a profile's region still behaves exactly as before.

    api_key - see get_credits' own docstring; lets a caller (e.g.
    selectors.recommended_for_you, calling this from one of its own
    worker threads) resolve it once and pass it through instead of this
    call's own DB read.

    page_size overrides RESULTS_PAGE_SIZE per call - views.discover raises it
    when the Display filter is hiding watched/watchlisted titles, since a
    profile that's watched most of what's popular can otherwise filter a
    normal 60-item batch down to a handful of visible tiles or fewer; a
    bigger raw pool makes that far less likely without touching pagination
    math (still a plain, reversible page-number multiple, just a bigger
    one).

    item_count, when given, replaces page_size: a logical page is exactly that
    many consecutive results (page N = results (N-1)*item_count onward of
    TMDB's own 20-per-page sequence), which is how the Movies/TV/Anime grid
    gets its 35 per page (7 columns x 5 rows) - 35 isn't a whole number of
    TMDB pages, so the window can start part-way into one. total_pages is
    then counted in item_count-sized pages.

    category "airing" (TV/Anime) lists shows with an episode airing from
    air_days ago through today - 0 for "Airing today", 7 for "Airing now".

    include_adult/without_keywords are always applied, not opt-in filters -
    see _UNSAFE_KEYWORD_IDS for why (TMDB's own adult flag alone isn't
    reliable for this)."""
    date_field = "primary_release_date" if media_type == "movie" else "first_air_date"
    params = {"sort_by": "popularity.desc", "include_adult": "false", "without_keywords": _UNSAFE_KEYWORD_IDS}
    if category == "airing" and media_type == "tv":
        import datetime

        today = datetime.date.today()
        params["air_date.gte"] = (today - datetime.timedelta(days=air_days)).isoformat()
        params["air_date.lte"] = today.isoformat()

    if category == "top_rated":
        params["sort_by"] = "vote_average.desc"
        params["vote_count.gte"] = 200  # otherwise a single 10/10 vote from one person tops the list

    # gte/lte are built from candidate dates rather than assigned directly,
    # since "upcoming"'s gte=today preset and a user's year_from filter (the
    # range slider always submits a value, even at its untouched default)
    # must combine rather than one silently clobbering the other - gte takes
    # the latest/strictest candidate, lte the earliest/strictest one.
    gte_candidates = []
    lte_candidates = []
    if category == "upcoming":
        import datetime

        params["sort_by"] = f"{date_field}.asc"
        gte_candidates.append(datetime.date.today().isoformat())
    if category == "next_season":
        # Anime premiering next season (Discover's "Winter 2027" tab, mockup 06).
        _label, season_start, season_end = next_anime_season()
        gte_candidates.append(season_start.isoformat())
        lte_candidates.append(season_end.isoformat())
    # "trending" and "popular" both use the popularity.desc default above -
    # see the module docstring for why they're not more differentiated here.

    # sort (the page's Sort select) replaces the category's own order:
    # "rating" needs the same vote floor as Top rated, "newest" stops at today
    # so unreleased titles don't lead (except on Upcoming, which is the future).
    if sort == "rating":
        params["sort_by"] = "vote_average.desc"
        params["vote_count.gte"] = 200
    elif sort == "newest":
        import datetime

        params["sort_by"] = f"{date_field}.desc"
        if category != "upcoming":
            lte_candidates.append(datetime.date.today().isoformat())
    elif sort == "name":
        params["sort_by"] = "title.asc" if media_type == "movie" else "name.asc"

    if genre_ids:
        params["with_genres"] = ",".join(str(g) for g in genre_ids)
    if year_from:
        gte_candidates.append(f"{year_from}-01-01")
    if year_to:
        lte_candidates.append(f"{year_to}-12-31")
    if gte_candidates:
        params[f"{date_field}.gte"] = max(gte_candidates)
    if lte_candidates:
        params[f"{date_field}.lte"] = min(lte_candidates)
    if runtime_from:
        params["with_runtime.gte"] = runtime_from
    if runtime_to:
        params["with_runtime.lte"] = runtime_to
    if rating_from:
        params["vote_average.gte"] = rating_from
    if rating_to:
        params["vote_average.lte"] = rating_to
    if original_language:
        params["with_original_language"] = original_language
    if origin_country:
        params["with_origin_country"] = origin_country
    if with_companies:
        params["with_companies"] = with_companies
    if certification and media_type == "movie":
        # TMDB requires a country alongside an exact certification match -
        # no discover/tv equivalent exists (see MOVIE_CERTIFICATIONS), so
        # this is silently a no-op for tv/anime rather than an error.
        params["certification_country"] = "US"
        params["certification"] = certification
    if status and media_type == "tv":
        # No /discover/movie equivalent (see TV_STATUSES) - silently a
        # no-op for movies, same shape as the certification no-op above.
        params["with_status"] = TV_STATUSES[status]
    if availability:
        params["watch_region"] = region or AVAILABILITY_WATCH_REGION
        params["with_watch_monetization_types"] = AVAILABILITY_CHOICES[availability]
    if watch_providers:
        params["with_watch_providers"] = "|".join(str(p) for p in watch_providers)
        params["watch_region"] = region or AVAILABILITY_WATCH_REGION

    # page_size real TMDB pages get merged into one logical Spool page (see
    # RESULTS_PAGE_SIZE) - fetched as one sequential call (page 1) followed
    # by up to page_size-1 more *in parallel*, not one-after-another. The
    # first page has to come first regardless: its own total_pages is what
    # tells the rest of this function how many of the remaining pages are
    # even worth requesting (TMDB returns an empty results list rather than
    # an error for an out-of-range page, but there's no reason to spend a
    # request finding that out when the first page already said so).
    # Resolved once here (unless a caller already resolved it - see
    # api_key's own param, used by selectors.recommended_for_you when it
    # calls this from a worker thread of its own) rather than left to
    # each _list_request call's own _api_key() - that reads InstanceConfig
    # from the DB, and the parallel calls below run on worker threads
    # that should never need to touch the DB independently/concurrently
    # themselves.
    api_key = api_key if api_key is not None else _api_key()
    if item_count:
        # TMDB serves a fixed 20 per page; the window may start part-way in.
        first_index = (page - 1) * item_count
        tmdb_start_page = first_index // TMDB_PAGE_LENGTH + 1
        skip = first_index - (tmdb_start_page - 1) * TMDB_PAGE_LENGTH
        page_size = -(-(skip + item_count) // TMDB_PAGE_LENGTH)
    else:
        tmdb_start_page = (page - 1) * page_size + 1
        skip = 0
    results = []
    first_data = _list_request(f"discover/{media_type}", {**params, "page": tmdb_start_page}, api_key=api_key)
    total_pages_raw = first_data.get("total_pages") or 0
    first_results = first_data.get("results") or []
    results.extend(_normalize_result(r, media_type) for r in first_results)

    if first_results and page_size > 1 and tmdb_start_page < total_pages_raw:
        remaining_pages = [
            p for p in range(tmdb_start_page + 1, tmdb_start_page + page_size) if p <= total_pages_raw
        ]
        if remaining_pages:
            with ThreadPoolExecutor(max_workers=len(remaining_pages)) as executor:
                # executor.map yields results in the order its inputs were
                # given, not completion order (blocking on each in turn as
                # needed) - so this merges in TMDB page order every time,
                # regardless of which parallel request actually finishes
                # first.
                for page_data in executor.map(
                    lambda p: _list_request(f"discover/{media_type}", {**params, "page": p}, api_key=api_key),
                    remaining_pages,
                ):
                    page_results = page_data.get("results") or []
                    results.extend(_normalize_result(r, media_type) for r in page_results)

    if item_count:
        total_results = first_data.get("total_results") or total_pages_raw * TMDB_PAGE_LENGTH
        return {
            "results": results[skip:skip + item_count],
            "page": page,
            "total_pages": -(-total_results // item_count) if total_results else 0,
            "total_results": total_results,
        }
    return {
        "results": results,
        "page": page,
        "total_pages": -(-total_pages_raw // page_size) if total_pages_raw else 0,
        "total_results": first_data.get("total_results") or 0,
    }


# Earliest decade offered by the Year filter's chip row (discover.html) -
# TMDB's own catalog thins out well before this for anything reliably
# discoverable, so there's no real value in reaching further back.
DECADE_START = 1950


def decades_through_now():
    """[(decade_start, is_current), ...] from DECADE_START through the
    decade containing today - e.g. (1950, False), (1960, False), ...,
    (2020, True) as of 2026. Computed per call (not hardcoded) so a new
    decade appears in the Year filter on its own once the calendar rolls
    into it, and is_current lets the template label that one "(so far)"
    rather than reading like a decade that's already finished."""
    import datetime

    current_decade_start = (datetime.date.today().year // 10) * 10
    return [(start, start == current_decade_start) for start in range(DECADE_START, current_decade_start + 1, 10)]


def discover_by_decades(media_type, category="popular", page=1, decades=None, page_size=RESULTS_PAGE_SIZE, **filters):
    """discover()'s own Year filter, widened to accept several *disjoint*
    decades at once (Genre-style OR - "1980s or 2020s") instead of
    discover()'s single contiguous year_from/year_to range, which
    can't express that: TMDB's /discover has no OR-of-date-ranges param
    the way with_genres has an OR-of-ids one (see discover()'s own
    with_genres line), so >1 decade means one real /discover call per
    decade, merged and deduped here - the same "no single-call solution
    exists, so issue N calls and merge" shape collections() above already
    uses, just keyed on decade instead of per-movie detail lookups.

    0 or 1 decades - by far the common case, since most people never
    touch Year at all, and picking exactly one decade is still just an
    ordinary year range - both cost exactly one real discover() call
    with exact pagination, identical to calling discover() directly (no
    merge overhead, no approximation). Only 2+ decades at once pays for
    the extra calls and an approximated total_pages: each decade's own
    total_pages is already just an estimate (see discover()'s own
    docstring), and there's no way to know the *combined* filter's true
    result count without exhausting every decade's every page, so this
    takes the largest of the per-decade estimates - undercounts rather
    than overcounts, so pagination runs out a little early rather than
    offering a "page 40" that comes back empty.

    Results are round-robin interleaved across decades (one from 1980s,
    one from 2020s, one from 1980s, ...) rather than pooled and sorted
    by popularity/rating - a flat popularity sort would let a recency-
    biased decade (TMDB's own "popularity" score heavily favors current
    releases) bury an older one entirely off the first page, which
    defeats the point of picking "1980s and 2020s" for an actual mix of
    both - confirmed live: an early popularity-sorted version returned a
    page of nothing but current-year movies despite 1980 being selected
    too. Each decade's own results stay in TMDB's own per-category order
    internally; only the interleaving is done here.

    page_size is forwarded to every underlying discover() call unchanged -
    see that function's own docstring."""
    if not decades:
        return discover(media_type, category=category, page=page, page_size=page_size, **filters)
    if len(decades) == 1:
        decade = decades[0]
        return discover(
            media_type, category=category, page=page, year_from=decade, year_to=decade + 9,
            page_size=page_size, **filters,
        )

    # Resolved once here and threaded through, not left to each decade's
    # own discover() call to resolve independently - those run on worker
    # threads below, which must never touch the DB (InstanceConfig)
    # concurrently/independently themselves. Same pattern discover()'s
    # own parallel page fetches already use.
    api_key = _api_key()
    # 0.213.0: with item_count, page N takes the same-sized slice N from
    # every decade (ceil(item_count / decades) each), so the merged page is
    # exactly those slices interleaved and the next page starts where they
    # end. Before, each decade returned a whole item_count page and the
    # merge kept only item_count of them: the rest were on no page at all.
    item_count = filters.get("item_count")
    per_decade = dict(filters)
    if item_count:
        per_decade["item_count"] = -(-item_count // len(decades))
    with ThreadPoolExecutor(max_workers=len(decades)) as executor:
        decade_pages = list(
            executor.map(
                lambda decade: discover(
                    media_type, category=category, page=page, year_from=decade, year_to=decade + 9,
                    page_size=page_size, api_key=api_key, **per_decade,
                ),
                decades,
            )
        )
    total_pages_estimate = max((p["total_pages"] for p in decade_pages), default=0)
    per_decade_results = [p["results"] for p in decade_pages]

    seen = set()
    results = []
    for row in itertools.zip_longest(*per_decade_results):
        for item in row:
            if item is None:
                continue
            key = (item["tmdb_id"], item["media_type"])
            if key in seen:
                continue
            seen.add(key)
            results.append(item)

    # No cut to item_count: every result of every decade's slice belongs to
    # this page (a page can be a few longer, 42 for 3 decades).
    # The decades don't overlap, so their totals add up (0.217.0: the phones'
    # "Show 214 movies").
    total_results = sum(p.get("total_results") or 0 for p in decade_pages)
    return {"results": results, "page": page, "total_pages": total_pages_estimate, "total_results": total_results}


HERO_TITLES = 10


def hero_titles(media_type, limit=HERO_TITLES, api_key=None, **filters):
    """The top `limit` most popular titles that have a backdrop, for the
    Movies/TV/Anime pages' hero: normalized results plus "runtime_minutes"
    (movies), "seasons"/"episodes" (TV) and "trailer_key". Built from
    discover()'s first page (cached like any list) plus one details and one
    videos lookup per title, in parallel. Any TMDB failure returns what it
    has (down to []), so the hero just doesn't render."""
    api_key = api_key if api_key is not None else _api_key()
    try:
        data = discover(media_type, category="trending", page=1, page_size=1, api_key=api_key, **filters)
    except Exception:
        return []
    picked = [r for r in data["results"] if r.get("backdrop_url")][:limit]

    def enrich(item):
        item = {
            **item, "runtime_minutes": None, "seasons": None, "episodes": None, "trailer_key": None,
            "credit_label": "Directed by", "credit_people": [],
        }
        try:
            details = _list_request(f"{media_type}/{item['tmdb_id']}", api_key=api_key) or {}
            if media_type == "movie":
                item["runtime_minutes"] = details.get("runtime")
            else:
                item["seasons"] = details.get("number_of_seasons")
                item["episodes"] = details.get("number_of_episodes")
            item["credit_people"] = get_directors(media_type, item["tmdb_id"], api_key=api_key)[:3]
            if not item["credit_people"] and media_type == "tv":
                # Series rarely credit a "Director" at show level; the
                # creators are the honest equivalent.
                item["credit_label"] = "Created by"
                item["credit_people"] = [_crew_person(c) for c in (details.get("created_by") or [])][:3]
            trailer = get_trailer(media_type, item["tmdb_id"], api_key=api_key)
            item["trailer_key"] = trailer["key"] if trailer else None
        except Exception:
            pass
        return item

    if not picked:
        return []
    with ThreadPoolExecutor(max_workers=len(picked)) as executor:
        return list(executor.map(enrich, picked))


# Movie franchises (John Wick, Indiana Jones, ...) for the Movies & TV
# page's "Collections" tab - TMDB, unlike trending/popular/upcoming/top
# rated above, has no /discover-style endpoint for these at all: no
# "popular collections" or "trending collections" list exists, and
# belongs_to_collection is only present on a movie's own full /movie/{id}
# details, never on the compact /movie/popular list-result shape. So
# there's no way to build this without per-movie detail lookups - this
# scans currently-popular movies (already how "Popular" itself is
# approximated) and collects whichever collections they belong to, in
# roughly popularity order. Every one of those lookups goes through
# _list_request's own 6h cache, so this is only ever slow (up to
# movies_to_scan real requests) on a cold cache; every load after that
# is free until the cache expires.
def collections(limit=40, movies_to_scan=300):
    seen = {}
    page = 1
    while len(seen) < limit and (page - 1) * 20 < movies_to_scan:
        data = _list_request("movie/popular", {"page": page})
        results = (data or {}).get("results") or []
        if not results:
            break
        for movie in results:
            details = _list_request(f"movie/{movie['id']}")
            collection = (details or {}).get("belongs_to_collection")
            if collection and collection["id"] not in seen:
                poster_path = collection.get("poster_path")
                seen[collection["id"]] = {
                    "id": collection["id"],
                    "name": collection.get("name") or "Untitled Collection",
                    "poster_url": image_url(IMAGE_BASE, poster_path) if poster_path else None,
                }
                if len(seen) >= limit:
                    break
        page += 1
    return list(seen.values())


def get_collection_details(collection_id):
    """{"id", "name", "overview", "poster_url", "backdrop_url", "parts":
    [...normalized movies, same shape discover()/get_similar() use...]}
    or None if TMDB has nothing for this id (also covers "no API key
    configured", since _list_request returns {} in that case too)."""
    data = _list_request(f"collection/{collection_id}")
    if not data or data.get("id") is None:
        return None
    poster_path = data.get("poster_path")
    backdrop_path = data.get("backdrop_path")
    parts = [_normalize_result(p, "movie") for p in data.get("parts") or []]
    parts.sort(key=lambda p: p["year"] or "")
    return {
        "id": data["id"],
        "name": data.get("name") or "Untitled Collection",
        "overview": data.get("overview", ""),
        "poster_url": image_url(IMAGE_BASE, poster_path) if poster_path else None,
        "backdrop_url": image_url(BACKDROP_BASE, backdrop_path) if backdrop_path else None,
        "parts": parts,
    }


# --- Title detail page (tracker/views.title_detail / title_preview) -----
#
# Unlike find_match/get_movie_details/get_tv_details above (each narrowly
# scoped to what an existing caller needed), these back a page that shows
# everything at once - overview, genres, runtime, cast, similar titles -
# so each pulls its own TMDB endpoint rather than composing the narrower
# helpers, and all three go through _list_request for the same caching/
# timeout/no-crash-without-a-key behavior as discover().

BACKDROP_BASE = "https://image.tmdb.org/t/p/w1280"
PROFILE_BASE = "https://image.tmdb.org/t/p/w185"


# TMDB's raw `status` string (both movie and tv share the field, but use
# different vocabularies) mapped to a short display label + a daisyUI
# semantic color to badge it with on the title detail hero. "Released" is
# deliberately omitted - a released movie is the default/expected state
# and doesn't need a badge, whereas everything else here is worth calling
# out (spool-product-spec.md has no prior art for this; picked to mirror
# how Trakt/TMDB's own web UIs label the same statuses).
#
# Every status gets a real color, not just the two "obvious" ones - a
# gray/neutral "ink-dim" badge for Ended/Pilot/Rumored used to read as
# "this one wasn't handled" (confirmed as actual user feedback), not as
# a deliberate choice. In Production shares Ongoing's own green (still
# actively being made, same "good news" read as Returning Series) rather
# than the cooler "upcoming" blue Planned/Post Production get - those two
# are still ahead of release, In Production is already happening now.
# Ended/Pilot/Rumored share warning's amber - none of them are bad news
# the way Cancelled is, just each one open-ended/unresolved in its own
# way (finished its run, never picked up past a pilot, or not even
# confirmed yet), so they read as "worth a second look" rather than
# either "good" or "bad".
STATUS_BADGES = {
    "Returning Series": {"label": "Ongoing", "color": "success"},
    "Ended": {"label": "Ended", "color": "warning"},
    "Canceled": {"label": "Cancelled", "color": "error"},
    "In Production": {"label": "In Production", "color": "success"},
    "Planned": {"label": "Upcoming", "color": "info"},
    "Pilot": {"label": "Pilot", "color": "warning"},
    "Post Production": {"label": "Post Production", "color": "info"},
    "Rumored": {"label": "Rumored", "color": "warning"},
}


def status_badge(status):
    """{"label", "color"} for the title detail hero's status badge, or
    None if this status isn't worth badging (e.g. a released movie)."""
    return STATUS_BADGES.get(status)


def media_type_for(title):
    """external_ids["tmdb_kind"] is the authoritative source (set at match
    time by trakt.py/simkl.py/csv_import.py) since anime is almost always
    matched against TMDB's tv catalog, not movie - title.media_type alone
    can't be trusted to pick the right TMDB endpoint."""
    from tracker.models import MediaType

    return title.external_ids.get("tmdb_kind") or ("movie" if title.media_type == MediaType.MOVIE else "tv")


def _extract_certification(data, is_movie):
    """The US age rating - movies from the append_to_response=release_dates
    payload (several entries per country, one per release type/re-release;
    most carry an empty certification string except whichever one actually
    set it, so the first non-empty one wins), tv from
    append_to_response=content_ratings (one rating per country, no
    per-release-type noise to filter). Deliberately US-only - the rest of
    this app has no per-profile region setting to pick a different country
    by, same simplification as discover()'s own certification_country."""
    if is_movie:
        countries = (data.get("release_dates") or {}).get("results") or []
    else:
        countries = (data.get("content_ratings") or {}).get("results") or []
    us = next((c for c in countries if c.get("iso_3166_1") == "US"), None)
    if not us:
        return None
    if is_movie:
        return next((rd["certification"] for rd in us.get("release_dates") or [] if rd.get("certification")), None)
    return us.get("rating") or None


RELEASE_TYPE_DIGITAL = 4

_RELEASE_TYPE_LABELS = {1: "Premiere", 2: "Limited release", 3: "In cinemas", 4: "Digital", 5: "Physical", 6: "TV"}


def _iso_date(value):
    """datetime.date from TMDB's "2024-05-01T00:00:00.000Z" (or plain date) string, None when absent or bad."""
    try:
        return datetime.date.fromisoformat((value or "")[:10])
    except ValueError:
        return None


def _extract_age_ratings(data, is_movie):
    """A movie's age rating in every country TMDB has one for (the title
    page's "Age ratings" tab), from the same append_to_response=release_dates
    payload _extract_certification reads its US rating from. One row per
    country: the cinema release when it carries a rating, else the first
    rated release. Only countries with a known name are listed, the
    United States first, then by name. Movies only; [] when TMDB has none."""
    if not is_movie:
        return []
    rows = []
    for country in (data.get("release_dates") or {}).get("results") or []:
        code = country.get("iso_3166_1")
        if code not in _ISO_COUNTRY_NAMES:
            continue
        rated = [rd for rd in country.get("release_dates") or [] if (rd.get("certification") or "").strip()]
        if not rated:
            continue
        pick = next((rd for rd in rated if rd.get("type") == 3), rated[0])
        rows.append({
            "code": code,
            "name": _ISO_COUNTRY_NAMES[code],
            "flag": country_flag(code),
            "rating": pick["certification"].strip(),
            "release": _RELEASE_TYPE_LABELS.get(pick.get("type"), ""),
            "date": _iso_date(pick.get("release_date")),
            "note": (pick.get("note") or "").strip(),
            "descriptors": [d for d in pick.get("descriptors") or [] if isinstance(d, str) and d.strip()],
        })
    rows.sort(key=lambda r: (r["code"] != "US", r["name"]))
    return rows


def _extract_digital_release(data):
    """The US digital release date (release type 4) as a datetime.date, from
    a movie's append_to_response=release_dates payload, or None when TMDB
    has no digital entry for it (common for new/upcoming titles until
    close to release - None means unknown, not "never released
    digitally"). Several type-4 entries can exist (a re-release, an
    extended cut), so the earliest wins. US-only, same simplification as
    _extract_certification."""
    countries = (data.get("release_dates") or {}).get("results") or []
    us = next((c for c in countries if c.get("iso_3166_1") == "US"), None)
    if not us:
        return None
    dates = []
    for rd in us.get("release_dates") or []:
        if rd.get("type") != RELEASE_TYPE_DIGITAL or not rd.get("release_date"):
            continue
        try:
            dates.append(datetime.date.fromisoformat(rd["release_date"][:10]))
        except ValueError:
            continue
    return min(dates) if dates else None


#  ISO 3166-1 alpha-2 -> display name, for tv/anime's origin_country codes
#  (movies get full names straight from TMDB's own production_countries,
#  see below) - a curated map, not a live /configuration/countries fetch,
#  same "hardcode a manageable lookup" convention as views.DISCOVER_REGIONS,
#  just scoped to whatever's realistic as a TV/anime production country
#  rather than that picker's narrower watch-region list. An origin_country
#  code missing from this map (rare) falls back to the raw code itself
#  rather than raising - a slightly-off display beats an error.
_ISO_COUNTRY_NAMES = {
    "US": "United States", "GB": "United Kingdom", "CA": "Canada", "AU": "Australia",
    "IE": "Ireland", "NZ": "New Zealand", "DE": "Germany", "FR": "France", "ES": "Spain",
    "IT": "Italy", "NL": "Netherlands", "SE": "Sweden", "NO": "Norway", "DK": "Denmark",
    "FI": "Finland", "PL": "Poland", "BR": "Brazil", "MX": "Mexico", "JP": "Japan",
    "KR": "South Korea", "IN": "India", "CN": "China", "TW": "Taiwan", "HK": "Hong Kong",
    "TH": "Thailand", "PH": "Philippines", "ID": "Indonesia", "VN": "Vietnam", "TR": "Turkey",
    "AT": "Austria", "CH": "Switzerland", "PT": "Portugal", "BE": "Belgium", "CZ": "Czech Republic",
    "HU": "Hungary", "RO": "Romania", "GR": "Greece", "RU": "Russia", "UA": "Ukraine",
    "IL": "Israel", "ZA": "South Africa", "AR": "Argentina", "CO": "Colombia", "CL": "Chile",
    "IS": "Iceland", "SG": "Singapore", "MY": "Malaysia",
}


def country_name(country_code):
    """The display name for an ISO 3166-1 alpha-2 code, via the same
    curated _ISO_COUNTRY_NAMES map get_full_details' own tv/anime branch
    uses - falls back to the raw code itself when it's not in that map,
    same "slightly-off display beats an error" convention as everywhere
    else here. A thin public wrapper so a caller outside this module
    (views.discover's own origin_country filter banner) doesn't need to
    reach into a leading-underscore "private" module dict directly."""
    return _ISO_COUNTRY_NAMES.get(country_code, country_code) if country_code else ""


def country_flag(country_code):
    """🇯🇵 from "JP" - a flag emoji is just two Regional Indicator Symbol
    letters, one per character of the ISO 3166-1 alpha-2 code, each
    offset from U+1F1E6 by the same amount its own letter is offset from
    'A' - computed rather than a second hand-maintained lookup table
    alongside _ISO_COUNTRY_NAMES, since (unlike a country's *name*, which
    has no such trick) this works for any valid 2-letter code, in or out
    of that curated map. Returns "" for anything that isn't exactly 2
    letters (an already-unresolved/unknown code) rather than rendering a
    nonsense flag."""
    if not country_code or len(country_code) != 2 or not country_code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in country_code.upper())


# ISO 639-1 -> (English name, a representative country's ISO 3166-1 code
# to flag it with) for the title detail Details panel's "original
# language" row. A language isn't a country, so the flag is inherently a
# "closest single answer" pick (same curated-not-exhaustive spirit as
# _ISO_COUNTRY_NAMES above) - the one country TMDB's own original_language
# value overwhelmingly means in practice for that language. A code
# missing from this map falls back to the raw uppercased code with no
# flag, same "slightly-off display beats an error" convention.
_LANGUAGES = {
    "en": ("English", "US"), "ja": ("Japanese", "JP"), "ko": ("Korean", "KR"),
    "zh": ("Chinese", "CN"), "fr": ("French", "FR"), "de": ("German", "DE"),
    "es": ("Spanish", "ES"), "it": ("Italian", "IT"), "pt": ("Portuguese", "PT"),
    "ru": ("Russian", "RU"), "hi": ("Hindi", "IN"), "ar": ("Arabic", "SA"),
    "th": ("Thai", "TH"), "tr": ("Turkish", "TR"), "nl": ("Dutch", "NL"),
    "sv": ("Swedish", "SE"), "no": ("Norwegian", "NO"), "da": ("Danish", "DK"),
    "fi": ("Finnish", "FI"), "pl": ("Polish", "PL"), "cs": ("Czech", "CZ"),
    "hu": ("Hungarian", "HU"), "el": ("Greek", "GR"), "he": ("Hebrew", "IL"),
    "id": ("Indonesian", "ID"), "vi": ("Vietnamese", "VN"), "uk": ("Ukrainian", "UA"),
    "ro": ("Romanian", "RO"), "fa": ("Persian", "IR"), "ur": ("Urdu", "PK"),
    "bn": ("Bengali", "BD"), "ta": ("Tamil", "IN"), "ms": ("Malay", "MY"),
    "fil": ("Filipino", "PH"), "sr": ("Serbian", "RS"), "hr": ("Croatian", "HR"),
    "bg": ("Bulgarian", "BG"), "sk": ("Slovak", "SK"), "lt": ("Lithuanian", "LT"),
    "lv": ("Latvian", "LV"), "et": ("Estonian", "EE"), "is": ("Icelandic", "IS"),
    "ca": ("Catalan", "ES"), "cn": ("Cantonese", "HK"), "zh-tw": ("Chinese", "TW"),
}


def language_display(language_code):
    """{"code", "name", "flag"} for a raw ISO 639-1 original_language code
    - the title detail Details panel's own richer version of the plain
    uppercased code the hero row still shows. Returns name=the raw code
    uppercased and flag="" for anything not in _LANGUAGES above (rather
    than raising), same fallback convention as _ISO_COUNTRY_NAMES."""
    if not language_code:
        return None
    name, flag_country = _LANGUAGES.get(language_code, (language_code.upper(), None))
    return {"code": language_code, "name": name, "flag": country_flag(flag_country) if flag_country else ""}


def get_full_details(media_type, tmdb_id, api_key=None, with_credits=False):
    """{"name", "year", "overview", "tagline", "genres": [str,...],
    "runtime": int|None (movie), "number_of_seasons"/"number_of_episodes":
    int|None (tv), "backdrop_url", "poster_url", "vote_average",
    "vote_count", "original_language", "status": str|None,
    "certification": str|None (US age rating - "PG-13"/"R" for a movie,
    "TV-14"/"TV-MA" for a show; see _extract_certification),
    "age_ratings": list (movie only, every country's rating; see
    _extract_age_ratings, [] for a show),
    "release_date": str|None (movie, raw YYYY-MM-DD, distinct from the
    truncated "year" above), "first_air_date"/"last_air_date": str|None
    (tv, raw YYYY-MM-DD - a show's own run may not fit in a single date
    the way a movie's release does, since seasons can drop all at once
    or air weekly; views._release_info turns these plus "status" into
    the detail hero's "aired Jan 2020 · Ongoing"-style summary),
    "next_episode_to_air"/"last_episode_to_air": dict|None (tv only,
    {"air_date", "season_number", "episode_number", "name"} - used by
    release_sync.py to pick which season to pull the full episode list
    for: next_episode_to_air's season when the show has one upcoming,
    else last_episode_to_air's season as a fallback for an ended/
    between-seasons show, so its most recent season still shows up on
    the calendar), "budget"/"revenue":
    int|None (movie only - TMDB returns 0, not null, when unknown; that's
    normalized to None here since "$0" reads as data, not "no data"),
    "production_companies": [str,...], "countries": [str,...] (movie:
    full names from production_countries; tv/anime: origin_country's ISO
    codes resolved through _ISO_COUNTRY_NAMES above), "original_language_display":
    {"code", "name", "flag"}|None (see language_display - the Details
    panel's richer version of the plain original_language code above),
    "countries_display": [{"code", "name", "flag"}, ...] (ditto, the
    Details panel's richer version of "countries" above - same list,
    same order, just carrying each one's own code/flag alongside its
    name instead of discarding them), "networks": [str,...]
    (tv/anime only, always [] for a movie - broadcast/streaming networks,
    used for Title.network/the Reports API), "collection_id": int|None
    (movie only - TMDB's belongs_to_collection, e.g. "Iron Man Collection";
    tv has no franchise-grouping concept at all, so this is always None for
    a show. Feed straight into get_collection_details() for the other
    entries)} or None if nothing came back (no api key, bad id, network
    error)."""
    is_movie = media_type == "movie"
    append = "release_dates" if is_movie else "content_ratings"
    if with_credits:
        # 0.214.0 (title_details.py): the cast, director and writers in the
        # same request, read exactly as get_credits/get_director/get_writers
        # read /credits, under "reports_credits" in the result.
        append += ",credits"
    data = _list_request(f"{media_type}/{tmdb_id}", {"append_to_response": append}, api_key=api_key)
    if not data or data.get("id") is None:
        return None
    date = data.get("release_date") if is_movie else data.get("first_air_date")
    backdrop_path = data.get("backdrop_path")
    poster_path = data.get("poster_path")
    next_episode = None
    last_episode = None
    if not is_movie:
        raw_next = data.get("next_episode_to_air") or {}
        if raw_next.get("air_date"):
            next_episode = {
                "air_date": raw_next["air_date"],
                "season_number": raw_next.get("season_number"),
                "episode_number": raw_next.get("episode_number"),
                "name": raw_next.get("name") or "",
            }
        raw_last = data.get("last_episode_to_air") or {}
        if raw_last.get("air_date"):
            last_episode = {
                "air_date": raw_last["air_date"],
                "season_number": raw_last.get("season_number"),
                "episode_number": raw_last.get("episode_number"),
                "name": raw_last.get("name") or "",
            }
    # (code, name) pairs, computed once - movies carry both straight from
    # production_countries; tv/anime only ever carry origin_country's own
    # bare codes, resolved to a name through _ISO_COUNTRY_NAMES same as
    # everywhere else here. countries below (plain names) keeps the exact
    # shape get_reports_metadata's own countries[0] already depends on;
    # countries_display is the Details panel's own richer version (adds
    # a flag, and the code itself for the "click to filter" link) without
    # disturbing that existing shape.
    country_pairs = (
        [(c["iso_3166_1"], c["name"]) for c in data.get("production_countries") or [] if c.get("name")]
        if is_movie
        else [(code, _ISO_COUNTRY_NAMES.get(code, code)) for code in data.get("origin_country") or []]
    )
    digital_release_date = _extract_digital_release(data) if is_movie else None
    return {
        "tmdb_id": tmdb_id,
        "media_type": media_type,
        "name": (data.get("title") if is_movie else data.get("name")) or "Untitled",
        "year": date[:4] if date else None,
        "overview": data.get("overview") or "",
        "tagline": data.get("tagline") or "",
        "genres": [g["name"] for g in data.get("genres") or []],
        "runtime": data.get("runtime") if is_movie else None,
        "number_of_seasons": data.get("number_of_seasons") if not is_movie else None,
        "number_of_episodes": data.get("number_of_episodes") if not is_movie else None,
        # tv only - [(season_number, episode_count), ...] without specials,
        # and a typical episode's minutes: what the schedule planner's
        # completion estimate counts remaining released episodes from.
        "seasons": [] if is_movie else [
            (sn["season_number"], sn.get("episode_count") or 0)
            for sn in data.get("seasons") or []
            if sn.get("season_number")
        ],
        # tv only - {season_number: "YYYY-MM-DD" or None}, specials left out:
        # season_alerts says "Season 3 starts Mar 4" from it. A separate key
        # so the (number, count) tuples above keep their shape; read it with
        # .get(), a details dict cached before this existed has none.
        "season_air_dates": {} if is_movie else {
            sn["season_number"]: sn.get("air_date") or None
            for sn in data.get("seasons") or []
            if sn.get("season_number")
        },
        "episode_runtime": None if is_movie else next((m for m in data.get("episode_run_time") or [] if m), None),
        "backdrop_url": image_url(BACKDROP_BASE, backdrop_path) if backdrop_path else None,
        "poster_url": image_url(IMAGE_BASE, poster_path) if poster_path else None,
        "vote_average": data.get("vote_average"),
        "vote_count": data.get("vote_count"),
        "original_language": data.get("original_language"),
        "original_language_display": language_display(data.get("original_language")),
        "status": data.get("status"),
        "certification": _extract_certification(data, is_movie),
        "age_ratings": _extract_age_ratings(data, is_movie),
        "release_date": date if is_movie else None,
        "digital_release_date": digital_release_date,
        "digital_release_upcoming": bool(digital_release_date and digital_release_date > datetime.date.today()),
        "first_air_date": None if is_movie else data.get("first_air_date"),
        "last_air_date": None if is_movie else data.get("last_air_date"),
        "next_episode_to_air": next_episode,
        "last_episode_to_air": last_episode,
        "budget": data.get("budget") if is_movie and data.get("budget") else None,
        "revenue": data.get("revenue") if is_movie and data.get("revenue") else None,
        "production_companies": [c["name"] for c in data.get("production_companies") or [] if c.get("name")],
        "countries": [name for _, name in country_pairs],
        "countries_display": [{"code": code, "name": name, "flag": country_flag(code)} for code, name in country_pairs],
        # tv/anime only - Title.network/the Reports API's per-entry
        # "network" field (see Title's own field comment). Movies have no
        # equivalent concept, so this key is simply absent for a movie.
        "networks": [] if is_movie else [n["name"] for n in data.get("networks") or [] if n.get("name")],
        # tv only - the show's creators, for the Details tile's "Created by".
        "created_by": [] if is_movie else [c["name"] for c in data.get("created_by") or [] if c.get("name")],
        "collection_id": (data.get("belongs_to_collection") or {}).get("id") if is_movie else None,
        "collection_name": ((data.get("belongs_to_collection") or {}).get("name") or "") if is_movie else "",
        **({"reports_credits": _reports_credits(data.get("credits"))} if with_credits else {}),
    }


def _reports_credits(credits):
    """The cast (top five, like get_reports_metadata), their genders, every
    director (a co-directed film counts for each of them; Title.directors is
    a list everywhere it is read) and the writers from an appended /credits
    payload."""
    cast = [c for c in _cast_entries(credits, 5) if c["name"]]
    return {
        "cast": [c["name"] for c in cast],
        "cast_genders": {c["name"]: c.get("gender") or 0 for c in cast},
        "directors": _director_names(credits),
        "writers": _writer_names(credits),
    }


def get_credits(media_type, tmdb_id, limit=12, api_key=None):
    """[{"name", "character", "profile_url", "tmdb_person_id"}, ...]
    billing-ordered cast, or [] if nothing came back. tmdb_person_id
    (None if TMDB's own entry has no id, which shouldn't normally happen)
    is what the title detail page's Cast row links to /person/<id>/ with.

    api_key lets a caller resolve it once and pass it through instead of
    this call's own _list_request hitting _api_key()'s InstanceConfig DB
    read - same reasoning as discover()'s own parallel-page fetches,
    needed here since views.title_detail/title_preview call this
    alongside get_similar/get_watch_providers from worker threads that
    should never touch the DB independently/concurrently themselves."""
    data = _list_request(f"{media_type}/{tmdb_id}/credits", api_key=api_key)
    return _cast_entries(data, limit)


def _cast_entries(data, limit):
    """get_credits()'s list, from a /credits payload (or the "credits" a
    details request appended)."""
    cast = (data or {}).get("cast") or []
    results = []
    for person in cast[:limit]:
        profile_path = person.get("profile_path")
        results.append(
            {
                "name": person.get("name") or "",
                "character": person.get("character") or "",
                "profile_url": image_url(PROFILE_BASE, profile_path) if profile_path else None,
                "tmdb_person_id": person.get("id"),
                # TMDB's own field: 1 female, 2 male, 0 not specified, 3 non-binary.
                "gender": person.get("gender") or 0,
            }
        )
    return results


def get_similar(media_type, tmdb_id, limit=12, api_key=None):
    """Normalized results (same shape as discover()'s) for "if you like
    this, check out..." - TMDB's own recommendations, not a fresh
    /discover call, so it reflects TMDB's similarity model rather than
    just "popular in the same genre". api_key - see get_credits' own
    docstring."""
    data = _list_request(f"{media_type}/{tmdb_id}/recommendations", api_key=api_key)
    results = (data or {}).get("results") or []
    return [_normalize_result(r, media_type) for r in results[:limit]]


def get_director(media_type, tmdb_id):
    """{"name", "profile_url", "tmdb_person_id"} for the credited director,
    or None - shaped like get_credits()'s cast entries so the title detail
    page can render the director as the lead entry in the same Cast row,
    not a separate element. Hits the same /credits endpoint as
    get_credits() - _list_request's cache means calling both for the same
    title in one request doesn't cost a second real HTTP call, so this
    doesn't need its own cache-key/network story."""
    data = _list_request(f"{media_type}/{tmdb_id}/credits")
    return _director_entry(data)


def _director_names(data):
    """Every credited director's name, in credit order, each once (a
    co-directed film has more than one)."""
    names = []
    for member in (data or {}).get("crew") or []:
        name = member.get("name") or ""
        if member.get("job") == "Director" and name and name not in names:
            names.append(name)
    return names


def _director_entry(data):
    """get_director()'s entry, from a /credits payload."""
    crew = (data or {}).get("crew") or []
    director = next((c for c in crew if c.get("job") == "Director"), None)
    if not director:
        return None
    profile_path = director.get("profile_path")
    return {
        "name": director.get("name") or "",
        "profile_url": image_url(PROFILE_BASE, profile_path) if profile_path else None,
        "tmdb_person_id": director.get("id"),
    }


def _crew_person(crew_member):
    profile_path = crew_member.get("profile_path")
    return {
        "name": crew_member.get("name") or "",
        "profile_url": image_url(PROFILE_BASE, profile_path) if profile_path else None,
        "tmdb_person_id": crew_member.get("id"),
    }


def get_keywords(media_type, tmdb_id, api_key=None, limit=8):
    """[{"id", "name"}, ...]: TMDB's keywords for a title (the Details tile's
    chips, mockup 17), cached like every other TMDB read; [] on any failure.
    A movie's come under "keywords", a show's under "results"."""
    try:
        data = _list_request(f"{media_type}/{tmdb_id}/keywords", api_key=api_key) or {}
    except Exception:
        return []
    rows = [{"id": k.get("id"), "name": k["name"]} for k in (data.get("keywords") or data.get("results") or []) if k.get("name")]
    # The two credits-scene tags never count towards the limit: they are not
    # shown as chips but feed the after-credits note (views._keywords_and_credits_note).
    stingers = [k for k in rows if k["name"].lower() in ("duringcreditsstinger", "aftercreditsstinger")]
    return [k for k in rows if k not in stingers][:limit] + stingers


def get_directors(media_type, tmdb_id, api_key=None):
    """Every credited director (a film can have several), in TMDB's crew
    order, shaped like get_director()'s single entry; [] if none. Same
    /credits endpoint and cache as get_credits()."""
    data = _list_request(f"{media_type}/{tmdb_id}/credits", api_key=api_key)
    crew = (data or {}).get("crew") or []
    seen = set()
    directors = []
    for member in crew:
        if member.get("job") != "Director":
            continue
        key = member.get("id") or member.get("name")
        if key in seen:
            continue
        seen.add(key)
        directors.append(_crew_person(member))
    return directors


# The Crew list's jobs (mockup 18), in the order they are shown; directors
# are listed with the cast already.
CREW_JOBS = (
    "Screenplay", "Writer", "Story", "Novel", "Producer", "Executive Producer", "Director of Photography",
    "Editor", "Original Music Composer", "Production Design", "Costume Design", "Casting",
)


def get_crew(media_type, tmdb_id, api_key=None, limit=24):
    """[{"name", "job", "profile_url", "tmdb_person_id"}, ...]: the main crew
    besides the directors, one entry per person with their jobs joined
    ("Screenplay, Producer"), ordered by CREW_JOBS. Same /credits endpoint and
    cache as get_credits(), so no request of its own."""
    data = _list_request(f"{media_type}/{tmdb_id}/credits", api_key=api_key)
    order = {job: i for i, job in enumerate(CREW_JOBS)}
    people = {}
    for member in (data or {}).get("crew") or []:
        job = member.get("job")
        if job not in order or not member.get("name"):
            continue
        key = member.get("id") or member["name"]
        entry = people.setdefault(key, {**_crew_person(member), "jobs": [], "rank": order[job]})
        if job not in entry["jobs"]:
            entry["jobs"].append(job)
        entry["rank"] = min(entry["rank"], order[job])
    rows = sorted(people.values(), key=lambda p: p["rank"])
    for p in rows:
        p["jobs"].sort(key=lambda j: order[j])
        p["job"] = ", ".join(p.pop("jobs"))
        p.pop("rank")
    return rows[:limit]


# TMDB has no single consistent "the writer" job title the way "Director"
# is for directing - these are the job strings it actually uses across the
# Writing department (a writing-credit crew entry's "department" is always
# "Writing", but "job" varies by what kind of writing credit it was).
_WRITER_JOBS = {"Writer", "Screenplay", "Story", "Teleplay"}


def get_writers(media_type, tmdb_id):
    """[str, ...] names of everyone credited in TMDB's Writing department
    for this title (see _WRITER_JOBS above), or [] - same /credits
    endpoint as get_credits()/get_director(), cached the same way, so
    calling all three for one title costs one real HTTP call, not three.
    Unlike get_director() this collects every match, not just the first -
    a title can have several credited writers and the Reports API's
    "writers" field is a list."""
    data = _list_request(f"{media_type}/{tmdb_id}/credits")
    return _writer_names(data)


def _writer_names(data):
    """get_writers()'s names, from a /credits payload."""
    crew = (data or {}).get("crew") or []
    seen = set()
    names = []
    for c in crew:
        if c.get("job") not in _WRITER_JOBS:
            continue
        name = c.get("name")
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def get_reports_metadata(media_type, tmdb_id, details):
    """{"country", "studio", "network", "cast", "directors", "writers"} -
    the six Title fields the Reports API's Year in Review needs (see
    Title's own field comments and models.attach_reports_metadata).
    details is whatever get_full_details() already returned for this
    title - country/studio/network are read straight from it instead of
    a second network call; cast/directors/writers cost one more real
    HTTP call to /credits (cached, and shared across all three - see
    get_writers()'s own docstring)."""
    is_movie = media_type == "movie"
    countries = details.get("countries") or []
    companies = details.get("production_companies") or []
    networks = details.get("networks") or []
    credits = [c for c in get_credits(media_type, tmdb_id, limit=5) if c["name"]]
    cast_names = [c["name"] for c in credits]
    # Every director (0.214.0): the first as before, then any co-directors
    # from the same cached /credits payload (no extra request).
    director = get_director(media_type, tmdb_id)
    directors = [director["name"]] if director and director["name"] else []
    for name in _director_names(_list_request(f"{media_type}/{tmdb_id}/credits")):
        if name not in directors:
            directors.append(name)
    return {
        "country": countries[0] if countries else "",
        "studio": companies[0] if is_movie and companies else "",
        "network": networks[0] if not is_movie and networks else "",
        "cast": cast_names,
        "cast_genders": {c["name"]: c.get("gender") or 0 for c in credits},
        "directors": directors,
        "writers": get_writers(media_type, tmdb_id),
    }


def get_popular_premieres(media_type, year, api_key=None):
    """The most popular title that premiered in each month of `year` -
    [{"month": 1..12, "tmdb_id", "name", "poster_url"} or None, ...] (12
    entries, None for a month TMDB has nothing for) - for Wrapped's Show /
    Movie Trends. media_type "movie" or "tv" (anime is TV here). Twelve
    cached /discover calls; a finished year's lists change very little, so
    they're kept for a week, the running year's for a day."""
    import calendar
    import datetime
    from concurrent.futures import ThreadPoolExecutor

    api_key = api_key if api_key is not None else _api_key()
    if not api_key:
        return [None] * 12
    field = "primary_release_date" if media_type == "movie" else "first_air_date"
    ttl = 86400 if year >= datetime.date.today().year else 7 * 86400

    def month_top(month):
        last = calendar.monthrange(year, month)[1]
        data = _list_request(
            f"discover/{media_type}",
            {
                "sort_by": "popularity.desc", "include_adult": "false", "without_keywords": _UNSAFE_KEYWORD_IDS,
                f"{field}.gte": f"{year}-{month:02d}-01", f"{field}.lte": f"{year}-{month:02d}-{last:02d}",
                "vote_count.gte": 5,
            },
            api_key=api_key, ttl=ttl,
        )
        results = (data or {}).get("results") or []
        if not results:
            return None
        item = _normalize_result(results[0], media_type)
        return {"month": month, "tmdb_id": item["tmdb_id"], "name": item["name"], "poster_url": item["poster_url"]}

    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(month_top, range(1, 13)))


def search_people(query, limit=6, api_key=None):
    """The search results page's People tile (mockup 16): TMDB's person search
    for `query`, cached like any list. Each: {"tmdb_id", "name", "department",
    "photo_url", "known_for"} with known_for the count of titles TMDB lists for
    them. [] on any failure - the tile just goes away. Called once per search
    submit, never while typing."""
    query = (query or "").strip()
    if not query:
        return []
    try:
        data = _list_request("search/person", {"query": query, "include_adult": "false"}, api_key=api_key)
    except Exception:
        return []
    people = []
    for person in (data or {}).get("results") or []:
        people.append({
            "tmdb_id": person.get("id"),
            "name": person.get("name") or "",
            "department": person.get("known_for_department") or "",
            "photo_url": image_url("https://image.tmdb.org/t/p/w185", person['profile_path']) if person.get("profile_path") else "",
            "known_for": len(person.get("known_for") or []),
        })
    return [p for p in people if p["tmdb_id"] and p["name"]][:limit]


def get_person_photo(name, api_key=None):
    """A portrait URL (w342) for the best TMDB person match for `name`, or "" -
    for Wrapped's featured-person cards. One cached search per name."""
    name = (name or "").strip()
    if not name:
        return ""
    data = _list_request("search/person", {"query": name, "include_adult": "false"}, api_key=api_key, ttl=30 * 86400)
    for person in (data or {}).get("results") or []:
        if person.get("profile_path"):
            return image_url("https://image.tmdb.org/t/p/w342", person['profile_path'])
    return ""


def get_season_details(tmdb_id, season_number):
    """{"episodes": [{"episode_number", "name", "overview", "still_url", "air_date", "runtime", "vote_average"}, ...]}
    or None if nothing came back. Always the /tv/ endpoint regardless of
    the title's own media_type - anime is matched against TMDB's tv
    catalog same as any other show (see media_type_for()), and seasons
    only exist there; movies never call this at all. "runtime" is this
    specific episode's own minutes (None if TMDB doesn't have it) - a
    finer-grained figure than get_tv_details()'s show-level "typical"
    episode_run_time, and worth carrying since completion.py falls back
    to it per-episode when the coarse figure is missing or wrong.
    "vote_average" is TMDB's own public rating for this one episode
    (0 or missing means "not enough votes yet," same convention as the
    title-level vote_average elsewhere in this module - callers should
    treat a falsy value as "no rating," not a real zero)."""
    data = _list_request(f"tv/{tmdb_id}/season/{season_number}")
    if not data or data.get("id") is None:
        return None
    episodes = []
    for ep in data.get("episodes") or []:
        still_path = ep.get("still_path")
        episodes.append(
            {
                "episode_number": ep.get("episode_number"),
                "name": ep.get("name") or "",
                # The short description, from the same season response (no extra call).
                "overview": (ep.get("overview") or "").strip(),
                "still_url": image_url(IMAGE_BASE, still_path) if still_path else None,
                "air_date": ep.get("air_date"),
                "runtime": ep.get("runtime"),
                "vote_average": ep.get("vote_average"),
                # The episode page's people (same response, no extra call):
                # its directors and writers, and its guest stars.
                "directors": _episode_crew(ep, "Director"),
                "writers": _episode_crew(ep, "Writer", "Screenplay", "Teleplay", "Story"),
                "guest_stars": [
                    {
                        "name": g.get("name") or "",
                        "character": (g.get("character") or "").strip(),
                        "profile_url": image_url(PROFILE_BASE, g['profile_path']) if g.get("profile_path") else None,
                        "tmdb_person_id": g.get("id"),
                    }
                    for g in ep.get("guest_stars") or []
                    if g.get("name")
                ],
            }
        )
    return {"episodes": episodes}


_OUTLINE_FIELDS = ("episode_number", "name", "still_url", "air_date", "runtime")
# Request-local copies of outlines already read (see season_outlines_memo).
_OUTLINE_MEMO = contextvars.ContextVar("tmdb_season_outline_memo", default=None)


def get_season_outline(tmdb_id, season_number):
    """get_season_details() cut to what lists of shows need - each episode's
    number, name, still, air date and runtime - and cached on its own. TMDB's
    full season answer carries every episode's crew and guest stars, so
    reading it from the cache for each of 100+ shows in progress made the
    Dashboard several times slower; this outline is a few kB. Same lifetime
    as the full season (6h); None when TMDB has nothing (also in
    cache_only(), where a miss is recorded as usual by the full request)."""
    from django.core.cache import cache

    memo = _OUTLINE_MEMO.get()
    memo_key = (str(tmdb_id), season_number)
    if memo is not None and memo_key in memo:
        return memo[memo_key]
    path = f"tv/{tmdb_id}/season/{season_number}"
    key = _cache_key(path, {}) + ":outline"
    outline = None
    try:
        outline = cache.get(key)
    except Exception:
        logger.debug("TMDB outline cache read failed", exc_info=True)
    if outline is None:
        full = get_season_details(tmdb_id, season_number)
        if full is not None:
            outline = {"episodes": [{f: ep.get(f) for f in _OUTLINE_FIELDS} for ep in full.get("episodes") or []]}
            try:
                cache.set(key, outline, _ttl_for(path))
            except Exception:
                logger.debug("TMDB outline cache write failed", exc_info=True)
    # Only an answer is kept: inside cache_only() each read of a season that
    # isn't cached must record its miss again (the next-episode walk stops
    # at a miss instead of skipping the season).
    if memo is not None and outline is not None:
        memo[memo_key] = outline
    return outline


def prefetch_season_outlines(pairs):
    """Inside season_outlines_memo(): read these (tmdb_id, season) outlines
    from the cache in one round trip instead of one each. Only cached
    outlines are kept; anything else is left to get_season_outline as
    usual, so what it returns is unchanged."""
    from django.core.cache import cache

    memo = _OUTLINE_MEMO.get()
    if memo is None:
        return
    keys = {}
    for tmdb_id, season_number in pairs:
        memo_key = (str(tmdb_id), season_number)
        if memo_key not in memo:
            keys[_cache_key(f"tv/{tmdb_id}/season/{season_number}", {}) + ":outline"] = memo_key
    if not keys:
        return
    try:
        found = cache.get_many(list(keys))
    except Exception:
        logger.debug("TMDB outline cache read failed", exc_info=True)
        return
    for key, outline in found.items():
        if outline is not None:
            memo[keys[key]] = outline


@contextlib.contextmanager
def season_outlines_memo():
    """Within this block each season outline is read from the cache once
    (a show's walk and its row read the same season)."""
    token = _OUTLINE_MEMO.set({})
    try:
        yield
    finally:
        _OUTLINE_MEMO.reset(token)


def _episode_crew(ep, *jobs):
    """[{"name", "tmdb_person_id"}, ...] - one episode's crew with any of these jobs, each person once."""
    seen, people = set(), []
    for c in ep.get("crew") or []:
        if c.get("job") in jobs and c.get("name") and c.get("id") not in seen:
            seen.add(c.get("id"))
            people.append({"name": c["name"], "tmdb_person_id": c.get("id")})
    return people


def get_watch_providers(media_type, tmdb_id, region="US", api_key=None):
    """[{"name", "logo_url"}, ...] flatrate/free/ad-supported streaming
    availability for one region - TMDB's data is region-keyed and Spool
    has no per-profile region setting yet, so this defaults to "US"
    rather than trying to guess. [] if nothing came back for that region.
    api_key - see get_credits' own docstring."""
    data = _list_request(f"{media_type}/{tmdb_id}/watch/providers", api_key=api_key)
    region_data = ((data or {}).get("results") or {}).get(region) or {}
    seen = set()
    providers = []
    # TMDB's own page for the title's offers in the region (it links on to each service).
    link = region_data.get("link") or ""
    kinds = {"flatrate": "With subscription", "free": "Free", "ads": "Free with ads"}
    for key in ("flatrate", "free", "ads"):
        for p in region_data.get(key) or []:
            name = p.get("provider_name")
            if not name:
                continue
            # One entry per service: Paramount Plus, its Premium and Essential
            # plans and its Amazon/Apple TV channel are all "Paramount Plus".
            family = provider_family(name)
            if provider_key(name) in seen:
                continue
            seen.add(provider_key(name))
            logo_path = p.get("logo_path")
            providers.append(
                {"name": family, "logo_url": image_url(PROFILE_BASE, logo_path) if logo_path else None, "kind": kinds[key], "link": link}
            )
    return providers[:6]


def get_trailer(media_type, tmdb_id, api_key=None):
    """{"key": youtube_video_id, "name": str} for the best trailer TMDB
    has on file, or None if there isn't one - the detail hero's "Watch
    trailer" button and the Media gallery's own first tile are both
    absent (not a disabled/empty state) when this is None, per that
    feature's own contract. Only ever a YouTube id: TMDB does list
    Vimeo-hosted videos for some titles, but the embed markup this
    feeds (title_detail.html's trailer <dialog>) is YouTube-specific.
    Prefers whichever trailer TMDB flags "official" (its own curated
    pick, usually the studio's real uploaded trailer rather than a fan
    reupload); among ties (or when nothing is flagged official at all)
    picks the most recently published one, same "freshest wins"
    tiebreak get_similar's own caller-side sorting uses elsewhere.
    "Trailer" specifically, not Teaser/Clip/Featurette/Behind the Scenes -
    those are real TMDB video types on the same endpoint but aren't a
    stand-in for the real thing this button promises.

    api_key - see get_credits' own docstring."""
    data = _list_request(f"{media_type}/{tmdb_id}/videos", api_key=api_key)
    results = (data or {}).get("results") or []
    trailers = [v for v in results if v.get("site") == "YouTube" and v.get("type") == "Trailer" and v.get("key")]
    if not trailers:
        return None
    official = [v for v in trailers if v.get("official")]
    pool = official or trailers
    best = max(pool, key=lambda v: v.get("published_at") or "")
    return {"key": best["key"], "name": best.get("name") or "", "videos": _youtube_videos(results)}


# Order the trailer modal's "More videos" row: the real thing first, then
# the shorter promo types, then the bonus material.
_VIDEO_TYPE_ORDER = ["Trailer", "Teaser", "Clip", "Featurette", "Behind the Scenes", "Bloopers", "Opening Credits"]


def _youtube_videos(results):
    """Every YouTube video TMDB lists for a title (not just the trailer),
    best-first, as [{"key", "name", "kind"}]. kind is what the modal shows
    under the name: "Official trailer" for a trailer TMDB flags official,
    else the video's own TMDB type ("Teaser", "Clip", ...). TMDB has no
    durations, so none are carried."""
    videos = [v for v in results if v.get("site") == "YouTube" and v.get("key")]

    def rank(v):
        kind = v.get("type")
        order = _VIDEO_TYPE_ORDER.index(kind) if kind in _VIDEO_TYPE_ORDER else len(_VIDEO_TYPE_ORDER)
        # earlier type first, official before not, newest first
        newest = "".join(chr(0x10FFFF - ord(c)) for c in (v.get("published_at") or ""))
        return (order, not v.get("official"), newest)

    out, seen = [], set()
    for v in sorted(videos, key=rank):
        if v["key"] in seen:
            continue
        seen.add(v["key"])
        kind = v.get("type") or "Video"
        if kind == "Trailer" and v.get("official"):
            kind = "Official trailer"
        out.append({"key": v["key"], "name": v.get("name") or kind, "kind": kind})
    return out


_BACKDROP_THUMB_BASE = "https://image.tmdb.org/t/p/w300"


def get_backdrops(media_type, tmdb_id, limit=12, api_key=None):
    """[{"url" (full w1280, for the lightbox), "thumbnail_url" (w300, for
    the gallery strip's own small tiles)}, ...] widescreen backdrop
    stills for the Media gallery, TMDB's own best-first ordering (its
    images endpoint sorts by vote_average descending already) -
    re-sorted explicitly here rather than trusted, since that ordering
    isn't documented as a guarantee. Two separate sizes rather than one
    URL downsized via the |poster_size template filter elsewhere in this
    app: that filter only ever rewrites IMAGE_BASE's own "w500" segment,
    a no-op against BACKDROP_BASE's "w1280". [] if nothing came back.

    api_key - see get_credits' own docstring."""
    data = _list_request(f"{media_type}/{tmdb_id}/images", api_key=api_key)
    backdrops = (data or {}).get("backdrops") or []
    backdrops.sort(key=lambda b: b.get("vote_average") or 0, reverse=True)
    return [
        {"url": image_url(BACKDROP_BASE, b['file_path']), "thumbnail_url": image_url(_BACKDROP_THUMB_BASE, b['file_path'])}
        for b in backdrops[:limit]
        if b.get("file_path")
    ]


_PROVIDER_BUNDLE_NAME_MARKERS = ("channel", "with ads")  # see watch_provider_catalog's own docstring

# TMDB lists every plan and every storefront a service is sold through as its
# own "provider" - "Paramount Plus", "Paramount Plus Premium", "Paramount Plus
# Essential", "Paramount Plus Apple TV Channel" - which is the same service to
# anyone choosing where to watch. provider_family() names the service; the
# catalog and a title's "Where to watch" show it once.
_PROVIDER_CHANNEL_SUFFIX = re.compile(
    r"\s+(?:amazon|apple tv|roku premium|roku|hulu|youtube|prime video)\s+channel$", re.IGNORECASE
)
_PROVIDER_TIER_SUFFIX = re.compile(r"\s+(?:premium plus|premium|essentials?|basic|standard)$", re.IGNORECASE)
# A tier word that is really a different product, so not a plan of the plain service.
_PROVIDER_NOT_A_TIER = frozenset({"youtube premium"})


def provider_family(name):
    """The service behind a TMDB provider name: "Paramount Plus Premium" and
    "Paramount Plus Apple TV Channel" -> "Paramount Plus", "Peacock Premium
    Plus" -> "Peacock". A name with no plan or storefront suffix comes back
    unchanged."""
    base = (name or "").strip()
    if base.lower() in _PROVIDER_NOT_A_TIER:
        return base
    base = _PROVIDER_CHANNEL_SUFFIX.sub("", base)
    while True:
        stripped = _PROVIDER_TIER_SUFFIX.sub("", base)
        if not stripped or stripped == base:
            return base
        base = stripped


def provider_key(name):
    """What makes two provider names the same service: the family name, case-
    and spacing-insensitive, with "+" read as "Plus" ("Paramount+" is "Paramount
    Plus")."""
    return " ".join(provider_family(name).lower().replace("+", " plus ").split())


def provider_ids_of(provider):
    """Every TMDB provider id behind one catalog entry (an entry made before
    grouping existed has just its own "id")."""
    return list(provider.get("ids") or [provider["id"]])


def expand_provider_ids(selected_ids, catalog):
    """The ids to send TMDB for a picked set of providers: each pick stands for
    its whole service (every plan), whichever of its ids was stored. An id the
    catalog doesn't know is kept as it is."""
    by_member = {}
    for provider in catalog or []:
        ids = provider_ids_of(provider)
        for member in ids:
            by_member[member] = ids
    expanded = []
    for picked in selected_ids or []:
        for provider_id in by_member.get(picked, [picked]):
            if provider_id not in expanded:
                expanded.append(provider_id)
    return expanded


def watch_provider_catalog(media_type, region="US", api_key=None):
    """[{"id", "name", "logo_url"}, ...] TMDB's streaming-provider catalog
    for a region, sorted by TMDB's own display_priority (most prominent/
    popular first) - Settings' provider-preference chip picker and
    Discover's own provider filter. Unlike get_watch_providers above
    (per-title availability), this is the full regional catalog, used to
    populate a *filter* rather than to show what's available on one
    title - same "thin wrapper over _list_request" shape as genres().

    TMDB's raw regional catalog is mostly not standalone apps - it's
    padded with a given service resold as a bundle/add-on through another
    storefront ("Starz Amazon Channel", "AMC+ Apple TV Channel", ...) and
    ad-supported tiers of a service already listed plainly ("Amazon Prime
    Video with Ads" alongside "Amazon Prime Video") - noise a filter
    picker doesn't need duplicated. TMDB has no clean "is a bundle" flag,
    so these are dropped by a name-pattern heuristic instead - the
    accepted trade-off is a real provider whose only name happens to
    contain "Channel" would be dropped too, in exchange for the list
    fitting on screen instead of running to 100+ entries.

    api_key - see get_credits' own docstring."""
    data = _list_request(f"watch/providers/{media_type}", {"watch_region": region}, api_key=api_key)
    results = sorted(data.get("results") or [], key=lambda p: p.get("display_priority", 999))
    families = {}  # provider_key(name) -> its entry, in priority order
    for p in results:
        provider_id = p.get("provider_id")
        name = p.get("provider_name")
        if not provider_id or not name:
            continue
        lowered = name.lower()
        if any(marker in lowered for marker in _PROVIDER_BUNDLE_NAME_MARKERS):
            continue
        family = provider_family(name)
        logo_path = p.get("logo_path")
        key = provider_key(name)
        entry = families.get(key)
        if entry is None:
            families[key] = {
                "id": provider_id, "ids": [provider_id], "name": family,
                "logo_url": image_url(PROFILE_BASE, logo_path) if logo_path else None,
            }
            continue
        entry["ids"].append(provider_id)
        # The plain service's own id and logo stand for the group when it is listed.
        if name.strip() == family:
            entry["id"] = provider_id
            entry["name"] = family
            if logo_path:
                entry["logo_url"] = image_url(PROFILE_BASE, logo_path)
    return list(families.values())


# --- Person detail page (tracker/views.person_detail) -------------------

CREDIT_CAP = 60  # public - views.person_detail surfaces this in the stats card's cap tooltip


def get_person_details(person_id, api_key=None):
    """{"id", "name", "biography", "birthday", "deathday",
    "place_of_birth", "profile_url", "known_for_department"} or None if
    nothing came back (no api key, bad id, network error) - same failure
    convention as get_collection_details/get_season_details above.

    api_key - see get_credits' own docstring; views.person_detail fires
    this and get_person_credits from one shared worker pool."""
    data = _list_request(f"person/{person_id}", api_key=api_key)
    if not data or data.get("id") is None:
        return None
    profile_path = data.get("profile_path")
    return {
        "id": data["id"],
        "name": data.get("name") or "",
        "biography": data.get("biography") or "",
        "birthday": data.get("birthday"),
        "deathday": data.get("deathday"),
        "place_of_birth": data.get("place_of_birth"),
        "profile_url": image_url(PROFILE_BASE, profile_path) if profile_path else None,
        "known_for_department": data.get("known_for_department"),
    }


def _normalize_credit(item):
    """Same normalized shape _normalize_result produces (tmdb_id,
    media_type, name, year, poster_url, vote_average - so these render
    through discover_tile.html exactly like "if you like this" does),
    plus release_date/vote_count kept for get_person_credits' own
    sort/cap use - discover_tile.html ignores keys it doesn't read.
    Reads media_type off the credit item itself rather than taking a
    single passed-in value, since a person's combined_credits response
    mixes movie and tv entries in one list."""
    media_type = item.get("media_type") or "movie"
    is_movie = media_type == "movie"
    date = item.get("release_date") if is_movie else item.get("first_air_date")
    poster_path = item.get("poster_path")
    return {
        "tmdb_id": item.get("id"),
        "media_type": media_type,
        "name": (item.get("title") if is_movie else item.get("name")) or "Untitled",
        "year": date[:4] if date else None,
        "release_date": date,
        "poster_url": image_url(IMAGE_BASE, poster_path) if poster_path else None,
        "vote_average": item.get("vote_average"),
        "vote_count": item.get("vote_count") or 0,
        # The person page's own columns: what TMDB currently ranks them by,
        # the part they played (cast: character) or the job they held (crew),
        # and how many episodes a TV credit covers.
        "popularity": item.get("popularity") or 0,
        "character": (item.get("character") or "").strip(),
        "job": (item.get("job") or "").strip(),
        "episode_count": item.get("episode_count") or 0,
    }


def get_person_credits(person_id, api_key=None):
    """{"acting": [...], "directing": [...], "production": [...],
    "writing": [...]} - each a list of normalized credit dicts (see _normalize_credit), deduped by
    tmdb_id within its own section (a person can hold two crew jobs on
    one title - e.g. Writer + Story - which would otherwise list the
    same poster twice) and capped to the CREDIT_CAP most-notable
    credits (TMDB's own vote_count, highest first) per section - a
    prolific person's full combined_credits can run past 200 entries,
    and matching each against the local library costs one query per
    credit (see selectors.discover_action_context's own docstring for
    why that's not batched), so capping keeps one page load's query
    count bounded. Scoped to just these four departments - TMDB's
    combined_credits crew list spans many more (Sound,
    Editing...) that this page doesn't surface. Every section is []
    rather than missing when there's nothing, so callers don't need an
    extra "credits is None" branch on top of "list is empty".

    api_key - see get_credits' own docstring."""
    data = _list_request(f"person/{person_id}/combined_credits", api_key=api_key)
    cast = (data or {}).get("cast") or []
    crew = (data or {}).get("crew") or []

    def dedupe_and_cap(items):
        seen = {}
        for item in items:
            # Same title under the same department twice (two crew jobs, or
            # one actor playing two parts): one tile, every role named.
            key = (item["media_type"], item["tmdb_id"])
            first = seen.setdefault(key, item)
            if first is not item:
                for field in ("character", "job"):
                    if item[field] and item[field] not in first[field].split(" / "):
                        first[field] = f"{first[field]} / {item[field]}" if first[field] else item[field]
        ordered = sorted(seen.values(), key=lambda c: c["vote_count"], reverse=True)
        return ordered[:CREDIT_CAP]

    return {
        "acting": dedupe_and_cap([_normalize_credit(c) for c in cast]),
        "directing": dedupe_and_cap([_normalize_credit(c) for c in crew if c.get("department") == "Directing"]),
        "production": dedupe_and_cap([_normalize_credit(c) for c in crew if c.get("department") == "Production"]),
        "writing": dedupe_and_cap([_normalize_credit(c) for c in crew if c.get("department") == "Writing"]),
    }
