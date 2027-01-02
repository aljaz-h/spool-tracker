"""SPL-66: a show's status - On hold, Dropped, or neither (watching) - kept
the same in Spool and WeTrakr. Per person and off by default: "Get show
statuses" (Get from WeTrakr) and "Send show statuses" (the send options) each
switch on one direction.

How it decides, per show (a three-way compare, so nothing goes back and forth):

- The send ledger (PushedItem, kind STATUS) holds the state both sides last
  agreed on: "hold", "dropped" or "-" (neither).
- Only Spool moved away from it -> sent to WeTrakr. Only WeTrakr moved ->
  set in Spool. Both moved to different states -> the newest change wins
  (WeTrakr's tracked_at against WatchProgress.status_changed_at; a Spool row
  with no stamp keeps Spool's state).
- The first time (no ledger row), a status set on one side wins over
  "neither" on the other.

What it never does: create or remove a watch, touch a show Spool counts as
finished (COMPLETED), bring back a show whose progress was removed in Spool,
or send "watched"/"none". "Neither" reaching a show that is On hold or Dropped
on the other side means it was picked up again: it becomes Watching there.

WeTrakr's own lists: only hold and dropped are read (watching, waiting and
watched all mean "neither" here). WeTrakr calls On hold "hold" when sending
and still answers "paused" (its docs)."""

from datetime import datetime

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import wetrakr_pull, wetrakr_push
from .models import MediaType, PushedItem, PushRecord, Title, WatchProgress

PROVIDER = "wetrakr"
HOLD, DROPPED, NEITHER = "hold", "dropped", "-"
# A show Spool dropped out of status sync (its progress removed in Spool).
GONE = "x"
WRITE_BATCH = 100
SAMPLE = 8

_SPOOL_STATE = {WatchProgress.Status.ON_HOLD: HOLD, WatchProgress.Status.DROPPED: DROPPED}
_SPOOL_STATUS = {HOLD: WatchProgress.Status.ON_HOLD, DROPPED: WatchProgress.Status.DROPPED}
_LABELS = {HOLD: "On hold", DROPPED: "Dropped", NEITHER: "Watching"}
# The /sync/tracking/{status}/shows lists read, and what each means here.
REMOTE_LISTS = (("hold", HOLD), ("dropped", DROPPED))
# last_activities fields (shows) that move when a show enters or leaves those.
STAMP_FIELDS = (
    "last_tracking_hold_at", "last_tracking_paused_at", "last_tracking_dropped_at",
    "last_tracking_watching_at", "last_tracking_removed_at",
)


def stamps(activities):
    shows = (activities or {}).get("shows") or {}
    return {field: shows.get(field) or "" for field in STAMP_FIELDS}


def _parse(value):
    if isinstance(value, datetime):
        return value
    return parse_datetime(value) if isinstance(value, str) and value else None


def read_remote(get):
    """[{"entry": title entry, "state": "hold"|"dropped", "at": ISO}] for the
    shows On hold or Dropped on WeTrakr. get(path, params) -> (data, page_count)."""
    rows = []
    for list_name, state in REMOTE_LISTS:
        for obj in wetrakr_pull._pages(get, f"/sync/tracking/{list_name}/shows", {"extended": "interactions"}):
            if not isinstance(obj, dict):
                continue
            # WeTrakr's docs: the date of the status is only in
            # interactions.user.tracking.last (with extended=interactions).
            last = (((obj.get("interactions") or {}).get("user") or {}).get("tracking") or {}).get("last") or {}
            rows.append({"entry": wetrakr_pull._title_entry(obj, "show"), "state": state,
                         "at": (last.get("tracked_at") if isinstance(last, dict) else None) or obj.get("tracked_at") or ""})
    return rows


def _match_remote(rows):
    """{title_id: {"state", "at", "title"}} for the rows Spool knows, and the
    labels of those it doesn't (a status alone never creates a title)."""
    matcher = wetrakr_pull._Matcher()
    matched, unknown = {}, []
    for row in rows:
        match = matcher.find(row["entry"])
        title = match.existing_title
        if title is None or title.media_type == MediaType.MOVIE:
            unknown.append(wetrakr_pull._label(row["entry"]))
            continue
        matched[title.id] = {"state": row["state"], "at": _parse(row["at"]), "title": title}
    return matched, unknown


def _ledger(profile):
    return {
        int(item.key.partition(":")[2]): item
        for item in PushedItem.objects.filter(profile=profile, provider=PROVIDER, kind=PushedItem.Kind.STATUS)
        if item.key.partition(":")[2].isdigit()
    }


def _save(profile, title_id, value, status=PushRecord.Status.SENT, detail=""):
    PushedItem.objects.update_or_create(
        profile=profile, provider=PROVIDER, kind=PushedItem.Kind.STATUS, key=f"show:{title_id}",
        defaults={"value": value, "status": status, "detail": detail[:255], "attempts": 0},
    )


def _decide(spool, remote, agreed, spool_at, remote_at):
    """("agree"|"to_spool"|"to_wetrakr", state)."""
    if spool == remote:
        return "agree", spool
    if agreed is None:  # first time: a status beats "neither"
        if spool == NEITHER:
            return "to_spool", remote
        if remote == NEITHER:
            return "to_wetrakr", spool
    elif spool == agreed:
        return "to_spool", remote
    elif remote == agreed:
        return "to_wetrakr", spool
    # Both moved: the newest change wins. No Spool stamp -> Spool's stays.
    if spool_at is not None and remote_at is not None and remote_at > spool_at:
        return "to_spool", remote
    return "to_wetrakr", spool


def plan(profile, remote_rows, removed_at=None, sent_titles=frozenset()):
    """What a sync would do, read-only. remote_rows: read_remote()'s rows.
    removed_at: WeTrakr's last_tracking_removed_at for shows (when a show
    left hold/dropped there; it has no tracked_at of its own then).
    sent_titles: shows whose episodes were sent to WeTrakr in this run (that
    puts them in watching there): Spool's On hold/Dropped is sent again.
    Returns {"to_spool": [...], "to_wetrakr": [...], "agree": [...],
    "unknown": [labels]}; each item {"title", "row", "from", "to"}."""
    remote, unknown = _match_remote(remote_rows)
    ledger = _ledger(profile)
    removed_at = _parse(removed_at)
    candidates = set(remote)
    candidates |= set(
        WatchProgress.objects.filter(profile=profile, status__in=list(_SPOOL_STATE))
        .exclude(title__media_type=MediaType.MOVIE).values_list("title_id", flat=True)
    )
    candidates |= {tid for tid, item in ledger.items() if item.value not in (NEITHER, GONE)}
    rows = {
        row.title_id: row
        for row in WatchProgress.objects.filter(profile=profile, title_id__in=candidates).select_related("title")
    }
    titles = {t.id: t for t in Title.objects.filter(id__in=candidates)}
    out = {"to_spool": [], "to_wetrakr": [], "agree": [], "unknown": unknown}
    for title_id in sorted(candidates):
        title = titles.get(title_id)
        if title is None or title.media_type == MediaType.MOVIE:
            continue
        row, item = rows.get(title_id), ledger.get(title_id)
        if row is not None and row.status == WatchProgress.Status.COMPLETED:
            continue  # finished in Spool: never changed by a status
        agreed = item.value if item is not None else None
        if row is None and agreed is not None:
            # Its progress was removed in Spool after it was synced: left alone.
            if agreed != GONE:
                out["agree"].append({"title": title, "row": None, "from": agreed, "to": GONE})
            continue
        if agreed == GONE:
            agreed = None  # back in Spool: as if new
        spool = _SPOOL_STATE.get(row.status, NEITHER) if row is not None else NEITHER
        theirs = remote.get(title_id)
        remote_state = theirs["state"] if theirs else NEITHER
        remote_at = theirs["at"] if theirs else removed_at
        if item is not None and item.status != PushRecord.Status.SENT and spool == agreed:
            continue  # WeTrakr couldn't find it: tried again when Spool's status changes
        if title_id in sent_titles and spool in (HOLD, DROPPED) and remote_state != spool:
            out["to_wetrakr"].append({"title": title, "row": row, "from": remote_state, "to": spool})
            continue
        action, state = _decide(spool, remote_state, agreed, row.status_changed_at if row else None, remote_at)
        if action == "agree":
            if agreed != state:
                out["agree"].append({"title": title, "row": row, "from": state, "to": state})
            continue
        if action == "to_spool" and row is None and state == NEITHER:
            continue  # nothing to pick up again in Spool
        if action == "to_wetrakr" and state == NEITHER and (row is None or remote_state == NEITHER):
            continue
        before = spool if action == "to_spool" else remote_state
        out[action].append({"title": title, "row": row, "from": before, "to": state})
    return out


def label(item):
    return f"{item['title'].name}: {_LABELS.get(item['from'], item['from'])} \u2192 {_LABELS.get(item['to'], item['to'])}"


def apply_to_spool(profile, items):
    """Sets each status in Spool. Never creates or removes a watch."""
    done = []
    now = timezone.now()
    for item in items:
        title, state = item["title"], item["to"]
        row = WatchProgress.objects.filter(profile=profile, title=title).first()
        if row is not None and row.status == WatchProgress.Status.COMPLETED:
            continue
        if state in _SPOOL_STATUS:
            if row is None:
                WatchProgress.objects.create(profile=profile, title=title, status=_SPOOL_STATUS[state])
            elif row.status != _SPOOL_STATUS[state]:
                row.status = _SPOOL_STATUS[state]
                row.save(update_fields=["status", "updated_at"])
        elif row is not None and row.status in (WatchProgress.Status.ON_HOLD, WatchProgress.Status.DROPPED):
            row.status = WatchProgress.Status.WATCHING
            row.last_activity_at = now
            row.save(update_fields=["status", "last_activity_at", "updated_at"])
        else:
            continue
        _save(profile, title.id, state)
        done.append(label(item))
    return done


def record_agreed(profile, items):
    for item in items:
        _save(profile, item["title"].id, item["to"])


def _remote_status(state):
    return {HOLD: "hold", DROPPED: "dropped", NEITHER: "watching"}[state]


def send(profile, items, post, spend):
    """Sends each status in requests of WRITE_BATCH shows. post(body) -> the
    Tracking Update answer; spend() -> False when no request may go out.
    Returns the labels sent."""
    sendable = []
    for item in items:
        ref = wetrakr_push.title_ref(item["title"])
        if ref is None:
            _save(profile, item["title"].id, item["to"], PushRecord.Status.NO_IDS, wetrakr_push.NO_IDS_DETAIL)
        else:
            sendable.append({**item, "ref": ref})
    sent = []
    for start in range(0, len(sendable), WRITE_BATCH):
        batch = sendable[start:start + WRITE_BATCH]
        if not spend():
            break
        response = post({"shows": [{**i["ref"], "status": _remote_status(i["to"])} for i in batch]})
        failed = {}
        for entry, status, detail in wetrakr_push._failures(response if isinstance(response, dict) else {}):
            for key in wetrakr_push._entry_keys(entry):
                failed[key] = (status, detail)
        for item in batch:
            problem = next((failed[k] for k in wetrakr_push._ref_keys(item["ref"]) if k in failed), None)
            if problem is None:
                _save(profile, item["title"].id, item["to"])
                sent.append(label(item))
            elif problem[0] == PushRecord.Status.NOT_FOUND:
                _save(profile, item["title"].id, item["to"], PushRecord.Status.NOT_FOUND, problem[1])
            # anything else: left as it was, tried again next time
    return sent


def pending_sends(profile):
    """Spool-side changes not sent yet, without reading WeTrakr (the send
    preview's count). The sync itself compares with WeTrakr first."""
    ledger = _ledger(profile)
    count = 0
    rows = WatchProgress.objects.filter(profile=profile).exclude(title__media_type=MediaType.MOVIE)
    for row in rows.filter(status__in=list(_SPOOL_STATE)):
        item = ledger.get(row.title_id)
        if item is None or item.value != _SPOOL_STATE[row.status]:
            count += 1
    for title_id, item in ledger.items():
        if item.value in (HOLD, DROPPED):
            row = rows.filter(title_id=title_id).first()
            if row is not None and row.status in (WatchProgress.Status.WATCHING, WatchProgress.Status.PLANNED):
                count += 1
    return count


def needs_read(profile, stored_stamps, current_stamps, can_send, sent_titles=frozenset()):
    """Whether WeTrakr's lists must be read this run: they moved there, or
    Spool has something to send (a change of its own, or plays just sent for
    a show On hold or Dropped)."""
    if not stored_stamps or stored_stamps != current_stamps:
        return True
    if not can_send:
        return False
    if pending_sends(profile):
        return True
    return WatchProgress.objects.filter(
        profile=profile, title_id__in=list(sent_titles), status__in=list(_SPOOL_STATE)
    ).exists()
