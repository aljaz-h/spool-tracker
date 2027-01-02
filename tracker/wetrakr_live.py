"""SPL-67 step 2: Playing now - play, pause and stop passed on to WeTrakr as
they happen, so WeTrakr shows what you are watching. Per person and off by
default ("Show what I'm playing on WeTrakr" on the WeTrakr card), since other
people may see it there, and only while the card sends to WeTrakr.

Where the events come from: Spool only knows them when a player tells it -
the Nuvio add-on (nuvio_addon.handle_player) and the scrobble link
(integrations/scrobble.record_scrobble). An event those ignore sends nothing.
Each is passed on after Spool has recorded it, by a background task, so
WeTrakr can never slow down or break the player's own request.

WeTrakr asks for events, not heartbeats, and a free account has 1000
requests a day. So:

- A start for what WeTrakr was already told is playing (a seek, a repeated
  start) sends nothing: the next pause or stop carries the position.
- A pause is passed on only once it has lasted PAUSE_GAP: a short pause
  followed by play again sends nothing at all.
- A stop is always passed on, in order (autoplay: stop A, then start B).
- Start and pause stop LIVE_RESERVE requests before the daily limit that
  Spool keeps for itself, so the stops (and the sync) still go out.
- A start that waited longer than STALE_START (a stuck worker) is dropped:
  it could open a session that WeTrakr later closes as watched by its clock.

One watch, not two: Spool counts a watch at 90% (MIN_PROGRESS) and so is
WeTrakr told to (min_progress on start and stop; its own default is 80). A
finished stop that WeTrakr logged (201) marks Spool's watch as sent, so the
history send skips it, and the play WeTrakr logged at its own clock is taken
for that watch when it comes back (integrations/wetrakr.SAME_SCROBBLE).

What Spool can't prevent: if a player dies after a start and never stops,
WeTrakr closes that session by its own clock and may count it as watched
(its docs). That play then comes into Spool once, like any other."""

import logging
import threading

from django.db import transaction
from django.utils import timezone

from . import sync_direction, wetrakr_push
from .integrations.wetrakr import SCROBBLED_DETAIL
from .models import ExternalAccount, PushRecord, WatchEvent

logger = logging.getLogger(__name__)

PAUSE_GAP = 120  # seconds
STALE_START = 600  # seconds
LEASE = 120  # seconds one flush may hold the queue
MIN_PROGRESS = 90
LIVE_RESERVE = 100
QUEUE_MAX = 50

PLAYING, PAUSED, STOPPED = "playing", "paused", "stopped"
_AFTER = {"start": PLAYING, "pause": PAUSED, "stop": STOPPED}


def account_for(profile):
    """The WeTrakr connection that passes events on, or None."""
    from . import instance_config

    account = ExternalAccount.objects.filter(
        profile=profile, provider=ExternalAccount.Provider.WETRAKR, wetrakr_live=True,
    ).first()
    if account is None or not sync_direction.allows_push(account) or not instance_config.key_is_set("wetrakr"):
        return None
    return account


def note(profile, action, title, episode, progress, watch_event=None):
    """One player event Spool has just recorded. Queues it for WeTrakr and
    starts the background send. Returns whether it was queued."""
    if action not in _AFTER or progress is None:
        return False
    account = account_for(profile)
    if account is None or wetrakr_push.title_ref(title) is None:
        return False
    event = {
        "action": action, "title_id": title.id,
        "season": episode.season if episode else None, "number": episode.episode if episode else None,
        "progress": round(max(0.0, min(100.0, float(progress))), 1),
        "at": timezone.now().timestamp(), "event_id": watch_event.id if watch_event else None,
    }
    with transaction.atomic():
        locked = ExternalAccount.objects.select_for_update().get(pk=account.pk)
        state = dict(locked.wetrakr_live_state or {})
        state["queue"] = [*list(state.get("queue") or [])[-(QUEUE_MAX - 1):], event]
        ExternalAccount.objects.filter(pk=account.pk).update(wetrakr_live_state=state)
    countdown = PAUSE_GAP + 1 if action == "pause" else 0
    transaction.on_commit(lambda: dispatch(profile.id, countdown))
    return True


def dispatch(profile_id, countdown=0):
    """Starts tasks.wetrakr_live_flush in the background; never raises and
    never holds the player's request for long (a broker that is down)."""
    from .tasks import wetrakr_live_flush

    def run():
        try:
            wetrakr_live_flush.apply_async(args=[profile_id], countdown=countdown, retry=False)
        except Exception:
            logger.exception("wetrakr live: dispatch failed")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=2.0)


def item_of(event):
    return f"{event['title_id']}:{event.get('season')}:{event.get('number')}"


def next_step(queue, sent, now):
    """What to do with the queue's first event: ("send"|"skip", event),
    ("wait", None) for a pause too young to pass on yet, or ("done", None)."""
    if not queue:
        return "done", None
    event, later = queue[0], queue[1:]
    item = item_of(event)
    playing_here = (sent or {}).get("item") == item and (sent or {}).get("state") == PLAYING
    if event["action"] == "pause":
        if any(item_of(e) == item for e in later):
            return "skip", event  # played again (or stopped) since: nothing to pass on
        if not later and now - event["at"] < PAUSE_GAP:
            return "wait", None
        return ("send", event) if playing_here else ("skip", event)
    if event["action"] == "start" and (playing_here or now - event["at"] > STALE_START):
        return "skip", event
    return "send", event


def body_for(event, title):
    ref = wetrakr_push.title_ref(title)
    if ref is None:
        return None
    if event.get("season") is None:
        return {"movie": ref, "progress": event["progress"]}
    return {"show": ref, "episode": {"season": event["season"], "number": event["number"]},
            "progress": event["progress"]}


def mark_scrobbled(profile, event_id):
    """A finished stop WeTrakr logged: Spool's watch counts as sent."""
    watch = WatchEvent.objects.filter(pk=event_id, profile=profile).first()
    if watch is None:
        return
    PushRecord.objects.update_or_create(
        provider="wetrakr", watch_event=watch,
        defaults={"profile": profile, "status": PushRecord.Status.SENT, "detail": SCROBBLED_DETAIL, "attempts": 0},
    )


def remember_position(profile, event):
    """A pause (or a stop short of the end) WeTrakr took: Continue watching
    already agrees on it, so step 1 doesn't send it again."""
    from . import wetrakr_progress

    where = None if event.get("season") is None else (event["season"], event["number"])
    wetrakr_progress._save(profile, event["title_id"], wetrakr_progress.Position(where, event["progress"], None))


def after_send(state, event):
    return {**state, "sent": {"item": item_of(event), "state": _AFTER[event["action"]]}}
