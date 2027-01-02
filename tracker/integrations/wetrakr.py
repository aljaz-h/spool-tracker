"""WeTrakr OAuth2 (PKCE) + history sync.

Written against WeTrakr's public API documentation (https://api.wetrakr.com):
a Trakt-shaped REST API - OAuth2 + PKCE, with its own conventions that this
module follows exactly:

- Every request carries the app's client_id in a `wetrakr-api-key` header
  and `wetrakr-api-version: 1`; a request that acts on a user also carries
  that user's `Authorization: Bearer` token. Without the key header the API
  answers 401 MISSING_API_KEY (_headers adds them all, in one place). A
  descriptive User-Agent is sent too - their edge blocks anonymous HTTP
  library defaults.
- Watched history comes one row per play from
  GET /sync/tracking/watched/history/{movies|episodes}, newest first, at
  most 100 per page, paged with page/limit and X-Pagination-* headers.
  `from_date` limits it to plays added or moved since a date (incremental
  sync). A play carries its own `id` and `watched_at`, and either a compact
  `movie`, or an `episode` (season_number, number) with its `show` nested
  inside - the WeTrakr id is each media object's top-level `id`, and `ids`
  holds only EXTERNAL ids (tmdb, imdb, tvdb, ...). There is no `year`
  field: it is derived from release_date / first_air_date when present, and
  otherwise resolved from TMDB by the title matcher.
- Token exchange needs PKCE (generate_pkce_pair/authorize_url/
  exchange_code); the refresh grant takes only the refresh token and
  rotates it (refresh_access_token's signature still matches trakt.py's, so
  tasks._call_with_refresh works against this module unchanged). Access
  tokens last 7 days, refresh tokens 180.
- Limits (see docs/IMPORTING.md): a daily request quota per connected user
  (free plan 1,000/day, resets at UTC midnight) plus a daily quota for the
  whole app key (a develop key is small - 1,000-2,000/day across every
  connected account). Every answer carries where the account stands
  (X-Quota-*, X-App-Quota-*, X-App-User-Quota-* for the day, RateLimit-*
  for the minute): _request hands them to an on_response callback (see
  limits_from_headers) so tasks.py can slow down before a limit runs out.
  Past a limit the signal is a 429 whose JSON body carries one of
  QUOTA_EXCEEDED / APP_QUOTA_EXCEEDED /
  APP_USER_QUOTA_EXCEEDED (a day-scale ceiling - NOT retried here, raised as
  WeTrakrQuotaError so the caller can pause and resume later) or
  CONCURRENCY_LIMIT (retried once with Retry-After). See tracker/tasks.py's
  quota bookkeeping (_wetrakr_account_budget_ok etc.) and _scan_wetrakr_session.

Checked against the documentation, not yet against a live account: the
network-calling functions here follow the documented contract, and the
pure parsing (upsert_history_items/normalize_history_item) is covered by
unit tests built from the documented response shape. The one thing worth
confirming on first use with real credentials is an actual history page.
"""

import base64
import datetime
import hashlib
import logging
import secrets
import time
from urllib.parse import urlencode

import requests

from tracker import version

logger = logging.getLogger(__name__)

AUTHORIZE_URL = "https://wetrakr.com/oauth/authorize"
TOKEN_URL = "https://api.wetrakr.com/oauth/token"
TOKEN_REFRESH_URL = "https://api.wetrakr.com/oauth/token/refresh"
API_BASE = "https://api.wetrakr.com"
API_VERSION = "1"
DEVICE_CODE_PATH = "/oauth/device/code"
DEVICE_TOKEN_PATH = "/oauth/device/token"
ACTIVATE_URL = "https://wetrakr.com/activate"
# Plays per page: the documented maximum for the regular (non-compact) history.
HISTORY_PAGE_SIZE = 100
# compact=true pages (SPL-64): a few ids and a date per row, up to 5,000 rows
# a page, walked with the `after` cursor (X-Pagination-Next).
COMPACT_PAGE_SIZE = 5000
JOURNAL_PAGE_SIZE = 1000
COMPACT_CURSOR_PREFIX = "compact:"
USER_AGENT = f"Spool/{version.APP_VERSION} (+https://github.com/aljaz-h/spool-tracker)"

# Resumable fetch_history_page walks these two target resources in order -
# see that function's own docstring for why a single cursor string encodes
# both, rather than the caller having to know there are two underlying
# endpoints.
_HISTORY_TARGETS = ("movies", "episodes")


def _url(path):
    """API_BASE + path, or a fake WeTrakr on a test stack
    (settings.WETRAKR_API_URL). Unset, nothing changes."""
    from django.conf import settings

    base = (getattr(settings, "WETRAKR_API_URL", "") or API_BASE).rstrip("/")
    return f"{base}{path}"


def generate_pkce_pair():
    """(code_verifier, code_challenge) for the S256 PKCE method - the
    verifier is stashed in the session by views.oauth_connect and read
    back in oauth_callback to pass through to exchange_code; it's never
    persisted anywhere past that one request/callback round trip."""
    verifier = secrets.token_urlsafe(64)[:128]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authorize_url(redirect_uri, state, client_id, code_challenge):
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def exchange_code(code, redirect_uri, client_id, client_secret, code_verifier):
    resp = requests.post(
        _url("/oauth/token"),
        json={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
        },
        headers=_headers(None, client_id),
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def refusal_detail(error, hide=()):
    """What goes in the log when WeTrakr refuses a sign-in request: the HTTP
    status with WeTrakr's own error name and message ({"error", "message"},
    or OAuth's "error_description"), not just "400 Bad Request". Never the
    URL or the request: any value in `hide` (the code, verifier, secret or
    tokens) is blanked out if WeTrakr echoes it back."""
    response = getattr(error, "response", None)
    if response is None:
        return f"Couldn't reach WeTrakr ({type(error).__name__})."
    try:
        body = response.json()
    except ValueError:
        body = {}
    return describe_refusal(response.status_code, body, hide)


def describe_refusal(status_code, body, hide=()):
    """refusal_detail for an answer already read (poll_device_token's)."""
    if not isinstance(body, dict):
        body = {}
    name = str(body.get("error") or body.get("code") or "").strip()
    message = str(body.get("message") or body.get("error_description") or "").strip()
    detail = f"WeTrakr refused it: HTTP {status_code}"
    if name:
        detail += f" {name}"
    if message:
        detail += f": {message}"
    for value in hide:
        if value and len(str(value)) >= 4:
            detail = detail.replace(str(value), "[hidden]")
    return detail[:500]


def refresh_access_token(refresh_token, client_id, client_secret, redirect_uri):
    """WeTrakr's refresh grant - takes only the refresh token (the app is
    identified by the key header) and returns a new access token plus a
    ROTATED refresh token (`refresh_token`, also sent as `new_refresh_token`);
    the old one stops working after a short grace window, so the caller
    must store the new one - tasks._refresh_account_token does. The
    signature matches trakt.refresh_access_token so
    tasks._call_with_refresh works against this module with zero changes;
    client_secret/redirect_uri are accepted for that and not sent."""
    resp = requests.post(
        _url("/oauth/token/refresh"),
        json={"refresh_token": refresh_token},
        headers=_headers(None, client_id),
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def request_device_code(client_id):
    """POST /oauth/device/code (SPL-63): starts a device sign-in. Answers
    {"device_code", "user_code", "verification_url", "expires_in",
    "interval"}; the user approves user_code on wetrakr.com/activate and
    Spool polls poll_device_token. WeTrakr allows 5 new codes every 15
    minutes per IP (429 beyond that). Raises requests.HTTPError on any
    error status (401 unknown key, 423 app suspended, 429 too many codes).
    No client_secret: it's optional here and a wrong one is refused."""
    resp = requests.post(
        _url(DEVICE_CODE_PATH), json={"client_id": client_id}, headers=_headers(None, client_id), timeout=10
    )
    resp.raise_for_status()
    return resp.json()


def poll_device_token(device_code, client_id):
    """POST /oauth/device/token, once. Returns (status_code, json body):
    200 tokens (same shape as exchange_code), 400 still waiting (unless the
    error says the request itself is wrong), 404 unknown code, 409 already
    used, 410 expired, 418 denied, 429 polling too fast. The caller decides
    what each means; nothing is raised for those."""
    resp = requests.post(
        _url(DEVICE_TOKEN_PATH),
        json={"code": device_code, "client_id": client_id},
        headers=_headers(None, client_id),
        timeout=10,
    )
    try:
        data = resp.json()
    except ValueError:
        data = {}
    return resp.status_code, data if isinstance(data, dict) else {}


def activate_url(user_code):
    """wetrakr.com's approval page with the code already filled in (a fake
    WeTrakr's own page on a test stack, settings.WETRAKR_ACTIVATE_URL)."""
    from django.conf import settings

    base = getattr(settings, "WETRAKR_ACTIVATE_URL", "") or ACTIVATE_URL
    return f"{base}?{urlencode({'code': user_code})}"


def _headers(access_token, client_id):
    """Every WeTrakr request: the app key and API version on all of them, the
    user's bearer token when it acts on a user (None for the public/token
    endpoints), and a User-Agent that names this app."""
    headers = {
        "Content-Type": "application/json",
        "wetrakr-api-key": client_id or "",
        "wetrakr-api-version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    return headers


def test_credentials(client_id):
    """Settings' "Test connection" button. /search/trending is a public
    read, so the app key alone is enough (and a wrong key answers 401/403).
    Raises requests.RequestException on failure, same contract as
    trakt.test_credentials."""
    resp = requests.get(
        _url("/search/trending"), params={"limit": 1}, headers=_headers(None, client_id), timeout=10
    )
    resp.raise_for_status()


class WeTrakrQuotaError(requests.HTTPError):
    """A 429 whose body named one of WeTrakr's day-scale quota codes -
    QUOTA_EXCEEDED (this account's own free-plan daily cap),
    APP_QUOTA_EXCEEDED (this whole Spool instance's shared daily cap), or
    APP_USER_QUOTA_EXCEEDED (this account's share of the app-wide cap).
    Deliberately not raised for CONCURRENCY_LIMIT, which _request()
    retries inline instead - this exception only ever means "come back
    after the quota resets", not "try again in a moment"."""

    def __init__(self, error_code, message, response=None):
        super().__init__(message, response=response)
        self.error_code = error_code


SIGNED_OUT_MESSAGE = "WeTrakr signed Spool out. Connect WeTrakr again in Settings, Connected apps."


class WeTrakrSignedOut(requests.HTTPError):
    """The refresh token was refused (401): WeTrakr says it will never work
    again (revoked, expired after 180 days unused, or rotated too long ago),
    so the person has to connect again (SPL-63)."""


_DAY_SCALE_ERROR_CODES = {"QUOTA_EXCEEDED", "APP_QUOTA_EXCEEDED", "APP_USER_QUOTA_EXCEEDED"}


class WeTrakrJournalExpired(requests.HTTPError):
    """GET /sync/journal answered 400 JOURNAL_EXPIRED: the mark is older than
    the journal keeps (30 days). The caller does one full read instead."""


_LIMIT_HEADERS = {
    "user_limit": "X-Quota-Limit", "user_remaining": "X-Quota-Remaining", "user_reset": "X-Quota-Reset",
    "app_limit": "X-App-Quota-Limit", "app_remaining": "X-App-Quota-Remaining",
    "app_user_limit": "X-App-User-Quota-Limit", "app_user_remaining": "X-App-User-Quota-Remaining",
    "minute_limit": "RateLimit-Limit", "minute_remaining": "RateLimit-Remaining", "minute_reset": "RateLimit-Reset",
}


def limits_from_headers(headers):
    """The limit headers of one answer as ints, {} keys only for the ones
    that came back (and parse)."""
    limits = {}
    for key, header in _LIMIT_HEADERS.items():
        value = headers.get(header)
        try:
            limits[key] = int(float(value))
        except (TypeError, ValueError):
            continue
    return limits


def _request(method, path, access_token, client_id, on_request=None, on_response=None, **kwargs):
    """requests.request against API_BASE + path, aware of WeTrakr's 429
    error codes. CONCURRENCY_LIMIT (or any 429 without a recognized
    day-scale code) sleeps for Retry-After (default/parse-failure: 1s,
    capped at 5s, same bounds as tenrai.py's _get) and retries exactly
    once - mirrors tenrai.py's _throttle/_get pattern. Any of the three
    day-scale codes raises WeTrakrQuotaError immediately, no retry.

    on_request: an optional zero-arg callback invoked once per actual
    outbound HTTP attempt made here (the initial request, and again if
    the CONCURRENCY_LIMIT retry above fires) - this module has no
    knowledge of Spool's own quota counters (kept decoupled, same
    separation trakt.py's fetch functions have from tasks.py's state),
    so the caller (tasks.py) passes in whatever it needs to record each
    spent request against ExternalAccount.wetrakr_quota_count/
    InstanceConfig.wetrakr_app_quota_count - see tasks._record_wetrakr_request.
    Both the proactive pre-check (budget still available?) and this
    post-request accounting matter: the pre-check is what makes self-
    pacing *proactive*, but without this callback a retried request (or
    any call site that doesn't itself loop with its own counting) would
    silently go unrecorded, undercounting real usage against the daily
    ceiling this whole mechanism exists to respect."""
    url = _url(path)
    headers = _headers(access_token, client_id)
    resp = requests.request(method, url, headers=headers, timeout=15, **kwargs)
    if on_request:
        on_request()
    if on_response:
        on_response(resp)
    if resp.status_code == 429:
        error_code = None
        try:
            error_code = (resp.json() or {}).get("error")
        except ValueError:
            pass
        if error_code in _DAY_SCALE_ERROR_CODES:
            message = f"WeTrakr {error_code} on {method} {path}"
            raise WeTrakrQuotaError(error_code, message, response=resp)
        try:
            delay = float(resp.headers.get("Retry-After", 1))
        except (TypeError, ValueError):
            delay = 1.0
        logger.warning("WeTrakr rate-limited us (%s), retrying %s in %.1fs", error_code, path, min(delay, 5.0))
        time.sleep(min(delay, 5.0))
        resp = requests.request(method, url, headers=headers, timeout=15, **kwargs)
        if on_request:
            on_request()
        if on_response:
            on_response(resp)
        if resp.status_code == 429:
            error_code = None
            try:
                error_code = (resp.json() or {}).get("error")
            except ValueError:
                pass
            raise WeTrakrQuotaError(error_code or "CONCURRENCY_LIMIT", f"WeTrakr still rate-limited on {method} {path}", response=resp)
    resp.raise_for_status()
    return resp


def get_plan_usage(access_token, client_id, on_request=None, on_response=None):
    """GET /plan-usage - {"plan": "free"|"vip"|"patron", "tier": ...,
    "tiers": [...], "features": [...]}. Requires the user's own bearer
    token (per WeTrakr's docs, this is an "oauth"-scoped endpoint, not a
    client-id-only one). Called once up front by a new scan (see
    tasks._check_wetrakr_plan) so Spool knows the account's real daily
    budget before starting a potentially-large pull, not just after
    discovering it via a 429. on_request: see _request's own docstring."""
    resp = _request("GET", "/plan-usage", access_token, client_id, on_request=on_request, on_response=on_response)
    return resp.json()


def post_tracking(access_token, client_id, body, on_request=None, on_response=None):
    """POST /sync/tracking - save watched movies/shows/episodes (many at once,
    up to 5,000 items a call) and return WeTrakr's Tracking Update object:
    {"added": {...}, "removed": {...}, "notFound": {...}, "errored": {...}}.
    on_request: see _request's own docstring. Callers send allow_rewatch=false
    so re-sending a library never inflates counters - see
    tracker/wetrakr_push.py."""
    resp = _request("POST", "/sync/tracking", access_token, client_id, on_request=on_request, on_response=on_response, json=body)
    return resp.json()


def post_scrobble(access_token, client_id, action, body, min_progress=None, on_request=None, on_response=None):
    """POST /scrobble/{start,pause,stop} (SPL-67) - one player event as it
    happens. min_progress: the percent at which WeTrakr counts the title as
    watched (its default is 80); sent on start and stop. Returns (HTTP
    status, answer): a stop answers 201 when it logged the play, 200 when it
    was kept paused. A title WeTrakr can't place answers 404 (raised)."""
    params = {"min_progress": int(min_progress)} if min_progress else None
    resp = _request("POST", f"/scrobble/{action}", access_token, client_id, on_request=on_request,
                    on_response=on_response, json=body, params=params)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    return resp.status_code, data


def post_ratings(access_token, client_id, body, on_request=None, on_response=None):
    """POST /sync/ratings - rate movies, shows (and, nested in a show by
    number, its seasons and episodes), many at once. Ratings are 0 to 10; rating
    again replaces the earlier value, so a repeat is harmless. Answers with the
    same counts-plus-notFound/errored shape as a Tracking Update."""
    resp = _request("POST", "/sync/ratings", access_token, client_id, on_request=on_request, on_response=on_response, json=body)
    return resp.json()


def get_lists(access_token, client_id, on_request=None, on_response=None):
    """GET /sync/lists - every list the account owns (each with its id and
    name)."""
    resp = _request("GET", "/sync/lists", access_token, client_id, on_request=on_request, on_response=on_response)
    return resp.json()


def create_list(access_token, client_id, body, on_request=None, on_response=None):
    """POST /sync/lists - create an empty list ({"name", "description",
    "privacy"}); answers with the new list, including its id. A free account
    can own 5 lists (a 420 PLAN_LIMIT_REACHED beyond that)."""
    resp = _request("POST", "/sync/lists", access_token, client_id, on_request=on_request, on_response=on_response, json=body)
    return resp.json()


def add_list_items(access_token, client_id, list_id, body, on_request=None, on_response=None):
    """POST /sync/lists/{id}/items - add movies/shows ({"movies": [...],
    "shows": [...]}, each by id or ids) to a list. A free account's list holds
    250 items (a 420 PLAN_LIMIT_REACHED beyond that). Answers with counts plus
    notFound/errored."""
    resp = _request("POST", f"/sync/lists/{list_id}/items", access_token, client_id, on_request=on_request, on_response=on_response, json=body)
    return resp.json()


def _parse_watched_at(item):
    from django.utils.dateparse import parse_datetime

    return parse_datetime(item.get("watched_at") or "")


def fetch_history_page(
    access_token, client_id, cursor=None, limit=HISTORY_PAGE_SIZE, start_at=None, on_request=None,
    on_response=None,
):
    """One page of watched history, from either of WeTrakr's two
    target-scoped endpoints (GET /sync/tracking/watched/history/movies
    and .../episodes - WeTrakr splits what Trakt's /sync/history returns
    as one unified feed into two separate resources). Returns
    (items, next_cursor) - items are tagged with a "type" key ("movie" or
    "episode") matching Trakt's own item shape, so upsert_history_items/
    normalize_history_item barely need to differ from trakt.py's.

    cursor encodes both "which target" and "which page within it" as a
    single opaque string ("movies:1", "movies:2", ..., "episodes:1", ...)
    so a caller (tasks._scan_wetrakr_session's resumable loop) just keeps
    calling this with whatever next_cursor it got back, with no need to
    know there are two underlying endpoints - this is the one thing that
    makes this module's resumable primitive genuinely different from
    trakt.fetch_history's "loop everything internally" shape; see this
    module's own top-of-file docstring point 2 for why that shape can't
    be paused/resumed.

    start_at: a datetime - when given, only plays added or moved since that
    point are requested (sent as `from_date`; incremental sync, used by
    routine daily sync). None means a full history pull. A play that was
    deleted does not appear in a from_date read - the account's
    last_tracking_removed_at (GET /sync/last_activities) moves instead.

    on_request: see _request's own docstring - both tasks._scan_wetrakr_session
    and tasks.sync_wetrakr_history call this page-at-a-time (routine sync
    loops it in memory, no resumability needed for an already-small
    incremental delta) so every real request either one makes, including
    this function's own retry, is counted the same way.

    Paged with the documented X-Pagination-Page-Count response header
    (the maximum page size is 100; a larger limit is capped, not rejected).

    A cursor starting with COMPACT_CURSOR_PREFIX ("compact:movies:<after>")
    reads compact pages instead (SPL-64, used by a first full scan): up to
    5,000 plays a request, turned back into the same item shape as a normal
    page (see _compact_page), so nothing downstream changes."""
    if cursor is not None and cursor.startswith(COMPACT_CURSOR_PREFIX):
        return _compact_page(access_token, client_id, cursor, on_request=on_request, on_response=on_response)
    if cursor is None:
        target, page = _HISTORY_TARGETS[0], 1
    else:
        target, _, page_str = cursor.partition(":")
        page = int(page_str)

    params = {"limit": min(int(limit), HISTORY_PAGE_SIZE), "page": page}
    if start_at is not None:
        from .trakt import _format_trakt_datetime

        params["from_date"] = _format_trakt_datetime(start_at)

    resp = _request(
        "GET", f"/sync/tracking/watched/history/{target}", access_token, client_id,
        on_request=on_request, on_response=on_response, params=params,
    )
    batch = resp.json()
    item_type = "movie" if target == "movies" else "episode"
    items = [{**raw, "type": item_type} for raw in batch]

    page_count = int(resp.headers.get("X-Pagination-Page-Count", page))
    if page < page_count:
        return items, f"{target}:{page + 1}"

    next_target_index = _HISTORY_TARGETS.index(target) + 1
    if next_target_index < len(_HISTORY_TARGETS):
        return items, f"{_HISTORY_TARGETS[next_target_index]}:1"

    return items, None


def first_compact_cursor():
    return f"{COMPACT_CURSOR_PREFIX}{_HISTORY_TARGETS[0]}:"


# At most this many plays per compact page are looked up one by one when
# neither Spool nor TMDB can name their title (see _compact_page).
COMPACT_LOOKUP_LIMIT = 50


def compact_rows(access_token, client_id, target, after=None, on_request=None, on_response=None):
    """One raw compact page of the watch history (up to 5,000 plays: ids,
    play_id and the date, no names): (rows, next `after` or None). For
    matching play ids to Spool's watches (SPL-68), where names aren't needed."""
    params = {"compact": "true", "limit": COMPACT_PAGE_SIZE}
    if after:
        params["after"] = after
    resp = _request(
        "GET", f"/sync/tracking/watched/history/{target}", access_token, client_id,
        on_request=on_request, on_response=on_response, params=params,
    )
    return resp.json() or [], resp.headers.get("X-Pagination-Next") or None


def _compact_page(access_token, client_id, cursor, on_request=None, on_response=None):
    """One compact page (GET .../watched/history/{target}?compact=true, up
    to 5,000 plays, walked with the `after` cursor that X-Pagination-Next
    gives). Compact rows carry ids and a date but no title, so each title is
    named the cheapest way that costs no WeTrakr request: a Title Spool
    already has (by WeTrakr id, then TMDB id), else TMDB's own details for
    its TMDB id. A play whose title stays nameless is fetched in full by its
    own moment (watched_from = watched_to = its watched_at, one request),
    at most COMPACT_LOOKUP_LIMIT a page; past that, the target is read again
    in normal pages (tasks._scan_wetrakr_session drops plays it already
    has), so the result is always what a normal read gives. Returns (items, next_cursor) like
    fetch_history_page."""
    target, _, after = cursor[len(COMPACT_CURSOR_PREFIX):].partition(":")
    params = {"compact": "true", "limit": COMPACT_PAGE_SIZE}
    if after:
        params["after"] = after
    resp = _request(
        "GET", f"/sync/tracking/watched/history/{target}", access_token, client_id,
        on_request=on_request, on_response=on_response, params=params,
    )
    rows = resp.json() or []
    next_after = resp.headers.get("X-Pagination-Next") or ""

    names = _name_compact_titles(rows, target)
    nameless = [row for row in rows if _compact_title_id(row, target) not in names]
    if len(nameless) > COMPACT_LOOKUP_LIMIT:
        # Too many to look up one by one: read this target again in normal
        # pages (the scan drops the plays it already has from earlier pages).
        return [], f"{target}:1"

    items = []
    lookups = 0
    for row in rows:
        named = names.get(_compact_title_id(row, target))
        if named is not None:
            items.append(_compact_item(row, target, named))
            continue
        looked_up = None
        if lookups < COMPACT_LOOKUP_LIMIT:
            lookups += 1
            looked_up = _lookup_full_play(
                access_token, client_id, target, row, on_request=on_request, on_response=on_response,
            )
        items.append(looked_up or _compact_item(row, target, None))

    if rows and next_after:
        return items, f"{COMPACT_CURSOR_PREFIX}{target}:{next_after}"
    next_target_index = _HISTORY_TARGETS.index(target) + 1
    if next_target_index < len(_HISTORY_TARGETS):
        return items, f"{COMPACT_CURSOR_PREFIX}{_HISTORY_TARGETS[next_target_index]}:"
    return items, None


def _compact_title_id(row, target):
    return row.get("id") if target == "movies" else row.get("show_id")


def _name_compact_titles(rows, target):
    """{wetrakr title id: (name, year)} for every title of these compact rows
    that Spool or TMDB can name."""
    from tracker.integrations import tmdb as tmdb_integration
    from tracker.models import Title, external_ids_q

    kind = "movie" if target == "movies" else "tv"
    names = {}
    tmdb_ids = {}
    for row in rows:
        title_id = _compact_title_id(row, target)
        if title_id is None or title_id in names or title_id in tmdb_ids:
            continue
        ids = (row.get("ids") if target == "movies" else row.get("show_ids")) or {}
        known = Title.objects.filter(external_ids_q({"wetrakr": str(title_id)})).first()
        if known is None and ids.get("tmdb"):
            known = Title.objects.filter(external_ids_q({"tmdb": str(ids["tmdb"]), "tmdb_kind": kind})).first()
        if known is not None:
            names[title_id] = (known.name, known.year)
        elif ids.get("tmdb"):
            tmdb_ids[title_id] = ids["tmdb"]
    for title_id, tmdb_id in tmdb_ids.items():
        try:
            details = tmdb_integration.get_full_details(kind, tmdb_id)
        except Exception:
            logger.warning("WeTrakr compact sync: TMDB could not name %s %s", kind, tmdb_id, exc_info=True)
            details = None
        if details and details.get("name"):
            names[title_id] = (details["name"], details.get("year"))
    return names


def _compact_item(row, target, named):
    """A compact row in the shape of a normal history item. named is
    (name, year) or None (the title then reaches the review as nameless)."""
    name, year = named or (None, None)
    date = str(year) if year else None
    item = {"id": row.get("play_id"), "watched_at": row.get("watched_at")}
    if named is None:
        item["nameless"] = True
    if row.get("watched_at_unknown"):
        item["watched_at_unknown"] = True
    if target == "movies":
        item["type"] = "movie"
        item["movie"] = {"id": row.get("id"), "title": name, "ids": row.get("ids") or {}, "release_date": date}
    else:
        item["type"] = "episode"
        item["episode"] = {
            "id": row.get("id"), "season_number": row.get("season_number"), "number": row.get("number"),
            "show": {"id": row.get("show_id"), "title": name, "ids": row.get("show_ids") or {}, "first_air_date": date},
        }
    return item


def _lookup_full_play(access_token, client_id, target, row, on_request=None, on_response=None):
    """The full row of one play, read by its own moment. None when it is not
    there (deleted in between)."""
    watched_at = row.get("watched_at")
    if not watched_at:
        return None
    resp = _request(
        "GET", f"/sync/tracking/watched/history/{target}", access_token, client_id,
        on_request=on_request, on_response=on_response,
        params={"watched_from": watched_at, "watched_to": watched_at, "limit": HISTORY_PAGE_SIZE},
    )
    item_type = "movie" if target == "movies" else "episode"
    for raw in resp.json() or []:
        if str(raw.get("id")) == str(row.get("play_id")):
            return {**raw, "type": item_type}
    return None


class WeTrakrListLocked(requests.HTTPError):
    """GET /sync/lists/{id}/items answered 420: the list is locked because
    the account is over its free plan's list quota. Nothing is lost on
    WeTrakr; it can't be read until the account is under the limit again."""


def get_page(access_token, client_id, path, params=None, on_request=None, on_response=None):
    """One page of any paged GET: (data, page_count). page_count comes from
    X-Pagination-Page-Count (1 when absent). A 420 raises WeTrakrListLocked."""
    try:
        resp = _request(
            "GET", path, access_token, client_id, on_request=on_request, on_response=on_response, params=params or {},
        )
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 420:
            raise WeTrakrListLocked("LIST_LOCKED", response=e.response) from e
        raise
    try:
        page_count = int(resp.headers.get("X-Pagination-Page-Count", 1))
    except (TypeError, ValueError):
        page_count = 1
    return resp.json(), page_count


def get_last_activities(access_token, client_id, on_request=None, on_response=None):
    """GET /sync/last_activities - when each part of the account last
    changed. One request; a sync stops here when nothing it reads moved."""
    resp = _request(
        "GET", "/sync/last_activities", access_token, client_id, on_request=on_request, on_response=on_response,
    )
    return resp.json() or {}


def fetch_journal_page(access_token, client_id, from_date, page=1, categories=("watched",),
                       on_request=None, on_response=None):
    """One page of GET /sync/journal: every change after from_date, oldest
    first. Returns (entries, visible_until, has_more). A mark older than the
    journal keeps raises WeTrakrJournalExpired."""
    params = {"from_date": from_date, "category": ",".join(categories), "limit": JOURNAL_PAGE_SIZE, "page": page}
    try:
        resp = _request(
            "GET", "/sync/journal", access_token, client_id, on_request=on_request, on_response=on_response,
            params=params,
        )
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 400:
            try:
                code = (e.response.json() or {}).get("error")
            except ValueError:
                code = None
            if code == "JOURNAL_EXPIRED":
                raise WeTrakrJournalExpired("JOURNAL_EXPIRED", response=e.response) from e
        raise
    data = resp.json() or {}
    journal = data.get("journal") if isinstance(data, dict) else ()
    if not isinstance(journal, (list, type(None))) or not all(isinstance(e, dict) for e in journal or []):
        raise ValueError("WeTrakr journal: unexpected answer")
    try:
        page_count = int(resp.headers.get("X-Pagination-Page-Count", page))
    except (TypeError, ValueError):
        page_count = page
    return data.get("journal") or [], data.get("visible_until"), page < page_count


def journal_entry_to_item(entry, known_titles):
    """A `watched` journal entry (a play added or re-dated) in the shape of a
    history item, for a title Spool already has. known_titles maps
    ("movie"|"show", wetrakr id) -> Title. None for anything else (removed
    plays, show/season rows, titles Spool doesn't have yet)."""
    if entry.get("category") != "watched" or entry.get("status") not in ("added", "updated"):
        return None
    if not entry.get("play_id") or not entry.get("watched_at"):
        return None
    if entry.get("type") == "movie":
        title = known_titles.get(("movie", entry.get("id")))
        if title is None:
            return None
        return {
            "id": entry["play_id"], "watched_at": entry["watched_at"], "type": "movie",
            "movie": {
                "id": entry.get("id"), "title": title.name, "ids": entry.get("ids") or {},
                "release_date": str(title.year) if title.year else None,
            },
        }
    if entry.get("type") == "episode":
        title = known_titles.get(("show", entry.get("media_id")))
        if title is None:
            return None
        return {
            "id": entry["play_id"], "watched_at": entry["watched_at"], "type": "episode",
            "episode": {
                "id": entry.get("id"), "title": entry.get("title") or "",
                "season_number": entry.get("season_number"), "number": entry.get("number"),
                "show": {
                    "id": entry.get("media_id"), "title": title.name, "ids": {},
                    "first_air_date": str(title.year) if title.year else None,
                },
            },
        }
    return None


def _get_or_create_title(media_type, name, year, wetrakr_id, tmdb_id=None, imdb_id=None):
    """Thin wrapper over tracker.title_matching.apply_title_match - same
    shared matching every other provider (and the Import Review pipeline's
    commit step) uses, so a title WeTrakr reports never forks a duplicate
    Title from one Trakt/Simkl/Nuvio already created. See trakt.py's own
    _get_or_create_title for the full rationale."""
    from tracker.title_matching import apply_title_match

    return apply_title_match(
        media_type, "wetrakr", wetrakr_id, name=name, year=year, tmdb_id=tmdb_id, imdb_id=imdb_id
    )


def _year_of(date_string):
    """The year of an ISO date string ("2023-11-02T12:00:00.000Z"), or None."""
    head = (date_string or "")[:4]
    return int(head) if head.isdigit() else None


def _extract_play(item):
    """One fetch_history_page item -> (play, error). play is a dict of what
    both the live sync (upsert_history_items) and the Import Review scan
    (normalize_history_item) need - they share this so they always agree on
    which raw items are valid:
    {media_type, wetrakr_id, name, year, season, episode, episode_name, ids}.
    A movie play carries a compact `movie`; an episode play an `episode`
    with its `show` nested in it (see the module docstring)."""
    from tracker.models import MediaType

    if item.get("nameless"):
        return None, "WeTrakr did not give this title's name"
    if item.get("type") == "movie":
        movie = item.get("movie") or {}
        if movie.get("id") is None:
            return None, "missing WeTrakr movie id"
        return {
            "media_type": MediaType.MOVIE, "wetrakr_id": movie["id"], "name": movie.get("title") or "Untitled",
            "year": _year_of(movie.get("release_date")), "season": None, "episode": None, "episode_name": "",
            "ids": movie.get("ids") or {},
        }, None
    if item.get("type") == "episode":
        episode = item.get("episode") or {}
        show = episode.get("show") or {}
        season, number = episode.get("season_number"), episode.get("number")
        if show.get("id") is None or season is None or number is None:
            return None, "missing show id or episode season/number"
        return {
            "media_type": MediaType.TV, "wetrakr_id": show["id"], "name": show.get("title") or "Untitled",
            "year": _year_of(show.get("first_air_date")), "season": season, "episode": number,
            "episode_name": episode.get("title") or "", "ids": show.get("ids") or {},
        }, None
    return None, f"unrecognized item type {item.get('type')!r}"


_SAME_PLAY = datetime.timedelta(seconds=1)
# SPL-67: a watch Spool passed on live (a finished scrobble). WeTrakr logs
# that play at its own clock, so it comes back a little away from Spool's
# watch: within SAME_SCROBBLE it is the same one (as nuvio.ADDON_SAME_WATCH).
SCROBBLED_DETAIL = "sent live (scrobble)"
SAME_SCROBBLE = datetime.timedelta(hours=6)


def _scrobbled_watch(profile, title, episode, watched_at):
    """The watch Spool passed on live that this play of WeTrakr's is, or None.
    Only watches Spool scrobbled itself: every other play keeps the exact
    match above."""
    from tracker.models import PushRecord, WatchEvent

    near = WatchEvent.objects.filter(
        profile=profile, title=title, episode=episode, wetrakr_play_id="",
        watched_at__gt=watched_at - SAME_SCROBBLE, watched_at__lt=watched_at + SAME_SCROBBLE,
        id__in=PushRecord.objects.filter(provider="wetrakr", detail=SCROBBLED_DETAIL).values("watch_event_id"),
    )
    return min(near, key=lambda e: abs(e.watched_at - watched_at), default=None)


def upsert_history_items(profile, items, labels_out=None):
    """items: a list accumulated from one or more fetch_history_page()
    calls - routine sync's own in-memory loop, or the accumulated pages
    from a resumed Import Review scan. Mirrors trakt.upsert_history_items
    exactly - same dedup key (profile, title, episode, watched_at), same
    downstream batching - just keyed off a "wetrakr" id instead of a
    "trakt" one. See that function's own docstring for the full
    rationale; not re-documented here to avoid drift between two copies
    of the same explanation."""
    from django.utils.dateparse import parse_datetime

    from tracker import completion, recommendations, rewatches
    from tracker.models import Episode, Title, WatchEvent

    created = 0
    touched_movies = set()
    touched_shows = set()
    touched_watch_keys = set()
    for item in items:
        watched_at = parse_datetime(item.get("watched_at", ""))
        if watched_at is None:
            continue
        play, _error = _extract_play(item)
        if play is None:
            continue
        ids = play["ids"]
        title = _get_or_create_title(
            play["media_type"], play["name"], play["year"], play["wetrakr_id"], ids.get("tmdb"), ids.get("imdb")
        )
        if play["episode"] is None:
            episode = None
            touched_movies.add(title.id)
        else:
            episode, _ = Episode.objects.get_or_create(
                title=title, season=play["season"], episode=play["episode"], defaults={"name": play["episode_name"]}
            )
            touched_shows.add(title.id)

        play_id = str(item.get("id") or "")[:40]  # WeTrakr's play id (SPL-68)
        # Within the same second, not exactly: WeTrakr keeps a time to the
        # millisecond and Spool to the microsecond, so a watch Spool sent
        # (Both ways) comes back a little different and must not become a
        # second watch. The closest one wins.
        nearby = WatchEvent.objects.filter(
            profile=profile, title=title, episode=episode,
            watched_at__gt=watched_at - _SAME_PLAY, watched_at__lt=watched_at + _SAME_PLAY,
        )
        existing = min(nearby, key=lambda e: abs(e.watched_at - watched_at), default=None)
        if existing is None and play_id:
            existing = _scrobbled_watch(profile, title, episode, watched_at)
        if existing is None:
            WatchEvent.objects.create(
                profile=profile, title=title, episode=episode, watched_at=watched_at,
                source=WatchEvent.Source.WETRAKR, wetrakr_play_id=play_id,
            )
            created += 1
            if labels_out is not None:
                labels_out.append(title.name if episode is None else f"{title.name} S{episode.season}E{episode.episode}")
            touched_watch_keys.add((title.id, episode.id if episode else None))
        else:
            fields = []
            if not existing.source:
                existing.source = WatchEvent.Source.WETRAKR
                fields.append("source")
            if play_id and not existing.wetrakr_play_id:
                existing.wetrakr_play_id = play_id
                fields.append("wetrakr_play_id")
            if fields:
                existing.save(update_fields=fields)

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


def normalize_history_item(item, index):
    """Converts one fetch_history_page item into the common Import
    Review candidate shape (see tracker/import_pipeline.py's own module
    docstring) - extracts fields through the same _extract_play as
    upsert_history_items, same invariant trakt.normalize_history_item
    documents, for the same reason (scan and routine sync must always
    agree on which raw items are valid)."""
    source_row = item.get("id") or index
    watched_at = _parse_watched_at(item)
    if watched_at is None:
        return _history_item_error(source_row, "unparseable watched_at")
    play, error = _extract_play(item)
    if play is None:
        return _history_item_error(source_row, error)
    return _history_item(
        source_row, play["media_type"], play["name"], play["year"], play["season"], play["episode"],
        watched_at, play["wetrakr_id"], play["ids"],
    )


def _history_item(source_row, media_type, title_name, year, season, episode, watched_at, wetrakr_id, ids):
    source_external_ids = {"wetrakr": str(wetrakr_id)}
    if ids.get("tmdb"):
        source_external_ids["tmdb"] = str(ids["tmdb"])
    return {
        "media_type": media_type, "title_name": title_name, "year": year, "season": season, "episode": episode,
        "watched_at": watched_at, "rating": None, "source_external_ids": source_external_ids,
        "source_row": source_row, "error": None,
    }


def _history_item_error(source_row, reason):
    return {
        "media_type": None, "title_name": f"WeTrakr item {source_row}", "year": None, "season": None,
        "episode": None, "watched_at": None, "rating": None, "source_external_ids": {},
        "source_row": source_row, "error": reason,
    }


# SPL-69: the community rating on title pages. A short wait and one try: the
# fetch runs in the background, and a slow WeTrakr only means no score yet.
CATALOG_TIMEOUT = 8
# WeTrakr's docs give no address for a title's page on wetrakr.com, so the
# credit links to the site itself. Its brand rules ask for a link to the
# title's own page; that waits for a documented address.
SITE_URL = "https://wetrakr.com"


def get_catalog(client_id, path, params=None, on_request=None):
    """One public catalog read with only the app key - no user token, so it
    never spends anyone's own daily requests. (status, json or None)."""
    resp = requests.get(_url(path), headers=_headers(None, client_id), params=params or {}, timeout=CATALOG_TIMEOUT)
    if on_request:
        on_request()
    try:
        data = resp.json()
    except ValueError:
        data = None
    return resp.status_code, data


def community_score(media):
    """(rating 0-10, votes) of the WeTrakr community score in a title object:
    ratings.wetrakr.audience, with the raw rating, votes, base (10 or 100) and
    normalized_rating on a 10 scale (Model objects; absent when nobody has
    rated). A flat { rating, votes } is read too. Never the plain rating
    field, which averages several sources. None when the object carries no
    ratings."""
    if not isinstance(media, dict) or not isinstance(media.get("ratings"), dict):
        return None
    block = media["ratings"].get("wetrakr")
    if not isinstance(block, dict):
        return (None, 0)
    if isinstance(block.get("audience"), dict):
        block = block["audience"]
    try:
        if block.get("normalized_rating") is not None:
            rating = float(block["normalized_rating"])
        elif block.get("rating") is not None:
            rating = float(block["rating"]) * 10 / float(block.get("base") or 10)
        else:
            rating = None
    except (TypeError, ValueError, ZeroDivisionError):
        rating = None
    try:
        votes = int(block.get("votes") or 0)
    except (TypeError, ValueError):
        votes = 0
    if rating is None or not 0 <= rating <= 10:
        return (None, 0)
    return (rating, max(votes, 0))
