"""SPL-67 step 1: Continue watching - where a movie or an episode was left
halfway - kept the same in Spool and WeTrakr. Per person and off by default:
"Get Continue watching" (Get from WeTrakr) and "Send Continue watching" (the
send options) each switch on one direction.

Spool keeps one position per title (WatchProgress: the movie, or the episode
of a show it is in, and the seconds into it). WeTrakr keeps a percent per
movie or episode in its playing list (whole percents, paused or playing).

How it decides, per title (a three-way compare, so nothing goes back and
forth):

- The send ledger (PushedItem, kind PROGRESS) holds the position both sides
  last agreed on: the episode (or "-" for a movie) and the percent.
- Two positions are the same when they are on the same episode and no more
  than SAME_PERCENT apart: WeTrakr answers whole percents, so a position
  sent from Spool comes back rounded and must not count as a new one.
- Only one side moved away from the agreed position -> that side's goes to
  the other. Both moved -> the newest wins (WeTrakr's tracked_at against
  WatchProgress.last_activity_at).

What it never does: add or remove a watch, change a title's status (a title
Spool has as Dropped, On hold or Completed is left out), bring back a
position that was cleared on one side and not moved on the other, create a
title Spool doesn't have, or take a position from before a watch Spool
already has of that movie or episode. A title WeTrakr is playing right now
is left until it is paused there (its percent is only the clock's guess).

WeTrakr's rules (its docs): a paused write takes progress greater than 0 and
lower than 100 and a paused_at; one the same as or older than WeTrakr's
comes back under existing, a title already watched in errored - both are
taken as handled, so they aren't sent again on every sync. On a show,
"paused" means On hold: an episode's position goes on the episode, nested
in its show."""

from datetime import UTC, datetime

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import wetrakr_pull, wetrakr_push
from .models import (
    Episode,
    MediaType,
    PushedItem,
    PushRecord,
    Title,
    WatchEvent,
    WatchProgress,
)

PROVIDER = "wetrakr"
SAME_PERCENT = 1.0
WRITE_BATCH = 100
SAMPLE = 8
TARGETS = ("movies", "episodes")
_LEFT_OUT = (WatchProgress.Status.DROPPED, WatchProgress.Status.ON_HOLD, WatchProgress.Status.COMPLETED)


def stamps(activities):
    """last_playback_at of movies and episodes: moves when something enters,
    leaves or moves in the playing list (not on plain progress ticks)."""
    return {t: ((activities or {}).get(t) or {}).get("last_playback_at") or "" for t in TARGETS}


def _parse(value):
    if isinstance(value, datetime):
        return value
    parsed = parse_datetime(value) if isinstance(value, str) and value else None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def read_remote(get):
    """[{"entry", "season", "number", "percent", "runtime", "at"}] for what is
    left halfway (paused) in WeTrakr's playing list. get(path, params) ->
    (data, page_count)."""
    rows = []
    for target in TARGETS:
        for obj in wetrakr_pull._pages(get, f"/sync/tracking/playing/{target}"):
            if not isinstance(obj, dict):
                continue
            playback = obj.get("playback") or {}
            percent = _number(playback.get("progress_percent"))
            if playback.get("status") != "paused" or percent is None or not 0 < percent < 100:
                continue
            if target == "movies":
                entry, season, number = wetrakr_pull._title_entry(obj, "movie"), None, None
            else:
                entry = wetrakr_pull._title_entry(obj.get("show") or {}, "show")
                season = _int(obj.get("season_number", obj.get("season")))
                number = _int(obj.get("number"))
                if season is None or number is None:
                    continue
            rows.append({"entry": entry, "season": season, "number": number, "percent": percent,
                         "runtime": _int(playback.get("runtime_seconds")), "at": playback.get("tracked_at") or ""})
    return rows


class Position:
    """Where a title was left: on which episode ((season, number), or None
    for a movie), how far (percent) and when."""

    def __init__(self, where, percent, at):
        self.where, self.percent, self.at = where, percent, at

    def same(self, other):
        return other is not None and self.where == other.where and abs(self.percent - other.percent) <= SAME_PERCENT

    def value(self):
        where = f"{self.where[0]}x{self.where[1]}" if self.where else "-"
        return f"{where}:{self.percent:.1f}"

    @classmethod
    def from_value(cls, value):
        where, _sep, percent = (value or "").partition(":")
        percent = _number(percent)
        if percent is None:
            return None
        if where == "-":
            return cls(None, percent, None)
        season, _x, number = where.partition("x")
        if _int(season) is None or _int(number) is None:
            return None
        return cls((int(season), int(number)), percent, None)


def _length(row):
    """How long what the row is in lasts, in seconds (the player's own
    figure first), or None."""
    if row.duration_seconds:
        return row.duration_seconds
    episode = row.current_episode
    minutes = (episode.runtime_minutes if episode else None) or row.title.runtime_minutes
    return minutes * 60 if minutes else None


def spool_position(row):
    """Spool's position of a WatchProgress row, or None when there is none to
    keep the same (no seconds, no length, or a show with no episode)."""
    if row.status != WatchProgress.Status.WATCHING or not row.position_seconds:
        return None
    is_movie = row.title.media_type == MediaType.MOVIE
    if not is_movie and row.current_episode is None:
        return None
    length = _length(row)
    if not length:
        return None
    percent = row.position_seconds * 100 / length
    if not 0 < percent < 100:
        return None
    where = None if is_movie else (row.current_episode.season, row.current_episode.episode)
    return Position(where, round(percent, 1), row.last_activity_at)


def _match_remote(rows):
    """{title_id: (Position, row, Title)} for the rows Spool knows (the newest
    episode per show: Spool keeps one position per title), and the labels of
    those it doesn't (a position alone never creates a title)."""
    matcher = wetrakr_pull._Matcher()
    matched, unknown = {}, []
    for row in rows:
        title = matcher.find(row["entry"]).existing_title
        is_movie = row["season"] is None
        if title is None or (title.media_type == MediaType.MOVIE) != is_movie:
            unknown.append(wetrakr_pull._label(row["entry"]))
            continue
        where = None if is_movie else (row["season"], row["number"])
        position = Position(where, row["percent"], _parse(row["at"]))
        current = matched.get(title.id)
        if current is None or (position.at and (current[0].at is None or position.at > current[0].at)):
            matched[title.id] = (position, row, title)
    return matched, unknown


def _key(title_id):
    return f"title:{title_id}"


def _ledger(profile):
    out = {}
    for item in PushedItem.objects.filter(profile=profile, provider=PROVIDER, kind=PushedItem.Kind.PROGRESS):
        title_id = item.key.partition(":")[2]
        if title_id.isdigit():
            out[int(title_id)] = item
    return out


def _save(profile, title_id, position, status=PushRecord.Status.SENT, detail=""):
    PushedItem.objects.update_or_create(
        profile=profile, provider=PROVIDER, kind=PushedItem.Kind.PROGRESS, key=_key(title_id),
        defaults={"value": position.value(), "status": status, "detail": detail[:255], "attempts": 0},
    )


def _watched_since(profile, title, where, moment):
    """Whether Spool has a watch of that movie or episode at or after moment."""
    if moment is None:
        return False
    watches = WatchEvent.objects.filter(profile=profile, title=title, watched_at__gte=moment)
    if where is None:
        return watches.filter(episode__isnull=True).exists()
    return watches.filter(episode__season=where[0], episode__episode=where[1]).exists()


def plan(profile, remote_rows=None):
    """What a sync would do, read-only. remote_rows: read_remote()'s rows, or
    None when WeTrakr's playing list hasn't moved since it was last read
    (then only Spool's own changes count).
    Returns {"to_spool": [...], "to_wetrakr": [...], "agree": [...],
    "spool_newer": n, "left_out": n, "unknown": [labels]}; each item
    {"title", "row", "position", "runtime"}."""
    remote, unknown = _match_remote(remote_rows or [])
    ledger = _ledger(profile)
    rows = {
        row.title_id: row
        for row in WatchProgress.objects.filter(profile=profile)
        .filter(title_id__in=set(remote) | set(
            WatchProgress.objects.filter(profile=profile, status=WatchProgress.Status.WATCHING, position_seconds__gt=0)
            .values_list("title_id", flat=True)
        )).select_related("title", "current_episode")
    }
    titles = {t.id: t for t in Title.objects.filter(id__in=set(remote) | set(rows))}
    out = {"to_spool": [], "to_wetrakr": [], "agree": [], "spool_newer": 0, "left_out": 0, "unknown": unknown}
    for title_id in sorted(set(remote) | set(rows)):
        title, row = titles.get(title_id), rows.get(title_id)
        if title is None:
            continue
        item = ledger.get(title_id)
        agreed = Position.from_value(item.value) if item is not None else None
        mine = spool_position(row) if row is not None else None
        theirs, remote_row = (remote[title_id][0], remote[title_id][1]) if title_id in remote else (None, None)
        if mine is not None and theirs is not None and mine.same(theirs):
            if not theirs.same(agreed):
                out["agree"].append({"title": title, "row": row, "position": theirs, "runtime": None})
            continue
        spool_moved = mine is not None and not mine.same(agreed)
        remote_moved = theirs is not None and not theirs.same(agreed)
        if remote_moved and (not spool_moved or (theirs.at and mine.at and theirs.at > mine.at)):
            if row is not None and row.status in _LEFT_OUT:
                out["left_out"] += 1
                continue
            if _watched_since(profile, title, theirs.where, theirs.at):
                # Finished in Spool after it was left there: remembered, so it
                # isn't looked at again until it moves on WeTrakr.
                out["agree"].append({"title": title, "row": row, "position": theirs, "runtime": None})
                continue
            out["to_spool"].append({"title": title, "row": row, "position": theirs,
                                    "runtime": remote_row.get("runtime") if remote_row else None})
            continue
        if spool_moved:
            # (One WeTrakr couldn't take is stored as agreed with its answer,
            # so it is sent again only once it moves in Spool.)
            if remote_moved:
                out["spool_newer"] += 1
            out["to_wetrakr"].append({"title": title, "row": row, "position": mine, "runtime": None})
    return out


def _percent_text(percent):
    return f"{percent:.0f}%"


def label(item):
    position = item["position"]
    where = f" S{position.where[0]}E{position.where[1]}" if position.where else ""
    return f"{item['title'].name}{where}: {_percent_text(position.percent)}"


def apply_to_spool(profile, items):
    """Puts each position on Continue watching. Never adds or removes a watch
    and never changes a status (a title that isn't Watching is left out)."""
    done = []
    for item in items:
        title, position = item["title"], item["position"]
        row = WatchProgress.objects.filter(profile=profile, title=title).first()
        if row is not None and row.status != WatchProgress.Status.WATCHING:
            continue
        episode = None
        if position.where is not None:
            episode, _ = Episode.objects.get_or_create(title=title, season=position.where[0],
                                                       episode=position.where[1])
        length = item.get("runtime") or None
        if not length:
            minutes = (episode.runtime_minutes if episode else None) or title.runtime_minutes
            length = minutes * 60 if minutes else None
        if not length:
            continue  # nothing to turn a percent into seconds with
        seconds = max(1, round(length * position.percent / 100))
        at = position.at or timezone.now()
        if row is None:
            WatchProgress.objects.create(
                profile=profile, title=title, current_episode=episode, position_seconds=seconds,
                duration_seconds=length, status=WatchProgress.Status.WATCHING, last_activity_at=at,
            )
        else:
            row.current_episode = episode if episode is not None else row.current_episode
            row.position_seconds = seconds
            row.duration_seconds = length
            row.last_activity_at = at
            row.save(update_fields=["current_episode", "position_seconds", "duration_seconds", "last_activity_at",
                                    "updated_at"])
        _save(profile, title.id, position)
        done.append(label(item))
    return done


def record_agreed(profile, items):
    for item in items:
        _save(profile, item["title"].id, item["position"])


def _send_percent(percent):
    return max(0.1, min(99.9, round(percent, 1)))


def _body(item):
    position = item["position"]
    when = wetrakr_push._iso(position.at or timezone.now())
    if position.where is None:
        return "movies", {**item["ref"], "status": "paused", "progress": _send_percent(position.percent),
                          "paused_at": when}
    season, number = position.where
    return "shows", {**item["ref"], "seasons": [{"number": season, "episodes": [
        {"number": number, "status": "paused", "progress": _send_percent(position.percent), "paused_at": when},
    ]}]}


def send(profile, items, post, spend):
    """Sends each position in requests of WRITE_BATCH titles. post(body) ->
    the Tracking Update answer; spend() -> False when no request may go out.
    Returns the labels sent."""
    sendable = []
    for item in items:
        ref = wetrakr_push.title_ref(item["title"])
        if ref is None:
            _save(profile, item["title"].id, item["position"], PushRecord.Status.NO_IDS, wetrakr_push.NO_IDS_DETAIL)
        else:
            sendable.append({**item, "ref": ref})
    sent = []
    for start in range(0, len(sendable), WRITE_BATCH):
        batch = sendable[start:start + WRITE_BATCH]
        if not spend():
            break
        body = {}
        for item in batch:
            section, entry = _body(item)
            body.setdefault(section, []).append(entry)
        response = post(body)
        failed = {}
        for entry, status, detail in wetrakr_push._failures(response if isinstance(response, dict) else {}):
            for key in wetrakr_push._entry_keys(entry):
                # An episode comes back as {"show": ..., "season", "number"}
                # under notFound.episodes (WeTrakr's docs), or echoed with seasons.
                failed[(isinstance(entry, dict) and ("seasons" in entry or "show" in entry), key)] = (status, detail)
        for item in batch:
            is_show = item["position"].where is not None
            problem = next((failed[(is_show, k)] for k in wetrakr_push._ref_keys(item["ref"]) if (is_show, k) in failed),
                           None)
            if problem is None:
                _save(profile, item["title"].id, item["position"])
                sent.append(label(item))
            elif problem[0] == PushRecord.Status.NOT_FOUND:
                _save(profile, item["title"].id, item["position"], PushRecord.Status.NOT_FOUND, problem[1])
            else:
                # Already watched there, or playing there right now: handled,
                # sent again only when the position moves in Spool.
                _save(profile, item["title"].id, item["position"], problem[0], problem[1])
    return sent


def pending_sends(profile):
    """Positions moved in Spool and not sent yet, without reading WeTrakr
    (the send preview's count)."""
    ledger = _ledger(profile)
    count = 0
    rows = WatchProgress.objects.filter(
        profile=profile, status=WatchProgress.Status.WATCHING, position_seconds__gt=0,
    ).select_related("title", "current_episode")
    for row in rows:
        mine = spool_position(row)
        if mine is None:
            continue
        item = ledger.get(row.title_id)
        if item is None or not mine.same(Position.from_value(item.value)):
            count += 1
    return count


def needs_read(stored_stamps, current_stamps):
    """Whether WeTrakr's playing list must be read this run (it moved there)."""
    return not stored_stamps or stored_stamps != current_stamps
