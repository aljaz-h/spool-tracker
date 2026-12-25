"""Simkl OAuth2 + history sync.

Same caveat as trakt.py, more so: Simkl's OAuth2 endpoints
(simkl.com/oauth/authorize, api.simkl.com/oauth/token) are well-documented
and standard, but the exact response shape of its history/activity sync
endpoints is something this environment could not verify against a real
account. The upsert logic below assumes a response shaped like Trakt's
(a flat list of {watched_at, type, movie|show+episode} items) since
that's the most defensible guess without live docs — treat
upsert_history_items() as a structural placeholder to adjust once real
Simkl API responses are available, not a verified integration.
"""

from urllib.parse import urlencode

import requests

from tracker import version

AUTHORIZE_URL = "https://simkl.com/oauth/authorize"
TOKEN_URL = "https://api.simkl.com/oauth/token"
API_BASE = "https://api.simkl.com"
APP_NAME = "spool"
PROJECT_URL = "https://github.com/aljaz-h/spool-tracker"


# Simkl's API conventions (api.simkl.org/conventions/headers, changelog
# 2026-04-22): every request carries the client_id, app-name and
# app-version URL parameters plus a descriptive User-Agent. They're added
# here, in one place, so no request can leave them out. The client id in
# a URL is hidden from logs and stored errors by tracker/redact.py
# (client_id=...), like every other key; tokens only ever go in the
# Authorization header, never in the URL.
def app_params(client_id):
    return {"client_id": client_id or "", "app-name": APP_NAME, "app-version": version.APP_VERSION}


def user_agent():
    return f"{APP_NAME}/{version.APP_VERSION} (+{PROJECT_URL})"


def _request(method, url, client_id, params=None, headers=None, **kwargs):
    """Every call to api.simkl.com goes through here (requests.get or
    requests.post, so tests can patch either)."""
    send = requests.post if method == "POST" else requests.get
    return send(
        url,
        params={**(params or {}), **app_params(client_id)},
        headers={**(headers or {}), "User-Agent": user_agent()},
        **kwargs,
    )


def authorize_url(redirect_uri, state, client_id):
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        **app_params(client_id),
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def exchange_code(code, redirect_uri, client_id, client_secret):
    resp = _request(
        "POST",
        TOKEN_URL,
        client_id,
        headers={"Content-Type": "application/json"},
        json={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def refresh_access_token(refresh_token, client_id, client_secret, redirect_uri):
    """Structurally mirrors trakt.refresh_access_token() - same caveat as
    the rest of this module (see docstring): Simkl access tokens are
    documented as long-lived/non-expiring, so this is unverified against
    a real 401, but costs nothing to have wired up the same way as Trakt
    in case that's ever wrong."""
    resp = _request(
        "POST",
        TOKEN_URL,
        client_id,
        headers={"Content-Type": "application/json"},
        json={
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "refresh_token",
        },
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def _headers(access_token, client_id):
    return {
        "Content-Type": "application/json",
        "simkl-api-key": client_id,
        "Authorization": f"Bearer {access_token}",
    }


def test_credentials(client_id):
    """Settings' "Test connection" button. Best-effort, like the rest of
    this module (see its own docstring) - Simkl's public API surface
    beyond OAuth isn't documented well enough here to be fully confident
    this endpoint tells a valid key apart from an invalid one, but it's
    the closest thing to a public, no-user-auth GET Simkl appears to
    offer. Raises requests.RequestException on failure."""
    resp = _request("GET", f"{API_BASE}/search/movie", client_id, params={"q": "test"}, headers={"simkl-api-key": client_id}, timeout=10)
    resp.raise_for_status()


def fetch_history(access_token, client_id):
    resp = _request("GET", f"{API_BASE}/sync/activities", client_id, headers=_headers(access_token, client_id), timeout=15)
    resp.raise_for_status()
    return resp.json()


def _get_or_create_title(media_type, name, year, simkl_id, tmdb_id=None):
    """tmdb_id: Simkl's own ids.tmdb for this item, when the caller has it
    - see trakt.py's own _get_or_create_title docstring for why this is
    preferred over the fuzzy name/year find_match() search below whenever
    it's present.

    Thin wrapper over tracker.title_matching.apply_title_match - see
    trakt.py's own _get_or_create_title docstring for why this logic
    lives there now, shared across Trakt/Simkl/Nuvio and the Import
    Review pipeline's commit step."""
    from tracker.title_matching import apply_title_match

    return apply_title_match(media_type, "simkl", simkl_id, name=name, year=year, tmdb_id=tmdb_id)


def normalize_history_item(item, index):
    """Converts one /sync/activities-shaped item (see fetch_history) into
    the common Import Review candidate shape (see
    tracker/import_pipeline.py's own module docstring) - mirrors
    upsert_history_items' own field extraction/validation exactly (same
    required ids, same "episode missing season/number" check, same
    always-ANIME classification for episodes - see that function's own
    docstring for why), so scan (this) and routine sync always agree on
    which raw items are valid."""
    from django.utils.dateparse import parse_datetime

    from tracker.models import MediaType

    source_row = item.get("id") or index
    watched_at = parse_datetime(item.get("watched_at") or "")
    if watched_at is None:
        return _history_item_error(source_row, "unparseable watched_at")

    if item.get("type") == "movie":
        m = item.get("movie") or {}
        ids = m.get("ids") or {}
        if "simkl" not in ids:
            return _history_item_error(source_row, "missing Simkl id")
        return _history_item(
            source_row, MediaType.MOVIE, m.get("title") or "Untitled", m.get("year"), None, None, watched_at, ids
        )

    if item.get("type") == "episode":
        s = item.get("show") or {}
        e = item.get("episode") or {}
        ids = s.get("ids") or {}
        if "simkl" not in ids or "season" not in e or "number" not in e:
            return _history_item_error(source_row, "missing show id or episode season/number")
        return _history_item(
            source_row, MediaType.ANIME, s.get("title") or "Untitled", s.get("year"),
            e.get("season"), e.get("number"), watched_at, ids,
        )

    return _history_item_error(source_row, f"unrecognized item type {item.get('type')!r}")


def _history_item(source_row, media_type, title_name, year, season, episode, watched_at, ids):
    source_external_ids = {"simkl": str(ids["simkl"])}
    if ids.get("tmdb"):
        source_external_ids["tmdb"] = str(ids["tmdb"])
    return {
        "media_type": media_type, "title_name": title_name, "year": year, "season": season, "episode": episode,
        "watched_at": watched_at, "rating": None, "source_external_ids": source_external_ids,
        "source_row": source_row, "error": None,
    }


def _history_item_error(source_row, reason):
    return {
        "media_type": None, "title_name": f"Simkl item {source_row}", "year": None, "season": None,
        "episode": None, "watched_at": None, "rating": None, "source_external_ids": {},
        "source_row": source_row, "error": reason,
    }


def upsert_history_items(profile, items, labels_out=None):
    """Structurally mirrors trakt.upsert_history_items() — same dedup
    strategy, same shape assumption, same optional labels_out (see that
    function's own docstring). See module docstring."""
    from django.utils.dateparse import parse_datetime

    from tracker import completion, recommendations, rewatches
    from tracker.models import Episode, MediaType, Title, WatchEvent

    created = 0
    touched_movies = set()
    touched_shows = set()
    touched_watch_keys = set()
    for item in items:
        watched_at = parse_datetime(item.get("watched_at", ""))
        if watched_at is None:
            continue

        if item.get("type") == "movie":
            m = item.get("movie") or {}
            ids = m.get("ids") or {}
            if "simkl" not in ids:
                continue
            title = _get_or_create_title(
                MediaType.MOVIE, m.get("title", "Untitled"), m.get("year"), ids["simkl"], ids.get("tmdb")
            )
            episode = None
            touched_movies.add(title.id)
        elif item.get("type") == "episode":
            s = item.get("show") or {}
            e = item.get("episode") or {}
            ids = s.get("ids") or {}
            if "simkl" not in ids or "season" not in e or "number" not in e:
                continue
            # Simkl titles routed here are Anime by convention — Movies &
            # TV vs. Anime is decided by media_type, never genre, per
            # spool-product-spec.md §5; a real integration needs Simkl's
            # own show-type field to pick TV vs. ANIME correctly instead
            # of always assuming anime.
            title = _get_or_create_title(
                MediaType.ANIME, s.get("title", "Untitled"), s.get("year"), ids["simkl"], ids.get("tmdb")
            )
            episode, _ = Episode.objects.get_or_create(
                title=title, season=e["season"], episode=e["number"], defaults={"name": e.get("title") or ""}
            )
            touched_shows.add(title.id)
        else:
            continue

        existing = WatchEvent.objects.filter(
            profile=profile, title=title, episode=episode, watched_at=watched_at
        ).first()
        if existing is None:
            WatchEvent.objects.create(
                profile=profile, title=title, episode=episode, watched_at=watched_at,
                source=WatchEvent.Source.SIMKL,
            )
            created += 1
            if labels_out is not None:
                labels_out.append(title.name if episode is None else f"{title.name} S{episode.season}E{episode.episode}")
            touched_watch_keys.add((title.id, episode.id if episode else None))
        elif not existing.source:
            # Every sync re-pulls the whole history (no incremental
            # cursor), so this backfills rows logged before the source
            # field existed on the next sync - same as nuvio.py/trakt.py's
            # own dedup.
            existing.source = WatchEvent.Source.SIMKL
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
