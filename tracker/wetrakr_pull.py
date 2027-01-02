"""SPL-65: ratings, the Watchlist and lists from WeTrakr into Spool.

Spool could already send these to WeTrakr (tracker/wetrakr_push.py); this is
the other direction. Per person and off by default, three switches: Get
ratings, Get watchlist, Get lists, used once (moving to Spool) or on every
sync (keep in sync).

The rules:

- Nothing is written before the person has seen a preview and confirmed it.
  check() reads WeTrakr and classifies every entry against Spool, read-only;
  apply() writes, and classifies again first, so it never acts on a stale
  preview.
- Only adds. Something set in Spool is never overwritten: a title already
  rated in Spool keeps its score, a season rating stays, a list item stays.
  Removing something on WeTrakr removes nothing in Spool.
- Running it twice adds nothing twice: every add is "if not there yet".
- No loop with "Both ways": everything added here is written to the send
  ledger (PushedItem) as already sent, with the same value, so the send never
  sends it back. Anything Spool sent comes back as "already in Spool".
- Spool keeps a rating on a watch (like the title page does), so a WeTrakr
  rating of a movie or show goes onto the latest watch that has none. A title
  Spool has no watch of is not given one: it is listed as "not watched in
  Spool" instead (a rating never invents a watch). WeTrakr rates 0 to 10 with
  one decimal; Spool 1 to 10, so it is rounded (half up), and a 0 is listed,
  not imported. Episode ratings have no place in Spool (it rates shows and
  seasons) and are only counted.
- A list locked by WeTrakr's free plan (420 on its items) can't be read: it
  is named in the preview.
"""

import logging

import requests

from django.utils import timezone

from . import title_matching
from .integrations import wetrakr
from .models import (
    MediaType,
    PushedItem,
    PushRecord,
    SeasonRating,
    WatchEvent,
    WatchList,
    WatchListItem,
)

logger = logging.getLogger(__name__)

PROVIDER = "wetrakr"
PAGE_SIZE = 100
MAX_PAGES = 200
NOT_FOUND_SHOWN = 200

OPTIONS = (
    ("ratings", "Get ratings",
     "Movie, show and season ratings. Goes onto your latest watch that has no rating yet; a score set in Spool stays."),
    ("watchlist", "Get watchlist",
     "WeTrakr's planning list into your Watchlist. Titles you have already watched are left out."),
    ("lists", "Get lists",
     "Your WeTrakr lists, as private Spool lists with the same names. Titles are only added."),
    ("statuses", "Get show statuses",
     ("On hold and Dropped, and picking a show up again. This one changes a show's status in Spool; "
      "if it changed on both sides, the newest change wins. Watches and finished shows are never changed.")),
    ("progress", "Get Continue watching",
     ("Where you left a movie or episode halfway on WeTrakr, onto Continue watching. This one moves a position "
      "in Spool; if it changed on both sides, the newest wins. Watches and statuses are never changed.")),
)
OPTION_KEYS = tuple(key for key, _label, _help in OPTIONS)
_KIND_TYPE = {"movie": MediaType.MOVIE, "show": MediaType.TV}


def wanted(account):
    return [key for key in OPTION_KEYS if key in (account.wetrakr_pull_options or [])]


def confirmed(account):
    return [key for key in wanted(account) if key in (account.wetrakr_pull_confirmed or [])]


# --- reading WeTrakr ---------------------------------------------------------


def _year(date):
    head = (date or "")[:4]
    return int(head) if head.isdigit() else None


def _title_entry(obj, kind):
    """A WeTrakr media object -> what Spool needs to find the title."""
    obj = obj or {}
    ids = obj.get("ids") or {}
    date = obj.get("release_date") if kind == "movie" else obj.get("first_air_date")
    return {
        "kind": kind, "wetrakr_id": obj.get("id"), "name": (obj.get("title") or obj.get("name") or "")[:255],
        "year": _year(date), "tmdb": ids.get("tmdb"), "imdb": ids.get("imdb"),
    }


def _rating_of(obj):
    user = ((obj or {}).get("interactions") or {}).get("user") or {}
    value = user.get("rating", (obj or {}).get("rating"))
    if isinstance(value, dict):
        # WeTrakr's docs: interactions.user.rating is {"rating": 9, "rated_at": ...}
        value = value.get("rating")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pages(get, path, params=None):
    """Every row of a paged GET (page/limit, X-Pagination-Page-Count)."""
    rows, page = [], 1
    while page <= MAX_PAGES:
        data, page_count = get(path, {**(params or {}), "page": page, "limit": PAGE_SIZE})
        rows.extend(data or [])
        if page >= page_count or not data:
            break
        page += 1
    return rows


def fetch(get, options, since=None):
    """Reads what the switched-on options need. get(path, params) -> (data,
    page_count): a budget-checked, counted WeTrakr GET (see tasks). since: an
    ISO date, for keep-in-sync runs (only what changed). Returns the raw,
    normalized entries: {"ratings": [...], "episode_ratings": n,
    "watchlist": [...], "lists": [...]}."""
    params = {"from_date": since} if since else {}
    out = {}
    if "ratings" in options:
        ratings = []
        for target, kind in (("movies", "movie"), ("shows", "show")):
            for obj in _pages(get, f"/sync/ratings/{target}", params):
                if (obj or {}).get("status") == "removed" or obj.get("removed_at"):
                    continue
                ratings.append({**_title_entry(obj, kind), "rating": _rating_of(obj)})
        for obj in _pages(get, "/sync/ratings/seasons", params):
            if (obj or {}).get("status") == "removed" or obj.get("removed_at"):
                continue
            show = obj.get("show") or {}
            number = obj.get("number", obj.get("season_number"))
            ratings.append({**_title_entry(show, "show"), "kind": "season", "season": number, "rating": _rating_of(obj)})
        out["ratings"] = ratings
        if not since:
            counters, _ = get("/sync/ratings/counters", {})
            out["episode_ratings"] = int((counters or {}).get("episodes") or 0)
    if "watchlist" in options:
        watchlist = []
        for target, kind in (("movies", "movie"), ("shows", "show")):
            watchlist.extend(_title_entry(obj, kind) for obj in _pages(get, f"/sync/tracking/planning/{target}", params))
        out["watchlist"] = watchlist
    if "lists" in options:
        lists = []
        remote_lists, _ = get("/sync/lists", params)
        for remote in remote_lists or []:
            permissions = remote.get("permissions") or {}
            if permissions and not permissions.get("is_owner", True):
                continue
            if remote.get("status") == "removed":
                continue  # deleted on WeTrakr (from_date answers name them): nothing in Spool changes
            entry = {"remote_id": remote.get("id"), "name": (remote.get("name") or "")[:100], "locked": False, "items": [],
                     "private": remote.get("privacy") == "private"}
            try:
                for obj in _pages(get, f"/sync/lists/{remote.get('id')}/items"):
                    kind = obj.get("type")
                    if kind in ("movie", "show"):
                        entry["items"].append(_title_entry(obj, kind))
            except wetrakr.WeTrakrListLocked:
                entry["locked"] = True
            except requests.HTTPError as e:
                if e.response is None or e.response.status_code != 404:
                    raise
                continue  # gone since the list of lists was read
            lists.append(entry)
        out["lists"] = lists
    if "statuses" in options:
        from . import wetrakr_statuses

        out["statuses"] = wetrakr_statuses.read_remote(get)
    if "progress" in options:
        from . import wetrakr_progress

        out["progress"] = wetrakr_progress.read_remote(get)
    return out


# --- matching ------------------------------------------------------------------


class _Matcher:
    """Finds each WeTrakr title in Spool once per run, read-only (resolve) or
    creating it (create=True, only when something is actually added)."""

    def __init__(self):
        self.cache = {}

    def find(self, entry):
        key = (entry["kind"] if entry["kind"] != "season" else "show", entry.get("wetrakr_id"), entry.get("tmdb"),
               entry.get("imdb"), entry.get("name"))
        if key not in self.cache:
            media_type = _KIND_TYPE["movie" if entry["kind"] == "movie" else "show"]
            self.cache[key] = title_matching.resolve_title_match(
                media_type, PROVIDER, entry.get("wetrakr_id"), name=entry.get("name") or None, year=entry.get("year"),
                tmdb_id=entry.get("tmdb"), imdb_id=entry.get("imdb"),
            )
        return self.cache[key]

    def create(self, entry):
        media_type = _KIND_TYPE["movie" if entry["kind"] == "movie" else "show"]
        return title_matching.apply_title_match(
            media_type, PROVIDER, entry.get("wetrakr_id"), name=entry.get("name") or None, year=entry.get("year"),
            tmdb_id=entry.get("tmdb"), imdb_id=entry.get("imdb"),
        )


def _label(entry):
    name = entry.get("name") or f"WeTrakr title {entry.get('wetrakr_id')}"
    if entry.get("kind") == "season":
        return f"{name} season {entry.get('season')}"
    return f"{name} ({entry['year']})" if entry.get("year") else name


def _spool_rating(value):
    """WeTrakr's 0-10 (one decimal) -> Spool's 1-10, rounded half up. None
    for 0 (no Spool equivalent) or anything unreadable."""
    if value is None:
        return None
    rounded = int(value + 0.5)
    return rounded if 1 <= rounded <= 10 else None


def _ledger(profile, kind, key, value):
    """Marks something that came from WeTrakr as already sent, so a send
    (Both ways) never sends it back."""
    PushedItem.objects.update_or_create(
        profile=profile, provider=PROVIDER, kind=kind, key=key,
        defaults={"value": str(value)[:60], "status": PushRecord.Status.SENT, "detail": "came from WeTrakr", "attempts": 0},
    )


def _was_here(profile, kind, key, value=None):
    """True when this already came in from WeTrakr (or was sent there) with
    this value: if Spool doesn't have it now, it was removed in Spool, and is
    not brought back."""
    rows = PushedItem.objects.filter(profile=profile, provider=PROVIDER, kind=kind, key=key, status=PushRecord.Status.SENT)
    if value is not None:
        rows = rows.filter(value=str(value)[:60])
    return rows.exists()


# --- classify (read-only) and apply ---------------------------------------------


def _rating_state(profile, entry, match):
    rating = _spool_rating(entry.get("rating"))
    if rating is None:
        return "zero", None
    title = match.existing_title
    if title is None:
        return ("not_watched" if match.tmdb_id else "not_found"), None
    if entry["kind"] == "season":
        if entry.get("season") is None:
            return "not_found", None
        if SeasonRating.objects.filter(profile=profile, title=title, season=entry["season"]).exists():
            return "already", title
        if _was_here(profile, PushedItem.Kind.RATING, f"season:{title.id}:{entry['season']}", rating):
            return "removed", title
        return "new", title
    events = WatchEvent.objects.filter(profile=profile, title=title)
    if events.filter(user_rating__isnull=False).exists():
        return "already", title
    if events.exists():
        kind = "movie" if title.media_type == MediaType.MOVIE else "show"
        if _was_here(profile, PushedItem.Kind.RATING, f"{kind}:{title.id}", rating):
            return "removed", title
        return "new", title
    return "not_watched", title


def _watchlist_state(profile, entry, match):
    title = match.existing_title
    if title is None:
        return ("new", None) if match.tmdb_id else ("not_found", None)
    if WatchEvent.objects.filter(profile=profile, title=title).exists():
        return "watched", title
    if WatchListItem.objects.filter(watchlist__profile=profile, watchlist__is_watchlist=True, title=title).exists():
        return "already", title
    if _was_here(profile, PushedItem.Kind.WATCHLIST, f"title:{title.id}"):
        return "removed", title
    return "new", title


def _spool_list_for(profile, remote_id, name):
    """The Spool list a WeTrakr list goes into: the one Spool itself sent
    there (send ledger), else the profile's own list of that name, else None
    (a new one is made when something is added)."""
    sent = PushedItem.objects.filter(
        profile=profile, provider=PROVIDER, kind=PushedItem.Kind.LIST, value=str(remote_id), status=PushRecord.Status.SENT,
    ).first()
    if sent is not None:
        list_id = sent.key.partition(":")[2]
        found = (
            WatchList.objects.filter(profile=profile, pk=list_id, is_watchlist=False, is_shared=False).first()
            if list_id.isdigit() else None
        )
        if found is not None:
            return found
    # Never a list shared with the household: that would show this to others.
    return WatchList.objects.filter(profile=profile, name=name, is_watchlist=False, is_shared=False).order_by("id").first()


def _list_item_state(profile, entry, match, spool_list):
    title = match.existing_title
    if title is None:
        return ("new", None) if match.tmdb_id else ("not_found", None)
    if spool_list is not None and WatchListItem.objects.filter(watchlist=spool_list, title=title).exists():
        return "already", title
    if spool_list is not None and _was_here(profile, PushedItem.Kind.LIST_ITEM, f"{spool_list.id}:{title.id}"):
        return "removed", title
    return "new", title


def classify(profile, data):
    """The preview: counts per option, the titles that weren't found, locked
    lists. Writes nothing."""
    matcher = _Matcher()
    preview = {}
    if "ratings" in data:
        counts = {"new": 0, "already": 0, "removed": 0, "not_watched": 0, "zero": 0, "not_found": 0}
        not_found, not_watched, samples = [], [], []
        for entry in data["ratings"]:
            state, _title = _rating_state(profile, entry, matcher.find(entry))
            counts[state] += 1
            if state == "not_found":
                not_found.append(_label(entry))
            elif state == "not_watched":
                not_watched.append(_label(entry))
            elif state == "new" and len(samples) < 8:
                samples.append(f"{_label(entry)}: {_spool_rating(entry.get('rating'))}")
        preview["ratings"] = {**counts, "episodes": data.get("episode_ratings", 0), "samples": samples,
                              "not_found_titles": not_found[:NOT_FOUND_SHOWN],
                              "not_watched_titles": not_watched[:NOT_FOUND_SHOWN]}
    if "watchlist" in data:
        counts = {"new": 0, "already": 0, "removed": 0, "watched": 0, "not_found": 0}
        not_found, samples = [], []
        for entry in data["watchlist"]:
            state, _title = _watchlist_state(profile, entry, matcher.find(entry))
            counts[state] += 1
            if state == "not_found":
                not_found.append(_label(entry))
            elif state == "new" and len(samples) < 8:
                samples.append(_label(entry))
        preview["watchlist"] = {**counts, "samples": samples, "not_found_titles": not_found[:NOT_FOUND_SHOWN]}
    if "lists" in data:
        rows, not_found = [], []
        for remote in data["lists"]:
            spool_list = _spool_list_for(profile, remote["remote_id"], remote["name"])
            row = {"name": remote["name"], "locked": remote["locked"], "new": 0, "already": 0, "removed": 0, "not_found": 0,
                   "into": spool_list.name if spool_list else ""}
            for entry in remote["items"]:
                state, _title = _list_item_state(profile, entry, matcher.find(entry), spool_list)
                row[state] += 1
                if state == "not_found":
                    not_found.append(f"{_label(entry)} ({remote['name']})")
            rows.append(row)
        preview["lists"] = {"lists": rows, "not_found_titles": not_found[:NOT_FOUND_SHOWN]}
    if "statuses" in data:
        from . import wetrakr_statuses

        result = wetrakr_statuses.plan(profile, data["statuses"])
        preview["statuses"] = {
            "new": len(result["to_spool"]),
            "samples": [wetrakr_statuses.label(item) for item in result["to_spool"][:8]],
            "spool_newer": len(result["to_wetrakr"]),
            "unknown": len(result["unknown"]),
        }
    if "progress" in data:
        from . import wetrakr_progress

        result = wetrakr_progress.plan(profile, data["progress"])
        preview["progress"] = {
            "new": len(result["to_spool"]),
            "samples": [wetrakr_progress.label(item) for item in result["to_spool"][:8]],
            "spool_newer": result["spool_newer"],
            "left_out": result["left_out"],
            "unknown": len(result["unknown"]),
        }
    return preview


def apply(profile, data, labels_out=None):
    """Adds what classify() calls new, checking each again first. Returns
    {"ratings": n, "watchlist": n, "list_items": n, "lists_made": n,
    "not_found": [...]}."""
    from .watchlists import ensure_watchlist

    matcher = _Matcher()
    added = {"ratings": 0, "watchlist": 0, "list_items": 0, "lists_made": 0, "statuses": 0, "progress": 0}
    not_found = []

    def note(text):
        if labels_out is not None:
            labels_out.append(text)

    for entry in data.get("ratings", []):
        state, title = _rating_state(profile, entry, matcher.find(entry))
        if state == "not_found":
            not_found.append(_label(entry))
        if state != "new":
            continue
        rating = _spool_rating(entry["rating"])
        if entry["kind"] == "season":
            _, created = SeasonRating.objects.get_or_create(
                profile=profile, title=title, season=entry["season"], defaults={"rating": rating},
            )
            if created:
                _ledger(profile, PushedItem.Kind.RATING, f"season:{title.id}:{entry['season']}", rating)
        else:
            latest = WatchEvent.objects.filter(profile=profile, title=title).order_by("-watched_at", "-id").first()
            if latest is None or latest.user_rating is not None:
                continue
            latest.user_rating = rating
            latest.save(update_fields=["user_rating"])
            kind = "movie" if title.media_type == MediaType.MOVIE else "show"
            _ledger(profile, PushedItem.Kind.RATING, f"{kind}:{title.id}", rating)
        added["ratings"] += 1
        note(f"Rated {_label(entry)}: {rating}")

    if data.get("watchlist"):
        watchlist = None
        for entry in data["watchlist"]:
            state, title = _watchlist_state(profile, entry, matcher.find(entry))
            if state == "not_found":
                not_found.append(_label(entry))
            if state != "new":
                continue
            title = title or matcher.create(entry)
            if WatchEvent.objects.filter(profile=profile, title=title).exists():
                continue
            watchlist = watchlist or ensure_watchlist(profile)
            _item, created = WatchListItem.objects.get_or_create(
                watchlist=watchlist, title=title, defaults={"position": watchlist.items.count()},
            )
            _ledger(profile, PushedItem.Kind.WATCHLIST, f"title:{title.id}", "planning")
            if created:
                added["watchlist"] += 1
                note(f"{title.name} (Watchlist)")

    for remote in data.get("lists", []):
        if remote["locked"]:
            continue
        spool_list = _spool_list_for(profile, remote["remote_id"], remote["name"])
        for entry in remote["items"]:
            state, title = _list_item_state(profile, entry, matcher.find(entry), spool_list)
            if state == "not_found":
                not_found.append(f"{_label(entry)} ({remote['name']})")
            if state != "new":
                continue
            if spool_list is None:
                spool_list = WatchList.objects.create(profile=profile, name=remote["name"] or "WeTrakr list")
                added["lists_made"] += 1
            if remote.get("private"):
                # Only a private WeTrakr list becomes where Spool sends this
                # list's items (Both ways); a public one is never written to.
                _ledger(profile, PushedItem.Kind.LIST, f"list:{spool_list.id}", remote["remote_id"])
            title = title or matcher.create(entry)
            _item, created = WatchListItem.objects.get_or_create(
                watchlist=spool_list, title=title, defaults={"position": spool_list.items.count()},
            )
            _ledger(profile, PushedItem.Kind.LIST_ITEM, f"{spool_list.id}:{title.id}", remote["remote_id"])
            if created:
                added["list_items"] += 1
                note(f"{title.name} ({spool_list.name})")

    if "statuses" in data:
        from . import wetrakr_statuses

        result = wetrakr_statuses.plan(profile, data["statuses"])
        wetrakr_statuses.record_agreed(profile, result["agree"])
        changed = wetrakr_statuses.apply_to_spool(profile, result["to_spool"])
        added["statuses"] = len(changed)
        if labels_out is not None:
            labels_out.extend(changed)

    if "progress" in data:
        from . import wetrakr_progress

        result = wetrakr_progress.plan(profile, data["progress"])
        wetrakr_progress.record_agreed(profile, result["agree"])
        moved = wetrakr_progress.apply_to_spool(profile, result["to_spool"])
        added["progress"] = len(moved)
        if labels_out is not None:
            labels_out.extend(moved)

    return {**added, "not_found": not_found[:NOT_FOUND_SHOWN], "at": timezone.now().isoformat()}


def has_anything(preview):
    """True when a preview would add something."""
    return bool(
        (preview.get("ratings") or {}).get("new")
        or (preview.get("watchlist") or {}).get("new")
        or any(row.get("new") for row in (preview.get("lists") or {}).get("lists", []))
        or (preview.get("statuses") or {}).get("new")
        or (preview.get("progress") or {}).get("new")
    )


def entry_count(data):
    return len(data.get("ratings", [])) + len(data.get("watchlist", [])) + len(data.get("statuses", [])) + len(
        data.get("progress", [])) + sum(
        len(r["items"]) for r in data.get("lists", [])
    )

