"""Episode lists from outside TMDB, for shows TMDB doesn't have (0.215.2).

Some shows people watch aren't on TMDB at all, or not any more: One Pace
(a fan re-edit of One Piece, once tv/336584) is the first. For each one
listed in SOURCES, Spool reads a public episode list, keeps the last good
answer in the database and answers TMDB's requests for that one id from
it, in TMDB's own shape. The show then works like any other: seasons,
marking episodes, Up next, progress, the calendar and badges.

- Only the exact TMDB ids in SOURCES. Another show is one more entry.
- What is kept: season and episode numbers, names, descriptions and dates.
  Nothing else in the file is read (One Pace's file also holds download
  links: they are never saved, logged or shown).
- Saved as TmdbCopy rows (parts "src:" and "src:season/N"), next to a
  saved TMDB copy if there is one, which still gives the poster and cast.
- Refreshed once a night (tasks.tmdb_copies_nightly), and only while
  somebody has the show in Spool. The first fetch is queued when the
  show's page is opened. If the list can't be fetched, or its format
  changed, the old episodes stay and the server log says why.
- Season 0 holds the specials, which never count towards progress.
- Watched episodes the list doesn't have (or names differently) are never
  deleted: they stay on their season and are listed (mismatches) in the
  server log and in Settings > Maintenance.
"""

import dataclasses
import datetime
import json
import logging
import re
import time
from collections.abc import Callable

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

BASE_PART = "src:"
SEASON_PART = "src:season/{}"
FETCH_LOCK = "other-source-fetch:{}"
MAX_BYTES = 8 * 1024 * 1024
TIMEOUT = 30
# A new list with fewer than this share of the saved episodes looks broken.
MIN_SHARE = 0.5
NAME_MAX = 255
OVERVIEW_MAX = 4000

_PATH = re.compile(r"^(movie|tv)/(\d+)(?:/(.+))?$")
_SEASON = re.compile(r"^season/(\d+)$")


class Unusable(Exception):
    """The list can't be used: down, too big, not JSON, or a format Spool
    doesn't know. The message is short and never holds the file's content."""

    def __init__(self, reason, down=False):
        super().__init__(reason)
        self.down = down


@dataclasses.dataclass(frozen=True)
class Source:
    key: str
    kind: str
    tmdb_id: int
    url: str
    name: str  # as the page says it: "Episodes come from the {name}."
    credit_url: str
    parse: Callable


# --- One Pace -------------------------------------------------------------


def _text(value, limit):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise Unusable("a name or description is not text")
    return value.strip()[:limit]


def _day(value):
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise Unusable("a date is not text")
    try:
        return datetime.date.fromisoformat(value[:10])
    except ValueError:
        raise Unusable("a date is not a date")


def _number(value, low):
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        raise Unusable("a season or episode number is not a number")
    return value


def parse_one_pace(raw):
    """{"name", "overview", "seasons": {arc: {"name", "overview", "episodes":
    {number: {"name", "overview", "air_date"}}}}} from the OnePacerr list
    (eltharynd/one-pace-api, output/metadata.json). An arc is a season;
    arc 0 holds the specials. Reads only numbers, names, descriptions and
    dates."""
    if not isinstance(raw, dict) or not isinstance(raw.get("arcs"), list) or not raw["arcs"]:
        raise Unusable("no list of arcs")
    seasons = {}
    for arc in raw["arcs"]:
        if not isinstance(arc, dict) or not isinstance(arc.get("episodes"), list):
            raise Unusable("an arc has no list of episodes")
        number = _number(arc.get("arc"), 0)
        if number in seasons:
            raise Unusable("an arc number appears twice")
        episodes = {}
        for ep in arc["episodes"]:
            if not isinstance(ep, dict):
                raise Unusable("an episode is not an object")
            if ep.get("arc") is not None and ep.get("arc") != number:
                raise Unusable("an episode is filed under the wrong arc")
            episode = _number(ep.get("episode"), 1)
            if episode in episodes:
                raise Unusable("an episode number appears twice in an arc")
            episodes[episode] = {
                "name": _text(ep.get("title"), NAME_MAX),
                "overview": _text(ep.get("description"), OVERVIEW_MAX),
                "air_date": _day(ep.get("released")),
            }
        seasons[number] = {
            "name": _text(arc.get("title"), NAME_MAX) or f"Season {number}",
            "overview": _text(arc.get("description"), OVERVIEW_MAX),
            "episodes": episodes,
        }
    if not any(s["episodes"] for n, s in seasons.items() if n > 0):
        raise Unusable("no episodes outside the specials")
    return {
        "name": _text(raw.get("title"), NAME_MAX) or "One Pace",
        "overview": _text(raw.get("description"), OVERVIEW_MAX),
        "seasons": seasons,
    }


ONE_PACE = Source(
    key="onepace",
    kind="tv",
    tmdb_id=336584,
    url="https://raw.githubusercontent.com/eltharynd/one-pace-api/refs/heads/main/output/metadata.json",
    name="OnePacerr community list",
    credit_url="https://github.com/eltharynd/one-pace-api",
    parse=parse_one_pace,
)

SOURCES = {(s.kind, s.tmdb_id): s for s in (ONE_PACE,)}


# --- Looking up -----------------------------------------------------------


def for_ref(kind, tmdb_id):
    return SOURCES.get((kind, tmdb_id))


def for_title(title):
    """The Source for a title, or None. No database query."""
    from . import tmdb_copies

    if title is None:
        return None
    ref = tmdb_copies.tmdb_ref(title)
    return SOURCES.get(ref) if ref else None


def titles(source=None):
    """Titles in Spool that a source answers for."""
    from . import tmdb_copies
    from .models import Title

    wanted = [source] if source else list(SOURCES.values())
    ids = sorted({str(s.tmdb_id) for s in wanted})
    refs = {(s.kind, s.tmdb_id) for s in wanted}
    found = Title.objects.filter(external_ids__tmdb__in=ids).only("id", "external_ids", "media_type")
    return [t for t in found if tmdb_copies.tmdb_ref(t) in refs]


def title_ids():
    return [t.pk for t in titles()]


def saved_on(title):
    """When the source last answered for this title (a date), or None."""
    from .models import TmdbCopy

    source = for_title(title)
    if source is None:
        return None
    row = TmdbCopy.objects.filter(kind=source.kind, tmdb_id=source.tmdb_id, part=BASE_PART).only("checked_at").first()
    return timezone.localtime(row.checked_at).date() if row else None


# --- Building TMDB's shape ------------------------------------------------


def to_tmdb(source, parsed, today):
    """(base, {season: season doc}) in TMDB's shape. The last aired episode
    is the highest (season, episode) out by today, not the newest date:
    the list re-dates older arcs when they are re-released."""
    regular = {n: s for n, s in parsed["seasons"].items() if n > 0}
    out, coming = [], []
    for n, season in regular.items():
        for e, ep in season["episodes"].items():
            if ep["air_date"] and ep["air_date"] > today:
                coming.append((ep["air_date"], n, e))
            else:
                out.append((n, e))

    def episode_ref(n, e):
        ep = parsed["seasons"][n]["episodes"][e]
        return {
            "season_number": n, "episode_number": e, "name": ep["name"],
            "air_date": (ep["air_date"] or today).isoformat(),
        }

    seasons, docs = [], {}
    for n in sorted(parsed["seasons"]):
        season = parsed["seasons"][n]
        dates = [ep["air_date"] for ep in season["episodes"].values() if ep["air_date"]]
        first = min(dates).isoformat() if dates else None
        seasons.append({
            "season_number": n, "name": season["name"], "overview": season["overview"],
            "episode_count": len(season["episodes"]), "air_date": first, "poster_path": None,
        })
        docs[n] = {
            "id": 0, "season_number": n, "name": season["name"], "overview": season["overview"], "air_date": first,
            "episodes": [
                {
                    "episode_number": e, "season_number": n, "name": ep["name"], "overview": ep["overview"],
                    "air_date": ep["air_date"].isoformat() if ep["air_date"] else None,
                    "runtime": None, "still_path": None, "vote_average": None,
                }
                for e, ep in sorted(season["episodes"].items())
            ],
        }
    regular_dates = [ep["air_date"] for s in regular.values() for ep in s["episodes"].values() if ep["air_date"]]
    base = {
        "id": source.tmdb_id,
        "name": parsed["name"],
        "overview": parsed["overview"],
        # The list keeps growing; it never says the show has ended.
        "status": "Returning Series",
        "first_air_date": min(regular_dates).isoformat() if regular_dates else None,
        "seasons": seasons,
        "number_of_seasons": len([n for n, s in regular.items() if s["episodes"]]),
        "number_of_episodes": sum(len(s["episodes"]) for s in regular.values()),
        "last_episode_to_air": episode_ref(*max(out)) if out else None,
        "next_episode_to_air": episode_ref(*min(coming)[1:]) if coming else None,
        "spool_source": source.key,
    }
    return base, docs


# --- Fetching and saving --------------------------------------------------


def download(url):
    """The list's bytes. Raises Unusable (down=True when it couldn't be
    reached). Never returns more than MAX_BYTES."""
    import requests

    try:
        with requests.get(url, timeout=TIMEOUT, stream=True, headers={"User-Agent": "Spool"}) as resp:
            if resp.status_code != 200:
                raise Unusable(f"it answered {resp.status_code}", down=True)
            chunks, size = [], 0
            for chunk in resp.iter_content(64 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise Unusable("it is far bigger than expected")
                chunks.append(chunk)
            return b"".join(chunks)
    except requests.RequestException as exc:
        raise Unusable(f"it could not be reached ({type(exc).__name__})", down=True)


def _saved_episode_count(source):
    from . import tmdb_copies
    from .models import TmdbCopy

    row = TmdbCopy.objects.filter(kind=source.kind, tmdb_id=source.tmdb_id, part=BASE_PART).only("data").first()
    if row is None:
        return None
    return (tmdb_copies.decode(row.data) or {}).get("number_of_episodes") or 0


def _log(title, detail):
    from . import tmdb_copies

    tmdb_copies._log(title, detail)


def refresh(source, fetch=None, now=None):
    """Fetches the source's list and saves it for the show. Returns "saved"
    (something changed), "same", "down", "format" or "untracked" (nobody
    has the show: nothing is fetched). Never raises for a bad list."""
    from . import tmdb_copies
    from .models import TmdbCopy

    now = now or timezone.now()
    tracked = set(tmdb_copies.tracked_titles().values_list("id", flat=True))
    candidates = [t for t in titles(source) if t.pk in tracked]
    if not candidates:
        return "untracked"
    from .models import Title

    title = Title.objects.get(pk=candidates[0].pk)
    try:
        raw = (fetch or download)(source.url)
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise Unusable("it is not JSON")
        parsed = source.parse(data)
        base, docs = to_tmdb(source, parsed, timezone.localdate(now))
        before = _saved_episode_count(source)
        if before and base["number_of_episodes"] < before * MIN_SHARE:
            raise Unusable(f"it lists {base['number_of_episodes']} episodes, Spool has {before}")
    except Unusable as exc:
        reason = "down" if exc.down else "format"
        logger.warning("The %s for %s can't be used: %s. Keeping the saved episodes.", source.name, title.name, exc)
        _log(title, f"{title.name}: the {source.name} can't be used ({exc}). Spool keeps the episodes it has.")
        return reason
    except Exception:
        logger.exception("Reading the %s for %s failed", source.name, title.name)
        _log(title, f"{title.name}: reading the {source.name} failed. Spool keeps the episodes it has.")
        return "format"

    first = not TmdbCopy.objects.filter(kind=source.kind, tmdb_id=source.tmdb_id, part=BASE_PART).exists()
    old = {
        part: bytes(data)
        for part, data in TmdbCopy.objects.filter(
            kind=source.kind, tmdb_id=source.tmdb_id, part__startswith=BASE_PART
        ).values_list("part", "data")
    }
    wanted = {BASE_PART: base, **{SEASON_PART.format(n): doc for n, doc in docs.items()}}
    changed = set(old) != set(wanted) or any(old.get(p) != tmdb_copies.encode(d) for p, d in wanted.items())
    with transaction.atomic():
        for part, doc in wanted.items():
            tmdb_copies._save_part(title, source.kind, source.tmdb_id, part, doc, now)
        TmdbCopy.objects.filter(kind=source.kind, tmdb_id=source.tmdb_id, part__startswith=BASE_PART).exclude(
            part__in=list(wanted)
        ).delete()
        _quietly_mark(title, source, base, now, first)
    tmdb_copies.invalidate()
    if changed:
        _apply(title)
    found = mismatches(title)
    if changed and found:
        listed = "; ".join(_describe(m) for m in found[:20])
        more = f" and {len(found) - 20} more" if len(found) > 20 else ""
        _log(title, f"{title.name}: {len(found)} watched episode(s) don't match the {source.name}: {listed}{more}. Nothing was deleted.")
    return "saved" if changed else "same"


def _quietly_mark(title, source, base, now, first):
    """Not on TMDB, without the removal's announcement, IMDb switch or
    episode fill (tmdb_copies.mark_removed). The highest season is noted
    first, so a first fill sends no "Season 36 is out"."""
    from .models import Title

    fields = {}
    if title.tmdb_removed_on is None:
        fields.update(tmdb_removed_on=timezone.localdate(now), tmdb_rechecked_at=now)
    highest = max((s["season_number"] for s in base["seasons"] if s["season_number"]), default=None)
    if first and highest and (title.known_season or 0) < highest:
        fields["known_season"] = highest
    if fields:
        Title.objects.filter(pk=title.pk).update(**fields)
        for name, value in fields.items():
            setattr(title, name, value)
    if first:
        _log(title, f"{title.name}: not on TMDB; its episodes now come from the {source.name}.")


def _apply(title):
    """Saves the seasons, the calendar and the recount like for any show."""
    from . import title_details
    from .integrations import tmdb
    from .release_sync import sync_title_releases

    source = for_title(title)
    try:
        details = tmdb.get_full_details(source.kind, source.tmdb_id, with_credits=True)
        if details:
            title_details.apply_details(title, details)
    except Exception:
        logger.exception("Saving the seasons of title %s from the %s failed", title.pk, source.name)
    try:
        sync_title_releases(title, skip_tvmaze=True)
    except Exception:
        logger.exception("The calendar of title %s from the %s failed", title.pk, source.name)
    try:
        title_details.recount_quietly([title.pk])
    except Exception:
        logger.exception("Recounting after the %s for title %s failed", source.name, title.pk)


def mark_removed(title, now=None):
    """tmdb_copies.mark_removed for a title a source answers for: marked
    quietly, and the list is fetched (in the worker) if it isn't saved."""
    from .models import Title

    now = now or timezone.now()
    if title.tmdb_removed_on is None:
        title.tmdb_removed_on = timezone.localdate(now)
        title.tmdb_rechecked_at = now
        Title.objects.filter(pk=title.pk).update(tmdb_removed_on=title.tmdb_removed_on, tmdb_rechecked_at=now)
    from . import tmdb_copies

    tmdb_copies.invalidate()
    queue_fetch(title)
    return "removed"


def queue_fetch(title):
    """The show's page was opened (or TMDB said 404) and nothing is saved
    yet: fetch the list in the worker, at most once an hour. Never raises."""
    from django.conf import settings

    from .models import TmdbCopy

    source = for_title(title)
    if source is None:
        return False
    try:
        if TmdbCopy.objects.filter(kind=source.kind, tmdb_id=source.tmdb_id, part=BASE_PART).exists():
            return False
        if not getattr(settings, "BADGE_REBUILD_IN_BACKGROUND", True):
            return False  # the test suite: no worker
        if not cache.add(FETCH_LOCK.format(source.key), 1, 3600):
            return False
        from .tasks import other_source_refresh

        other_source_refresh.apply_async((source.key,), countdown=5, retry=False)
        return True
    except Exception:
        logger.warning("Queueing the %s for title %s failed", source.name, title.pk, exc_info=True)
        return False


def by_key(key):
    return next((s for s in SOURCES.values() if s.key == key), None)


def nightly(fetch=None, now=None):
    """Every source whose show somebody has: {key: result}."""
    results = {}
    for source in SOURCES.values():
        try:
            results[source.key] = refresh(source, fetch=fetch, now=now)
        except Exception:
            logger.exception("Refreshing the %s failed", source.name)
            results[source.key] = "error"
    return results


# --- Watches the list doesn't have ---------------------------------------


def _norm(name):
    return re.sub(r"[^0-9a-z]+", " ", (name or "").casefold()).strip()


def source_episodes(source):
    """{(season, episode): name} from the saved list."""
    from . import tmdb_copies
    from .models import TmdbCopy

    found = {}
    rows = TmdbCopy.objects.filter(kind=source.kind, tmdb_id=source.tmdb_id, part__startswith="src:season/")
    for row in rows.only("data"):
        doc = tmdb_copies.decode(row.data) or {}
        for ep in doc.get("episodes") or []:
            found[(doc.get("season_number"), ep.get("episode_number"))] = ep.get("name") or ""
    return found


def mismatches(title):
    """Watched episodes of the title that the saved list doesn't have, or
    names differently: [{"season", "episode", "name", "list_name", "plays"}].
    Empty when nothing is saved yet. They stay in Spool either way."""
    from django.db.models import Count

    from .models import Episode

    source = for_title(title)
    if source is None:
        return []
    listed = source_episodes(source)
    if not listed:
        return []
    found = []
    rows = (
        Episode.objects.filter(title=title, watch_events__isnull=False)
        .annotate(plays=Count("watch_events"))
        .order_by("season", "episode")
    )
    for ep in rows:
        key = (ep.season, ep.episode)
        if key not in listed:
            found.append({"season": ep.season, "episode": ep.episode, "name": ep.name, "list_name": None, "plays": ep.plays})
        elif ep.name and listed[key] and _norm(ep.name) != _norm(listed[key]):
            found.append({"season": ep.season, "episode": ep.episode, "name": ep.name, "list_name": listed[key], "plays": ep.plays})
    return found


def _describe(m):
    code = f"S{m['season']}E{m['episode']}"
    if m["list_name"] is None:
        return f"{code} {m['name'] or '(no name)'} is not on the list"
    return f"{code} is \"{m['name']}\" in Spool, \"{m['list_name']}\" on the list"


# --- Answering TMDB's requests -------------------------------------------


def _memo(key, build):
    from . import tmdb_copies

    now = time.monotonic()
    with tmdb_copies._memo_lock:
        hit = tmdb_copies._parts.get(key)
    if hit and (now - hit[0] < tmdb_copies.MEMO_SECONDS or tmdb_copies._in_pool_thread()):
        return hit[1]
    if tmdb_copies._in_pool_thread():
        return None
    doc = build()
    with tmdb_copies._memo_lock:
        if len(tmdb_copies._parts) > 512:
            tmdb_copies._parts.clear()
        tmdb_copies._parts[key] = (now, doc)
    return doc


def _merged_base(kind, tmdb_id, title_id):
    """The list's seasons and episodes over what else Spool has for the
    show: a saved TMDB copy, else its own records (poster, cast, genres)."""
    from . import tmdb_copies
    from .models import Title

    def build():
        src = tmdb_copies._load_part(kind, tmdb_id, BASE_PART)
        if src is None:
            return None
        other = tmdb_copies._load_part(kind, tmdb_id, "")
        if other is None:
            title = Title.objects.filter(pk=title_id).prefetch_related("genres").first()
            other = tmdb_copies._standin_base(kind, tmdb_id, title) if title else {}
        doc = {k: v for k, v in other.items() if k not in ("spool_standin", "spool_year")}
        doc.update({k: v for k, v in src.items() if v is not None or k in ("last_episode_to_air", "next_episode_to_air")})
        doc["overview"] = src.get("overview") or other.get("overview") or ""
        pictures = (tmdb_copies._load_part(kind, tmdb_id, "images") or {}).get("files")
        return tmdb_copies._rewrite_pictures(doc, pictures) if pictures else doc

    return _memo((kind, tmdb_id, "src:merged"), build)


def _season(kind, tmdb_id, number, title_id):
    """The list's season, plus watched episodes of it the list doesn't
    have (kept, never deleted)."""
    from . import tmdb_copies
    from .models import Episode

    def build():
        doc = tmdb_copies._load_part(kind, tmdb_id, SEASON_PART.format(number))
        extra = list(
            Episode.objects.filter(title_id=title_id, season=number, watch_events__isnull=False)
            .distinct().order_by("episode")
        )
        if doc is None and not extra:
            return None
        doc = dict(doc or {"id": 0, "season_number": number, "name": f"Season {number}", "air_date": None})
        episodes = list(doc.get("episodes") or [])
        have = {ep.get("episode_number") for ep in episodes}
        for ep in extra:
            if ep.episode not in have:
                episodes.append({
                    "episode_number": ep.episode, "season_number": number, "name": ep.name, "overview": "",
                    "air_date": None, "runtime": ep.runtime_minutes, "still_path": None, "vote_average": None,
                })
        doc["episodes"] = sorted(episodes, key=lambda e: e.get("episode_number") or 0)
        return doc

    return _memo((kind, tmdb_id, f"src:s{number}"), build)


def answer(path):
    """TMDB's answer for path from the saved list, or None (not a source's
    show, nothing saved yet, or a part the list doesn't give)."""
    from . import tmdb_copies

    match = _PATH.match(path)
    if not match:
        return None
    kind, tmdb_id, sub = match.group(1), int(match.group(2)), match.group(3) or ""
    if (kind, tmdb_id) not in SOURCES:
        return None
    index = tmdb_copies._index()
    if index is None:
        return None
    title_id = index.get("sources", {}).get((kind, tmdb_id))
    if title_id is None:
        return None
    season = _SEASON.match(sub)
    if season:
        return _season(kind, tmdb_id, int(season.group(1)), title_id)
    base = _merged_base(kind, tmdb_id, title_id)
    if not sub or base is None:
        return base
    part = base.get(sub)
    return part if isinstance(part, dict) else None


def prepare(kind, tmdb_id):
    """Loads the saved list into this process before a page starts its
    thread pool (tmdb_copies.prepare)."""
    from . import tmdb_copies

    if (kind, tmdb_id) not in SOURCES:
        return
    index = tmdb_copies._index()
    title_id = (index or {}).get("sources", {}).get((kind, tmdb_id))
    if title_id is None:
        return
    base = _merged_base(kind, tmdb_id, title_id)
    for season in (base or {}).get("seasons") or []:
        _season(kind, tmdb_id, season.get("season_number"), title_id)
