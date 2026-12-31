"""SPL-68: watches removed on WeTrakr. Per person and off by default ("Ask
about watches removed on WeTrakr", on the WeTrakr card). Spool never deletes
anything by itself - it may be the backup - so a removal only becomes a
question: "3 watches were removed on WeTrakr", with Remove here too or Keep
in Spool for each.

How a removal is tied to a Spool watch, exactly and never by a guess:
WeTrakr's journal names the play that was removed (play_id), and Spool keeps
that id on the watch (WatchEvent.wetrakr_play_id): from an import, from a
send's answer (added.plays), and, for watches synced before, from a one-time
match when the switch is turned on (map_play_ids: WeTrakr's compact history,
same title or episode at the same second). A watch without an id is never
asked about. Only watches that came from WeTrakr or were sent there carry
one, so nothing else is ever asked about.

Answers live in the send ledger (PushedItem, kind REMOVED, key
"event:<id>"): "ask" until a click, "keep" after Keep in Spool - never asked
again for that watch. A kept watch already counts as sent (its PushRecord),
so the send doesn't put it back on WeTrakr by itself."""

from django.db.models import Q
from django.utils.dateparse import parse_datetime

from .models import PushedItem, PushRecord, WatchEvent

PROVIDER = "wetrakr"
ASK, KEEP = "ask", "keep"
MAP_MAX_PAGES = 40  # 200,000 plays per target


def linked_events(profile):
    """Watches that came from WeTrakr or were sent there."""
    sent = PushRecord.objects.filter(
        provider=PROVIDER, profile=profile, status__in=[PushRecord.Status.SENT, PushRecord.Status.ALREADY],
    ).values("watch_event_id")
    return WatchEvent.objects.filter(profile=profile).filter(Q(source=WatchEvent.Source.WETRAKR) | Q(id__in=sent))


def _second(moment):
    return moment.replace(microsecond=0) if moment else None


def _event_keys(event):
    external = event.title.external_ids or {}
    keys = []
    if event.episode_id is None:
        for name in ("wetrakr", "tmdb"):
            if external.get(name):
                keys.append(("movie", name, str(external[name])))
    else:
        for name in ("wetrakr", "tmdb"):
            if external.get(name):
                keys.append(("episode", name, str(external[name]), event.episode.season, event.episode.episode))
    return keys


def _row_keys(row, target):
    if target == "movies":
        ids = row.get("ids") or {}
        return [("movie", "wetrakr", str(row.get("id"))), ("movie", "tmdb", str(ids.get("tmdb") or ""))]
    show_ids = row.get("show_ids") or {}
    season, number = row.get("season_number"), row.get("number")
    return [("episode", "wetrakr", str(row.get("show_id")), season, number),
            ("episode", "tmdb", str(show_ids.get("tmdb") or ""), season, number)]


def map_play_ids(profile, fetch_rows):
    """Gives each linked Spool watch without a WeTrakr play id the id of the
    play with the same title (or episode) at the same moment, to the second.
    fetch_rows(target, after) -> (rows, next after or None), compact rows.
    Returns how many watches got an id."""
    index = {}
    for event in linked_events(profile).filter(wetrakr_play_id="").select_related("title", "episode"):
        for key in _event_keys(event):
            index.setdefault((*key, _second(event.watched_at)), []).append(event)
    if not index:
        return 0
    taken = set(
        WatchEvent.objects.filter(profile=profile).exclude(wetrakr_play_id="").values_list("wetrakr_play_id", flat=True)
    )
    done, mapped = set(), 0
    for target in ("movies", "episodes"):
        after = None
        for _page in range(MAP_MAX_PAGES):
            rows, after = fetch_rows(target, after)
            for row in rows or []:
                play_id = str(row.get("play_id") or "")[:40]
                when = _second(parse_datetime(str(row.get("watched_at") or "")))
                if not play_id or play_id in taken or when is None:
                    continue
                for key in _row_keys(row, target):
                    match = next((e for e in index.get((*key, when), []) if e.id not in done), None)
                    if match is not None:
                        WatchEvent.objects.filter(pk=match.pk).update(wetrakr_play_id=play_id)
                        done.add(match.id)
                        taken.add(play_id)
                        mapped += 1
                        break
            if not after:
                break
    return mapped


def _key(event_id):
    return f"event:{event_id}"


def label(event):
    when = f"{event.watched_at.day} {event.watched_at:%b %Y}" if not event.time_unknown else ""
    if event.episode_id:
        name = f"{event.title.name} S{event.episode.season}E{event.episode.episode}"
    else:
        name = event.title.name
    return f"{name}, watched {when}" if when else name


def note_removed(profile, entries):
    """entries: WeTrakr journal entries. Each removed play that is on a Spool
    watch becomes a question - unless that watch was already kept. Returns
    how many new questions."""
    play_ids = {
        str(e.get("play_id")) for e in entries
        if e.get("category") == "watched" and e.get("status") == "removed" and e.get("play_id")
    }
    if not play_ids:
        return 0
    answered = set(
        PushedItem.objects.filter(profile=profile, provider=PROVIDER, kind=PushedItem.Kind.REMOVED)
        .values_list("key", flat=True)
    )
    new = 0
    events = WatchEvent.objects.filter(profile=profile, wetrakr_play_id__in=play_ids).select_related("title", "episode")
    for event in events:
        if _key(event.id) in answered:
            continue  # asked already, or kept: never asked again
        PushedItem.objects.create(
            profile=profile, provider=PROVIDER, kind=PushedItem.Kind.REMOVED, key=_key(event.id), value=ASK,
            status=PushRecord.Status.SENT, detail=label(event)[:255],
        )
        new += 1
    return new


def pending(profile):
    """[(question, WatchEvent)] still waiting for a click, newest watch first."""
    rows = {
        int(item.key.partition(":")[2]): item
        for item in PushedItem.objects.filter(profile=profile, provider=PROVIDER, kind=PushedItem.Kind.REMOVED, value=ASK)
        if item.key.partition(":")[2].isdigit()
    }
    events = WatchEvent.objects.filter(profile=profile, id__in=list(rows)).select_related("title", "episode")
    found = {e.id: e for e in events}
    gone = [rows[i].pk for i in rows if i not in found]
    if gone:  # removed in Spool meanwhile: nothing left to ask
        PushedItem.objects.filter(pk__in=gone).delete()
    return sorted(((rows[i], e) for i, e in found.items()), key=lambda pair: pair[1].watched_at, reverse=True)


def pending_count(profile):
    return len(pending(profile))


def keep(profile, event_ids):
    return PushedItem.objects.filter(
        profile=profile, provider=PROVIDER, kind=PushedItem.Kind.REMOVED, value=ASK,
        key__in=[_key(i) for i in event_ids],
    ).update(value=KEEP)


def remove(profile, event_ids):
    """Deletes the watches asked about (and only those), then puts each
    title's rewatch flags and completion right."""
    from . import completion, rewatches

    asked = PushedItem.objects.filter(
        profile=profile, provider=PROVIDER, kind=PushedItem.Kind.REMOVED, value=ASK,
        key__in=[_key(i) for i in event_ids],
    )
    ids = [int(item.key.partition(":")[2]) for item in asked]
    events = list(WatchEvent.objects.filter(profile=profile, id__in=ids).select_related("title", "episode"))
    touched = {(e.title, e.episode) for e in events}
    WatchEvent.objects.filter(pk__in=[e.pk for e in events]).delete()
    asked.delete()
    for title, episode in touched:
        rewatches.recompute_is_rewatch(profile, title, episode)
        if episode is not None:
            completion.sync_show_completion(profile, title)
    return len(events)
