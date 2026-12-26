"""Exact air times for anime from AniList's airing schedule.

TVmaze already gives exact times for many shows (release_sync). This fills in
only anime release rows that still have a date and no time (has_exact_time is
False), once a night after the release sync (which writes TMDB's date-only
value back every night).

Matching is by id only, never by name: the title's MyAnimeList id
(external_ids["mal"]), asked of AniList as idMal. A time is used only when
exactly one of that entry's not-yet-aired AniList episodes falls within 24
hours of the TMDB date - season numbering often differs between TMDB and
AniList, so the episode number is not trusted; when in doubt the row keeps its
date. Nothing is ever created from AniList, only existing rows get a time.

AniList needs no key. Up to PER_REQUEST ids go in one GraphQL request, and the
job stops for the night as soon as AniList says it is out of requests
(X-RateLimit-Remaining 0, or a 429) - no retry loop.
"""

import datetime
import logging

import requests
from django.utils import timezone

from .integrations.animelist import ANILIST_URL, USER_AGENT
from .models import MediaType, ReleaseSchedule

logger = logging.getLogger(__name__)

PER_REQUEST = 50
LOOK_AHEAD = datetime.timedelta(days=14)
MATCH_WITHIN = datetime.timedelta(hours=24)
TIMEOUT = 15

QUERY = """
query ($ids: [Int], $perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(idMal_in: $ids, type: ANIME) {
      idMal
      airingSchedule(notYetAired: true, perPage: 50) { nodes { airingAt episode } }
    }
  }
}
"""


class RateLimited(Exception):
    pass


def fetch_airing(mal_ids):
    """{mal id: [aware datetime, ...]} of not-yet-aired episodes for up to
    PER_REQUEST ids, in one request. Raises RateLimited when AniList says to
    stop; returns {} on any other failure."""
    try:
        resp = requests.post(
            ANILIST_URL,
            json={"query": QUERY, "variables": {"ids": list(mal_ids), "perPage": PER_REQUEST}},
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=TIMEOUT,
        )
    except requests.RequestException:
        logger.warning("anilist_times: request failed", exc_info=True)
        return {}
    if resp.status_code == 429:
        raise RateLimited
    remaining = resp.headers.get("X-RateLimit-Remaining")
    out = {}
    if resp.status_code == 200:
        try:
            media = ((resp.json() or {}).get("data") or {}).get("Page", {}).get("media") or []
        except ValueError:
            media = []
        for entry in media:
            mal_id = entry.get("idMal")
            nodes = ((entry.get("airingSchedule") or {}).get("nodes")) or []
            times = []
            for node in nodes:
                at = node.get("airingAt")
                if isinstance(at, int):
                    times.append(datetime.datetime.fromtimestamp(at, tz=datetime.UTC))
            if mal_id:
                out[str(mal_id)] = times
    if remaining is not None and remaining.strip() == "0":
        out["__stop__"] = []
    return out


def _mal_id(title):
    raw = (title.external_ids or {}).get("mal")
    return str(raw) if raw and str(raw).isdigit() else None


def run(now=None, fetch=fetch_airing):
    """The nightly job. Returns {"requests", "rows", "timed"}."""
    now = now or timezone.now()
    stats = {"requests": 0, "rows": 0, "timed": 0}
    rows = list(
        ReleaseSchedule.objects.filter(
            title__media_type=MediaType.ANIME,
            has_exact_time=False,
            release_date__gte=now - datetime.timedelta(days=1),
            release_date__lte=now + LOOK_AHEAD,
        ).select_related("title")
    )
    by_mal = {}
    for row in rows:
        mal_id = _mal_id(row.title)
        if mal_id:
            by_mal.setdefault(mal_id, []).append(row)
    stats["rows"] = sum(len(v) for v in by_mal.values())
    ids = sorted(by_mal, key=int)
    for start in range(0, len(ids), PER_REQUEST):
        chunk = ids[start:start + PER_REQUEST]
        stats["requests"] += 1
        try:
            airing = fetch([int(i) for i in chunk])
        except RateLimited:
            logger.info("anilist_times: rate limited, stopping for tonight")
            break
        stop = airing.pop("__stop__", None) is not None
        for mal_id in chunk:
            times = airing.get(mal_id) or []
            for row in by_mal[mal_id]:
                matches = [t for t in times if abs(t - row.release_date) <= MATCH_WITHIN]
                if len(matches) != 1:
                    continue  # none, or more than one: keep the date only
                row.release_date = matches[0]
                row.has_exact_time = True
                row.save(update_fields=["release_date", "has_exact_time"])
                stats["timed"] += 1
        if stop:
            break
    return stats
