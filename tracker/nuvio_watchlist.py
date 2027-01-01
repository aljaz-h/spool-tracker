"""Sending the Spool Watchlist to the Nuvio library (SPL-58).

Titles on the Watchlist (the Watchlist only; other lists stay in Spool) are
added to the Nuvio profile's library as Plan to Watch. Spool reads the
library first and sends only titles that aren't in it under any id Spool
knows the title by, so an item already in Nuvio - and its status - is never
sent, never changed. Nothing is removed.

- Each sent title is kept in the PushedItem ledger and never sent again, so
  a title removed from the library in Nuvio isn't put back.
- A title Spool can't name to Nuvio (no IMDb or TMDB id) is listed, not
  guessed.
- Nothing is sent until the person switched "Send Watchlist" on and
  confirmed the preview.
"""

from datetime import timezone as dt_timezone

from django.utils import timezone

from .integrations import nuvio
from .nuvio_push import PROVIDER, SAMPLE, cached_read, client_id, forget_reads, nuvio_ids, open_session

BATCH = 500  # items per sync_push_library_items call, as Nuvio's apps batch
# Nuvio's "Plan to Watch" status as it is written on the wire.
PLAN_TO_WATCH = "plantowatch"


def _ms(moment):
    return int(moment.astimezone(dt_timezone.utc).timestamp() * 1000)


def watchlist_items(profile):
    """(title, added_at) for each title on the Watchlist, oldest first."""
    from .models import WatchListItem

    items = (
        WatchListItem.objects.filter(watchlist__profile=profile, watchlist__is_watchlist=True)
        .select_related("title")
        .order_by("added_at", "id")
    )
    seen, out = set(), []
    for item in items:
        if item.title_id not in seen:
            seen.add(item.title_id)
            out.append((item.title, item.added_at))
    return out


def kind(content_type):
    """"movie" or "series" for a Nuvio content_type (a TMDB id like tmdb:550
    can be a movie and a show, so an id alone doesn't name one title)."""
    return "movie" if str(content_type or "").lower() == "movie" else "series"


def library_keys(items):
    return {
        (kind(item.get("content_type")), str(item.get("content_id") or "").strip())
        for item in items if item.get("content_id")
    }


def payload(title, added_at, now_ms):
    from .models import MediaType

    poster = title.poster_url if (title.poster_url or "").startswith("http") else None
    return {
        "content_id": nuvio_ids(title)[0],
        "content_type": "movie" if title.media_type == MediaType.MOVIE else "series",
        "name": title.name,
        "poster": poster,
        "poster_shape": "poster",
        "background": None,
        "description": None,
        "release_info": str(title.year) if title.year else None,
        "imdb_rating": None,
        "genres": [],
        "addon_base_url": None,
        "added_at": _ms(added_at),
        "status": PLAN_TO_WATCH,
        "status_updated_at": now_ms,
    }


class Plan:
    def __init__(self):
        self.items = []  # (payload, title)
        self.already = 0
        self.already_titles = []  # in the library already: remembered on a send
        self.sent_before = 0
        self.unmatched = {}

    def preview(self):
        return {
            "to_send": len(self.items),
            "movies": sum(1 for p, _t in self.items if p["content_type"] == "movie"),
            "shows": sum(1 for p, _t in self.items if p["content_type"] == "series"),
            "already": self.already, "sent_before": self.sent_before,
            "unmatched": sorted(self.unmatched.items(), key=lambda kv: kv[1].lower()),
            "samples": [title.name for _p, title in self.items[:SAMPLE]],
        }


def build_plan(profile, library_items, now=None):
    from .models import PushedItem, PushRecord

    now_ms = _ms(now or timezone.now())
    in_library = library_keys(library_items)
    sent = set(
        PushedItem.objects.filter(profile=profile, provider=PROVIDER, kind=PushedItem.Kind.WATCHLIST,
                                  status=PushRecord.Status.SENT).values_list("key", flat=True)
    )
    plan = Plan()
    for title, added_at in watchlist_items(profile):
        if f"title:{title.id}" in sent:
            plan.sent_before += 1
            continue
        ids = nuvio_ids(title)
        if not ids:
            plan.unmatched[title.id] = title.name
            continue
        item = payload(title, added_at, now_ms)
        if in_library.intersection((item["content_type"], i) for i in ids):
            plan.already += 1
            plan.already_titles.append(title)
            continue
        plan.items.append((item, title))
    return plan


def preview(connection):
    """Reads the Nuvio library (or uses what the last preview read, for a few
    minutes), sends nothing."""
    library = cached_read(
        connection, "library", lambda token: nuvio.fetch_library(token, connection.nuvio_profile_id, gentle=False)
    )
    return build_plan(connection.profile, library).preview()


def send(connection):
    """Adds the Watchlist titles the library is missing. Returns (sent, labels)."""
    from .models import PushedItem, PushRecord

    token = open_session(connection, sending="watchlist")
    plan = build_plan(connection.profile, nuvio.fetch_library(token, connection.nuvio_profile_id))
    origin = client_id(connection)
    forget_reads(connection)
    # Titles the library has already (also ones an earlier send delivered
    # even though its answer couldn't be read) are remembered first, so one
    # removed in Nuvio later isn't added back, and a break or failure later
    # in this send doesn't lose them.
    for title in plan.already_titles:
        PushedItem.objects.update_or_create(
            profile=connection.profile, provider=PROVIDER, kind=PushedItem.Kind.WATCHLIST, key=f"title:{title.id}",
            defaults={"value": PLAN_TO_WATCH, "status": PushRecord.Status.SENT, "detail": "already in Nuvio", "attempts": 0},
        )
    sent, labels = 0, []
    for start in range(0, len(plan.items), BATCH):
        batch = plan.items[start:start + BATCH]
        if start:
            nuvio.pause()
        nuvio.push_library_items(token, connection.nuvio_profile_id, [p for p, _t in batch], origin)
        # Kept only once Nuvio took the batch; a failed one goes next time.
        for _p, title in batch:
            PushedItem.objects.update_or_create(
                profile=connection.profile, provider=PROVIDER, kind=PushedItem.Kind.WATCHLIST, key=f"title:{title.id}",
                defaults={"value": PLAN_TO_WATCH, "status": PushRecord.Status.SENT, "detail": "", "attempts": 0},
            )
            labels.append(title.name)
        sent += len(batch)
    return sent, labels
