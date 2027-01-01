"""Nuvio Cloud sync - email/password auth against Nuvio's undocumented
backend at api.nuvio.tv, used to pull a profile's own watch history and
continue-watching progress. Nuvio has no public developer API; this
module is built from a third-party open-source reference implementation
(github.com/ellite/scrob's backend/core/nuvio.py and
backend/tests/test_nuvio.py, read directly), not official docs, and is
unverified against a live account from this environment - same honesty
bar as this repo's own Simkl integration (see simkl.py's docstring).

CONFIRMED (read directly from scrob's source/tests):
- api.nuvio.tv is a Supabase backend - /auth/v1/token (Supabase Auth) and
  /rest/v1/rpc/{fn} (PostgREST RPC) are Supabase's standard URL shapes,
  not a bespoke API.
- PUBLISHABLE_KEY below is a constant baked into the Nuvio app itself
  (Supabase's "publishable key" concept), not a per-user secret - unlike
  Trakt/Simkl, there's no server-owner setup step: every profile can
  connect immediately.
- Sign-in: POST /auth/v1/token?grant_type=password,
  {"email", "password"} -> {"access_token", "refresh_token", "expires_in"}.
- Refresh: POST /auth/v1/token?grant_type=refresh_token,
  {"refresh_token"} -> same shape. Supabase rotates the refresh token on
  every use - the caller (tasks.sync_nuvio_history) must persist the new
  one immediately or the *next* sync fails.
- sync_pull_profiles (no params) returns a profile list; the only
  confirmed field is "profile_index" (int), and it - not some other id -
  is what every other RPC's p_profile_id parameter expects (confirmed:
  scrob's validate_connection compares
  int(profile.get("profile_index") or 0) == profile_id, and its pull
  functions pass that same profile_id straight through as p_profile_id).
- sync_pull_watched_items: {"p_profile_id", "p_page", "p_page_size": 500}
  (page-number pagination).
- sync_pull_watch_progress: {"p_profile_id", "p_limit": 200} - no
  p_offset. scrob has a regression test specifically because passing one
  404s the real API.
- content_id shapes seen in scrob's fixtures: "tmdb:550" (TMDB id) or a
  bare/prefixed IMDb id ("tt0137523", or "tt0903747:1:1" =
  imdb_id:season:episode for an episode).
- content_type values: "movie" and "series" (not "tv"/"show").
- Episode items carry explicit separate "season"/"episode" fields on the
  incoming item too, not only encoded in the id string.
- watched_at is an epoch-millisecond integer, not ISO-8601 like
  Trakt/Simkl/CSV import all use elsewhere in this repo.
- Progress entries carry "position"/"duration" in milliseconds.

INFERRED / not directly confirmed - flagged here rather than guessed
silently:
- Whether a profile dict carries a human-readable name/avatar field
  (scrob's own get_profiles() returns the raw dicts unfiltered). The
  connect UI tries profile.get("name"), falling back to "Profile N".
- Whether sync_pull_watched_items' pagination terminates on an empty/
  short page or a total-count field - assumed "stop on a short page",
  same pattern trakt.fetch_history's own pagination loop already uses.
- Full field completeness of a watched/progress item beyond scrob's
  fixtures (e.g. whether a title/year ever accompanies an item). Where
  this is wrong, upsert_history_items/upsert_progress_items skip the
  unparseable item rather than raise (mirrors how trakt.py's own
  upsert_history_items already skips items missing expected keys), and
  whatever real failure does occur is recorded on the sync's SyncLog row
  (via tasks._run_sync) - visible in Settings -> Logs, not silent.
"""

import datetime
import logging
import time

import requests
import urllib3

logger = logging.getLogger(__name__)

# Waits before the second and third attempt of a request that failed in a way
# worth retrying (see _post) - long enough for a passing DNS or network blip.
_RETRY_DELAYS = (2, 5)
_TIMEOUT = 15

DEFAULT_URL = "https://api.nuvio.tv"
PUBLISHABLE_KEY = "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
_PAGE_SIZE = 500
# When Nuvio answers 429 ("too many requests"), Spool stops and waits at
# least this long, or longer if Retry-After says so (0.220.1). Nuvio
# publishes no limits, so Spool stays well clear of them.
MIN_BREAK_SECONDS = 15 * 60
BREAK_MESSAGE = "Nuvio asked for a break, Spool carries on later."


class NuvioRateLimited(requests.HTTPError):
    """Nuvio answered 429. Nothing is retried in a loop: the caller stops,
    and the job carries on after retry_after seconds from where it was (the
    send ledgers know what already went)."""

    def __init__(self, retry_after, response=None):
        super().__init__(BREAK_MESSAGE, response=response)
        self.retry_after = retry_after


class NuvioEmptyAnswer(ValueError):
    """A read that came back 2xx with nothing in it: there is no data to go
    on, so it is an error (a write with an empty answer is a success)."""


def _retry_after(resp):
    """Seconds to wait after a 429: Retry-After (seconds or an HTTP date),
    never less than MIN_BREAK_SECONDS."""
    from email.utils import parsedate_to_datetime

    raw = (getattr(resp, "headers", None) or {}).get("Retry-After") or ""
    seconds = 0
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        try:
            when = parsedate_to_datetime(raw)
            seconds = when.timestamp() - time.time()
        except (TypeError, ValueError, IndexError, OverflowError):
            seconds = 0
    return int(max(seconds, MIN_BREAK_SECONDS))


def _check(resp):
    if resp.status_code == 429:
        raise NuvioRateLimited(_retry_after(resp), response=resp)
    resp.raise_for_status()


def pause():
    """A short pause between pages and batches (settings.NUVIO_PAUSE_SECONDS),
    so Spool never sends Nuvio a burst of requests."""
    from django.conf import settings

    seconds = getattr(settings, "NUVIO_PAUSE_SECONDS", 1.0)
    if seconds:
        time.sleep(seconds)


# SPL-62: how far apart the add-on's and Nuvio's times for one watch may be.
ADDON_SAME_WATCH = datetime.timedelta(hours=6)


def _base():
    """api.nuvio.tv, or a fake Nuvio on a test stack (settings.NUVIO_API_URL)."""
    from django.conf import settings

    return (getattr(settings, "NUVIO_API_URL", "") or DEFAULT_URL).rstrip("/")


def _public_headers():
    return {"apikey": PUBLISHABLE_KEY, "Content-Type": "application/json"}


def _auth_headers(access_token):
    return {**_public_headers(), "Authorization": f"Bearer {access_token}"}


def _never_connected(exc):
    """True when the request certainly never reached Nuvio: the name didn't
    resolve, or no connection could be opened. A connection that broke after
    that is not counted - the request may have been acted on."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    if isinstance(exc, requests.ConnectionError) and exc.args:
        reason = getattr(exc.args[0], "reason", None)
        return isinstance(reason, urllib3.exceptions.NewConnectionError)  # NameResolutionError is one
    return False


def _post(url, read_only=False, **kwargs):
    """requests.post with a couple of retries for brief failures. A request
    that never connected is always safe to send again. One that connected and
    then timed out is only retried when it just reads (read_only): the sign-in
    refresh must not be, because Nuvio replaces the refresh token on every use
    and the first try may already have spent it."""
    for delay in (*_RETRY_DELAYS, None):
        try:
            return requests.post(url, timeout=_TIMEOUT, **kwargs)
        except requests.RequestException as exc:
            retryable = _never_connected(exc) or (read_only and isinstance(exc, requests.ReadTimeout))
            if delay is None or not retryable:
                raise
            logger.warning("Nuvio request failed (%s), trying again in %ss", type(exc).__name__, delay)
            time.sleep(delay)


def sign_in(email, password):
    resp = _post(
        f"{_base()}/auth/v1/token",
        params={"grant_type": "password"},
        headers=_public_headers(),
        json={"email": email, "password": password},
    )
    _check(resp)
    return resp.json()


def refresh_access_token(refresh_token):
    resp = _post(
        f"{_base()}/auth/v1/token",
        params={"grant_type": "refresh_token"},
        headers=_public_headers(),
        json={"refresh_token": refresh_token},
    )
    _check(resp)
    return resp.json()


# The only writes Spool ever makes to Nuvio: adding. Nothing in Nuvio is
# ever deleted or changed by Spool (SPL-56/57/58); a function that isn't a
# read or one of these is refused before any request is made.
WRITE_FUNCTIONS = frozenset({"sync_push_watched_items", "sync_push_library_items"})


def _rpc(function_name, access_token, params=None):
    # Reads: sync_pull_* and (SPL-61) the change feeds' sync_get_*_cursor.
    is_read = function_name.startswith("sync_pull_") or (
        function_name.startswith("sync_get_") and function_name.endswith("_cursor")
    )
    if not is_read and function_name not in WRITE_FUNCTIONS:
        raise ValueError(f"Spool does not call {function_name} on Nuvio")
    # A read that timed out can be asked again; a write is not retried after
    # it reached Nuvio (it may have been applied).
    resp = _post(
        f"{_base()}/rest/v1/rpc/{function_name}",
        read_only=is_read,
        headers=_auth_headers(access_token),
        json=params or {},
    )
    _check(resp)
    if function_name in WRITE_FUNCTIONS:
        # Nuvio's write functions answer 2xx with an empty body (0.220.1):
        # the status is the answer. Whatever body there is isn't needed.
        return []
    if not (resp.content or b"").strip():
        raise NuvioEmptyAnswer(f"Nuvio gave an empty answer to {function_name}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise NuvioEmptyAnswer(f"Nuvio's answer to {function_name} could not be read") from exc
    if function_name.startswith("sync_get_"):
        return data  # a single value (the feed's position)
    return data if isinstance(data, list) else []


def get_profiles(access_token):
    return _rpc("sync_pull_profiles", access_token)


def authenticate(email, password):
    """Sign in + fetch profiles in one call - the connect view's happy
    path (see views.nuvio_connect_submit). The password is used here and
    nowhere else; only the resulting refresh_token is ever persisted."""
    session = sign_in(email, password)
    profiles = get_profiles(session["access_token"])
    return session, profiles


def fetch_watched_items(access_token, profile_id, page_size=_PAGE_SIZE, max_pages=200, gentle=True):
    """Pages sync_pull_watched_items until a short/empty page. max_pages
    is a hard safety bound (200 * 500 = 100k items) so an unexpected
    pagination signal can't turn this into a truly unbounded loop inside
    a background worker - same reasoning as trakt.fetch_history's own
    max_pages bound."""
    items = []
    page = 1
    while page <= max_pages:
        if page > 1 and gentle:
            pause()
        batch = _rpc(
            "sync_pull_watched_items", access_token,
            {"p_profile_id": profile_id, "p_page": page, "p_page_size": page_size},
        )
        if not batch:
            break
        items.extend(batch)
        if len(batch) < page_size:
            break
        page += 1
    return items


def push_watched_items(access_token, profile_id, items, origin_client_id):
    """Adds watched items to a Nuvio profile (sync_push_watched_items, as
    Nuvio's own apps call it: p_profile_id, p_items, p_origin_client_id).
    items: [{content_id, content_type "movie"|"series", title, season,
    episode, watched_at (epoch ms)}]. Nuvio keeps one item per content_id
    (and season/episode), so sending one that is there already adds
    nothing - Spool only ever sends ones that are missing."""
    return _rpc(
        "sync_push_watched_items", access_token,
        {"p_profile_id": profile_id, "p_items": items, "p_origin_client_id": origin_client_id},
    )


# SPL-61: Nuvio's change feeds, as its own apps read them.
DELTA_FUNCTIONS = {
    "watched": ("sync_get_watched_items_delta_cursor", "sync_pull_watched_items_delta"),
    "progress": ("sync_get_watch_progress_delta_cursor", "sync_pull_watch_progress_delta"),
}
DELTA_LIMIT = 900


class DeltaUnusable(Exception):
    """The change feed said something Spool can't trust; read everything."""


def _as_event_id(value):
    if isinstance(value, list) and len(value) == 1:  # a scalar RPC may come back wrapped
        value = value[0]
    if isinstance(value, dict) and len(value) == 1:
        value = next(iter(value.values()))
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise DeltaUnusable(f"not an event id: {value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise DeltaUnusable(f"not an event id: {value!r}") from None
    if number < 0:
        raise DeltaUnusable(f"not an event id: {value!r}")
    return number


def fetch_delta_cursor(access_token, profile_id, kind):
    """Where the change feed is now (the latest event id)."""
    return _as_event_id(_rpc(DELTA_FUNCTIONS[kind][0], access_token, {"p_profile_id": profile_id}))


def fetch_changes(access_token, profile_id, kind, since, max_pages=200):
    """The changes after event `since`: (upserted rows, new cursor). Removal
    events are left out - Spool never deletes anything because of them.
    Raises DeltaUnusable when the feed looks wrong (events out of order or
    not after `since`, or more pages than any real gap)."""
    rows, cursor = [], since
    for page in range(max_pages):
        if page:
            pause()  # gentle with Nuvio between pages (0.220.1)
        batch = _rpc(
            DELTA_FUNCTIONS[kind][1], access_token,
            {"p_profile_id": profile_id, "p_since_event_id": cursor, "p_limit": DELTA_LIMIT},
        )
        if not isinstance(batch, list):
            raise DeltaUnusable(f"{kind} changes: not a list")
        for event in batch:
            if not isinstance(event, dict):
                raise DeltaUnusable(f"{kind} changes: not an event")
            event_id = _as_event_id(event.get("event_id"))
            if event_id <= cursor:
                raise DeltaUnusable(f"{kind} changes: event {event_id} is not after {cursor}")
            cursor = event_id
            if str(event.get("operation") or "upsert").lower() != "delete":
                rows.append(event)
        if len(batch) < DELTA_LIMIT:
            return rows, cursor
    raise DeltaUnusable(f"{kind} changes: more than {max_pages} pages")


def fetch_library(access_token, profile_id, page_size=_PAGE_SIZE, max_pages=200, gentle=True):
    """The Nuvio profile's library (sync_pull_library, p_limit/p_offset),
    paged until a short page; max_pages bounds it like fetch_watched_items."""
    items = []
    for page in range(max_pages):
        if page and gentle:
            pause()
        batch = _rpc(
            "sync_pull_library", access_token,
            {"p_profile_id": profile_id, "p_limit": page_size, "p_offset": page * page_size},
        )
        if not batch:
            break
        items.extend(batch)
        if len(batch) < page_size:
            break
    return items


def push_library_items(access_token, profile_id, items, origin_client_id):
    """Adds items to a Nuvio profile's library (sync_push_library_items:
    p_profile_id, p_items, p_origin_client_id). Nuvio's apps send only the
    items that changed and remove with a separate call, which Spool never
    makes; Spool sends only items a fresh read showed are not there."""
    return _rpc(
        "sync_push_library_items", access_token,
        {"p_profile_id": profile_id, "p_items": items, "p_origin_client_id": origin_client_id},
    )


def fetch_watch_progress(access_token, profile_id, limit=200):
    # No p_offset - confirmed via scrob's own regression test that
    # passing one 404s the real API.
    return _rpc("sync_pull_watch_progress", access_token, {"p_profile_id": profile_id, "p_limit": limit})


_ACTIVITY_TIME_KEYS = ("last_watched", "last_watched_at", "lastWatched", "updated_at")


def _item_activity_time(item):
    """When Nuvio says the item was last played (an epoch-millisecond number
    or an ISO string), as an aware datetime, or None when the item carries no
    usable time. Used to order Continue Watching by when something was really
    watched instead of when a sync happened to notice."""
    import datetime

    from django.utils import timezone
    from django.utils.dateparse import parse_datetime

    for key in _ACTIVITY_TIME_KEYS:
        value = item.get(key)
        moment = None
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value > 0:
            try:
                moment = datetime.datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=datetime.timezone.utc)
            except (OverflowError, OSError, ValueError):
                moment = None
        elif isinstance(value, str):
            try:
                moment = parse_datetime(value)
            except ValueError:
                moment = None
            if moment is not None and timezone.is_naive(moment):
                moment = timezone.make_aware(moment, datetime.timezone.utc)
        if moment is not None and moment <= timezone.now() + datetime.timedelta(minutes=5):
            return moment
    return None


def _parse_content_id(content_id):
    """content_id shapes confirmed from scrob's fixtures: "tmdb:550"
    (TMDB id), "tt0137523" (bare IMDb id, movie), "tt0903747:1:1"
    (imdb_id:season:episode). Returns {"tmdb_id": int|None,
    "imdb_id": str|None, "season": int|None, "episode": int|None} -
    unrecognized shapes return all-None."""
    empty = {"tmdb_id": None, "imdb_id": None, "season": None, "episode": None}
    content_id = (content_id or "").strip()
    if content_id.startswith("tmdb:"):
        rest = content_id[len("tmdb:") :]
        return {**empty, "tmdb_id": int(rest)} if rest.isdigit() else empty
    if content_id.startswith("tt"):
        parts = content_id.split(":")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            return {**empty, "imdb_id": parts[0], "season": int(parts[1]), "episode": int(parts[2])}
        return {**empty, "imdb_id": parts[0]}
    return empty


def _get_or_create_title(media_type, content_id, name_hint="", year_hint=None):
    """Matching preference: an existing title already synced from this
    exact content_id (resync dedup) > an existing title already matched to
    the same resolved TMDB id, regardless of which provider found it first
    (a title tracked via Trakt/Simkl/CSV import before Nuvio was ever
    connected must reuse that same Title, not fork a duplicate - this bit
    was missing until a real account hit it: every movie already tracked
    elsewhere got a second, Nuvio-only Title with its own WatchEvent, which
    is why the *original* Title kept showing "not watched" on Movies & TV
    while History showed two entries for the same movie at the identical
    watched_at) > a direct TMDB id lookup (when content_id is "tmdb:"-
    prefixed - more reliable than a fuzzy search, since it's a confirmed id
    rather than a guess) > a TMDB find-by-imdb lookup (bare/prefixed imdb
    ids) > a fuzzy title/year search (only possible if the item happened to
    carry a name) > a bare Title with no TMDB match at all. Whatever gets
    created/matched has external_ids["nuvio"] set to this content_id, so
    disconnect_and_wipe_provider's title__external_ids__nuvio filter
    works the same way it already does for trakt/simkl.

    Thin wrapper over tracker.title_matching.apply_title_match - see
    trakt.py's own _get_or_create_title docstring for why this logic
    lives there now, shared across Trakt/Simkl/Nuvio and the Import
    Review pipeline's commit step. content_id doubles as Nuvio's own
    provider id; its embedded tmdb/imdb id (if any) is parsed here first
    since that parsing is Nuvio-specific, not part of the shared match."""
    from tracker.title_matching import apply_title_match

    parsed = _parse_content_id(content_id)
    return apply_title_match(
        media_type, "nuvio", content_id,
        name=name_hint or None, year=year_hint,
        tmdb_id=parsed["tmdb_id"], imdb_id=parsed["imdb_id"],
        prefer_resolved_name=True, require_details_for_tmdb_id=True,
    )


def _season_episode(item, parsed):
    season = item.get("season") if item.get("season") is not None else parsed["season"]
    episode = item.get("episode") if item.get("episode") is not None else parsed["episode"]
    return season, episode


def normalize_history_item(item, index):
    """Converts one fetch_watched_items() item into the common Import
    Review candidate shape (see tracker/import_pipeline.py's own module
    docstring) - mirrors upsert_history_items' own field extraction/
    validation (content_id present, watched_at a numeric ms-epoch,
    content_type movie/series, a TV item needs a resolvable season/
    episode), so scan and routine sync agree on which raw items are
    valid.

    Deliberately does NOT apply upsert_history_items' own anime season/
    episode reconciliation (episode_matching.resolve_episode_season) -
    that step needs the matched Title (to check media_type/tmdb_id),
    which import_pipeline.scan_normalized_items only resolves in a later
    batched pass, not per item. In the narrow case that step exists for
    (a title already reclassified ANIME, with a TMDB season-count/MAL
    relation-chain remap), the review page can show an as-reported
    season/episode rather than the reconciled one - commit still applies
    the exact same reconciliation upsert_history_items always has via
    its own call, so what actually gets written is unaffected; only the
    review page's own preview label could differ from it in that one
    case. A known, narrow limitation - not a duplicate/data-loss risk,
    since a mismatch here only ever means "commit resolves to a
    different, still-correct episode than what review displayed"."""
    import datetime

    from tracker.models import MediaType

    content_id = item.get("content_id")
    source_row = content_id or index
    watched_at_ms = item.get("watched_at")
    if not content_id:
        return _history_item_error(source_row, "missing content_id")
    if not isinstance(watched_at_ms, (int, float)):
        return _history_item_error(source_row, "missing/invalid watched_at")
    watched_at = datetime.datetime.fromtimestamp(watched_at_ms / 1000, tz=datetime.timezone.utc)

    content_type = item.get("content_type")
    if content_type == "movie":
        media_type = MediaType.MOVIE
    elif content_type == "series":
        media_type = MediaType.TV
    else:
        return _history_item_error(source_row, f"unrecognized content_type {content_type!r}")

    parsed = _parse_content_id(content_id)
    season = episode = None
    if media_type == MediaType.TV:
        season, episode = _season_episode(item, parsed)
        if season is None or episode is None:
            return _history_item_error(source_row, "missing season/episode")

    source_external_ids = {"nuvio": content_id}
    if parsed["tmdb_id"]:
        source_external_ids["tmdb"] = str(parsed["tmdb_id"])
    if parsed["imdb_id"]:
        source_external_ids["imdb"] = parsed["imdb_id"]

    return {
        "media_type": media_type, "title_name": item.get("name") or item.get("title") or "Untitled",
        "year": item.get("year"), "season": season, "episode": episode, "watched_at": watched_at, "rating": None,
        "source_external_ids": source_external_ids, "source_row": source_row, "error": None,
    }


def _history_item_error(source_row, reason):
    return {
        "media_type": None, "title_name": f"Nuvio item {source_row}", "year": None, "season": None,
        "episode": None, "watched_at": None, "rating": None, "source_external_ids": {},
        "source_row": source_row, "error": reason,
    }


def upsert_history_items(profile, items, labels_out=None):
    """items: raw dicts from fetch_watched_items(). Returns the count of
    newly created WatchEvent rows - existing ones (same profile, title,
    episode, watched_at) are left alone, same dedup key
    trakt.py/simkl.py's own upsert_history_items already use. Items
    missing what's needed to place them (no content_id, no parseable
    watched_at, unrecognized content_type, a TV item with no resolvable
    season/episode) are skipped, not fatal - see module docstring.

    labels_out: same optional label-collecting list as trakt.py's own
    upsert_history_items."""
    import datetime

    from tracker import completion, recommendations, rewatches
    from tracker.models import Episode, MediaType, Title, WatchEvent

    created = 0
    touched_movies = set()
    touched_shows = set()
    touched_watch_keys = set()
    for item in items:
        content_id = item.get("content_id")
        watched_at_ms = item.get("watched_at")
        if not content_id or not isinstance(watched_at_ms, (int, float)):
            continue
        watched_at = datetime.datetime.fromtimestamp(watched_at_ms / 1000, tz=datetime.timezone.utc)

        content_type = item.get("content_type")
        if content_type == "movie":
            media_type = MediaType.MOVIE
        elif content_type == "series":
            media_type = MediaType.TV
        else:
            continue

        parsed = _parse_content_id(content_id)
        name_hint = item.get("name") or item.get("title") or ""
        title = _get_or_create_title(media_type, content_id, name_hint, item.get("year"))

        episode = None
        if media_type == MediaType.TV:
            season, episode_num = _season_episode(item, parsed)
            if season is None or episode_num is None:
                continue
            from tracker import episode_matching

            reported = (season, episode_num)
            season, episode_num = episode_matching.resolve_episode_season(
                title, title.external_ids.get("tmdb"), season, episode_num
            )
            episode, _ = Episode.objects.get_or_create(title=title, season=season, episode=episode_num)
            if (season, episode_num) != reported:
                # Watches synced before the reconciliation knew how to place
                # this season sit on an orphan Episode (History shows them,
                # the title page can't) - move them onto the real one
                # rather than leaving a duplicate beside the new row.
                orphan = Episode.objects.filter(title=title, season=reported[0], episode=reported[1]).first()
                if orphan is not None:
                    moved = WatchEvent.objects.filter(
                        profile=profile, title=title, episode=orphan, watched_at=watched_at
                    ).exclude(
                        id__in=WatchEvent.objects.filter(
                            profile=profile, title=title, episode=episode, watched_at=watched_at
                        ).values("id")
                    )
                    if moved.update(episode=episode):
                        touched_watch_keys.add((title.id, episode.id))
                    WatchEvent.objects.filter(
                        profile=profile, title=title, episode=orphan, watched_at=watched_at
                    ).delete()
                    if not WatchEvent.objects.filter(episode=orphan).exists():
                        orphan.delete()
            touched_shows.add(title.id)
        else:
            touched_movies.add(title.id)

        existing = WatchEvent.objects.filter(
            profile=profile, title=title, episode=episode, watched_at=watched_at
        ).first()
        if existing is None:
            # SPL-62: the add-on logs a watch as it ends; Nuvio's own record
            # of it says a slightly different time. Nuvio keeps one watched
            # item per movie/episode, so a Nuvio watch of the same one within
            # ADDON_SAME_WATCH is that watch: it takes Nuvio's time.
            existing = WatchEvent.objects.filter(
                profile=profile, title=title, episode=episode, source=WatchEvent.Source.NUVIO,
                watched_at__gt=watched_at - ADDON_SAME_WATCH, watched_at__lt=watched_at + ADDON_SAME_WATCH,
            ).first()
            if existing is not None and existing.watched_at != watched_at:
                existing.watched_at = watched_at
                existing.save(update_fields=["watched_at"])
        if existing is None:
            # Nuvio keeps times to the millisecond: a watch Spool sent there
            # (SPL-56) comes back up to a millisecond off. The same title and
            # episode within a second is that same watch, not a new one.
            existing = WatchEvent.objects.filter(
                profile=profile, title=title, episode=episode,
                watched_at__gt=watched_at - datetime.timedelta(seconds=1),
                watched_at__lt=watched_at + datetime.timedelta(seconds=1),
            ).first()
        if existing is None:
            WatchEvent.objects.create(
                profile=profile, title=title, episode=episode, watched_at=watched_at,
                source=WatchEvent.Source.NUVIO,
            )
            created += 1
            if labels_out is not None:
                labels_out.append(title.name if episode is None else f"{title.name} S{episode.season}E{episode.episode}")
            touched_watch_keys.add((title.id, episode.id if episode else None))
        elif not existing.source and not existing.push_records.filter(provider="nuvio").exists():
            # (A watch Spool itself sent to Nuvio keeps its own source.)
            # A full read (the first sync, or a fall-back one - since
            # SPL-61 later syncs read only Nuvio's changes) sees every
            # Nuvio watch, so this branch is how rows
            # logged before the source field existed - or ones a different
            # importer happened to log first, same dedup key and all -
            # get backfilled with the marker on the next sync, without a
            # one-off migration/management command.
            existing.source = WatchEvent.Source.NUVIO
            existing.save(update_fields=["source"])

    for title_id, episode_id in touched_watch_keys:
        rewatches.recompute_is_rewatch(
            profile, Title.objects.get(id=title_id), Episode.objects.get(id=episode_id) if episode_id else None
        )

    for title in Title.objects.filter(id__in=touched_movies):
        completion.update_movie_runtime(title)
        completion.sync_watchlist_removal(profile, title)
        recommendations.mark_title_watched(profile, title)
    for title in Title.objects.filter(id__in=touched_shows):
        completion.sync_show_completion(profile, title)
        completion.sync_watchlist_removal(profile, title)
        recommendations.mark_title_watched(profile, title)

    return created


NEAR_COMPLETE_REMAINING_MS = 120_000  # 2 minutes


def _is_near_complete(item):
    position_ms, duration_ms = item.get("position"), item.get("duration")
    return (
        isinstance(position_ms, (int, float))
        and isinstance(duration_ms, (int, float))
        and duration_ms > 0
        and (duration_ms - position_ms) <= NEAR_COMPLETE_REMAINING_MS
    )


def _collapse_series_items(items):
    """Nuvio keeps one progress entry per episode, Spool one row per show, so a
    show with several entries (S1E8 and an older S1E6) would have each
    overwrite the row in turn and leave the oldest one standing. Keeps one entry
    per show: the most recently played one that is still in progress, or, when
    every entry is finished, the most recently played of those. Movies and
    entries without an id pass through unchanged."""
    best = {}
    out = []
    for item in items:
        content_id = item.get("content_id")
        if item.get("content_type") != "series" or not content_id:
            out.append(item)
            continue
        played = _item_activity_time(item)
        rank = (not _is_near_complete(item), played.timestamp() if played else 0)
        if content_id not in best or rank > best[content_id][0]:
            best[content_id] = (rank, item)
    return out + [item for _, item in best.values()]


def upsert_progress_items(profile, items):
    """items: raw dicts from fetch_watch_progress(). Returns the count of
    WatchProgress rows written WATCHING (created or updated) - keyed by
    (profile, title), same as unique_progress_per_profile_title already
    enforces. position/duration are milliseconds (see module docstring);
    only position is stored - WatchProgress has no duration field, the
    app derives % complete from Title/Episode.runtime_minutes elsewhere.
    Unparseable items are skipped, not fatal.

    An item within NEAR_COMPLETE_REMAINING_MS of its own duration is
    treated as finished rather than upserted as WATCHING - confirmed
    against a real synced account that Nuvio's own "continue watching"
    feed can keep reporting something as in-progress indefinitely once
    actually finished (many players never clear a completed entry from
    that list on their own), which without this would re-appear as
    "0 min left"/"1 min left" in the Dashboard's Watching tab
    (selectors.continue_watching) on every single sync instead of ever
    settling. Marked COMPLETED (same status sync_show_completion already
    uses for a finished show) rather than deleted, so there's still a
    record of it - continue_watching() only ever surfaces status=WATCHING
    rows, so this alone is enough to drop it out of Watching. Only ever
    updates an *existing* WatchProgress row already matched by
    external_ids__nuvio - never creates a Title/Episode just to
    immediately discard it for something that was already finished
    before this sync ever saw it. Doesn't touch WatchEvent/history at
    all either way."""
    from django.utils import timezone

    from tracker.models import Episode, MediaType, Title, WatchProgress, external_ids_q

    updated = 0
    for item in _collapse_series_items(items):
        content_id = item.get("content_id")
        position_ms = item.get("position")
        if not content_id or not isinstance(position_ms, (int, float)):
            continue

        content_type = item.get("content_type")
        if content_type == "movie":
            media_type = MediaType.MOVIE
        elif content_type == "series":
            media_type = MediaType.TV
        else:
            continue

        duration_ms = item.get("duration")
        near_complete = (
            isinstance(duration_ms, (int, float))
            and duration_ms > 0
            and (duration_ms - position_ms) <= NEAR_COMPLETE_REMAINING_MS
        )
        if near_complete:
            # Not filtered by media_type - see _get_or_create_title's own
            # resync-dedup lookup for why.
            existing_title = Title.objects.filter(external_ids_q({"nuvio": content_id})).first()
            if existing_title:
                # A show put On hold (SPL-60) keeps that status unless this
                # is a play from after the hold: Nuvio's Continue Watching
                # keeps re-reporting old entries.
                rows = WatchProgress.objects.filter(profile=profile, title=existing_title)
                item_time = _item_activity_time(item)
                if item_time is None:
                    rows = rows.exclude(status=WatchProgress.Status.ON_HOLD)
                else:
                    rows = rows.exclude(status=WatchProgress.Status.ON_HOLD, updated_at__gte=item_time)
                rows.exclude(status=WatchProgress.Status.COMPLETED).update(
                    status=WatchProgress.Status.COMPLETED, status_changed_at=timezone.now()
                )
            continue

        parsed = _parse_content_id(content_id)
        name_hint = item.get("name") or item.get("title") or ""
        title = _get_or_create_title(media_type, content_id, name_hint, item.get("year"))

        current_episode = None
        if media_type == MediaType.TV:
            season, episode_num = _season_episode(item, parsed)
            if season is None or episode_num is None:
                continue
            from tracker import episode_matching

            season, episode_num = episode_matching.resolve_episode_season(
                title, title.external_ids.get("tmdb"), season, episode_num
            )
            current_episode, _ = Episode.objects.get_or_create(title=title, season=season, episode=episode_num)

        position_seconds = int(position_ms / 1000)
        duration_seconds = int(duration_ms / 1000) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None
        item_time = _item_activity_time(item)
        activity_time = item_time or timezone.now()
        row, created = WatchProgress.objects.get_or_create(
            profile=profile, title=title,
            defaults={
                "current_episode": current_episode, "position_seconds": position_seconds,
                "duration_seconds": duration_seconds, "status": WatchProgress.Status.WATCHING,
                "last_activity_at": activity_time,
            },
        )
        if not created and row.status == WatchProgress.Status.ON_HOLD and (
            item_time is None or item_time <= row.updated_at
        ):
            # SPL-60: On hold until a play newer than the hold itself (Nuvio
            # re-reports its Continue Watching entries on every sync).
            continue
        if not created:
            # Only a real change counts as activity (and moves the card up
            # Continue Watching) - re-syncing an unchanged row must not.
            moved = (
                row.position_seconds != position_seconds
                or row.current_episode_id != (current_episode.id if current_episode else None)
                or row.status != WatchProgress.Status.WATCHING
            )
            row.current_episode = current_episode
            row.position_seconds = position_seconds
            row.duration_seconds = duration_seconds or row.duration_seconds
            row.status = WatchProgress.Status.WATCHING
            if moved or (item_time is not None and row.last_activity_at != item_time):
                # An unchanged row also takes Nuvio's own play time, so rows
                # stamped with a sync's time by an older version re-sort once.
                row.last_activity_at = activity_time
            row.save()
        updated += 1
    return updated
