"""Sending Spool's data to WeTrakr (POST /sync/tracking and friends).

What goes out by default: this profile's WatchEvents - movies, and episodes
grouped under their show - except

- events that came FROM WeTrakr (source = wetrakr): they are already there,
  and sending them back would be an echo (this never changes);
- rewatches (is_rewatch) and whole-show events: WeTrakr is asked to log a
  title once. Every first-watch write carries allow_rewatch=false, which is
  WeTrakr's documented mode for re-sending a library: anything the account
  has already watched comes back as "Already watched!" and nothing is written,
  so a full send can never inflate anyone's counters;
- titles Spool has no usable id for (WeTrakr matches on its own id, or on
  tmdb/imdb ids).

Optional extras (OPTIONS, all off until switched on AND reviewed - see
ExternalAccount.push_options / push_options_confirmed):

- rewatches: each one is sent with allow_rewatch=true, in requests of their own
  and after the first watches. Writing a play twice would count it twice, so a
  rewatch is only called sent when WeTrakr's answer names the play it created
  (added.plays); an answer that cannot say - a timeout, a 5xx, a response
  without the play - makes it UNCERTAIN, which is never sent again by
  itself. check_uncertain settles those from WeTrakr's own history instead
  (0.220.1): found there, SENT; not there, pending again (sent next run);
  can't tell, still UNCERTAIN. It runs by itself after a send that left
  any, and by hand with "Check again";
- whole_shows: a "watched the whole show" event is expanded into the show's
  episodes Spool knows (specials excluded), all at the event's time, and sent
  as a first watch;
- find_ids: a title with no usable id is looked up on TMDB (an exact name, year
  and kind match only) and the id kept, before it is given up on;
- ratings, watchlist, lists: sent once each (PushedItem is the ledger; a rating
  again only when it changes). The Watchlist goes out as WeTrakr's "planning"
  list, and only for titles Spool has no watch of (moving a title between
  WeTrakr's tracking lists takes it out of the old one). Lists are created
  private, found by exact name first so a repeat never makes a copy.
Nothing is ever deleted or changed on WeTrakr.

Every event gets a PushRecord saying what happened, and an event with a
terminal record is never sent again - so the daily send carries only what
is new, and an interrupted one (the daily request quota) simply carries on
the next run. A first send needs the person's confirmation after a preview
(ExternalAccount.push_confirmed_at); see tasks.push_wetrakr_history.

Checked against WeTrakr's API reference (a Tracking Update answers with
added/removed/notFound/errored); the parts of a response that name WHICH
item was refused are read defensively - anything that cannot be attributed
is recorded as an error and retried, never assumed sent (a rewatch: never
assumed sent, and not retried either).
"""

import logging
import time
from collections import Counter
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

import requests
from django.db.models import Q

from .integrations import tmdb, wetrakr
from .models import (
    Episode,
    MediaType,
    PushedItem,
    PushRecord,
    SeasonRating,
    Title,
    WatchEvent,
    WatchList,
    WatchListItem,
)

logger = logging.getLogger(__name__)

PROVIDER = "wetrakr"

MOVIE_BATCH = 100
SHOW_BATCH = 20
EPISODES_PER_REQUEST = 400
# Rewatches go in smaller requests: when an answer cannot be read, everything
# in that request becomes Uncertain, so a small request keeps that small.
REWATCH_MOVIE_BATCH = 25
REWATCH_SHOW_BATCH = 10
REWATCH_EPISODES_PER_REQUEST = 100
RATING_BATCH = 100
LIST_ITEM_BATCH = 100
# WeTrakr allows 60 writes a minute and 2 at once per user.
SECONDS_BETWEEN_WRITES = 1.1
MAX_ATTEMPTS = 3
PREVIEW_SAMPLE = 8

# The extra things a person can switch on (key, label, help).
OPTIONS = (
    ("rewatches", "Include rewatches", "Each rewatch adds a play on WeTrakr. Sent after the first watches."),
    ("whole_shows", "Send whole-show watches", "A show marked watched as a whole is sent as all its known episodes."),
    ("find_ids", "Look up missing IDs", "Find a TMDB id for titles WeTrakr cannot identify (exact name and year only)."),
    ("ratings", "Send ratings", "Your ratings of movies, shows and seasons (the same 1 to 10 scale). WeTrakr replaces a rating it already has."),
    ("watchlist", "Send Watchlist", "Unwatched Watchlist titles, as WeTrakr's planning list. A title already on another WeTrakr list moves to planning."),
    ("lists", "Send lists", "Your own lists, as private lists with the same name."),
    ("statuses", "Send show statuses", "On hold and Dropped, and picking a show up again. If it changed on both sides, the newest change wins. Watches are never added or removed by a status."),
    ("progress", "Send Continue watching", "Where you left a movie or episode halfway, so you can pick it up on WeTrakr. If it changed on both sides, the newest wins. No watch is ever added by a position."),
)
OPTION_KEYS = tuple(key for key, _label, _help in OPTIONS)

# Why an event was not sent (PushRecord.detail), where the reason matters.
SKIP_REWATCH = "rewatch"
SKIP_WHOLE_SHOW = "whole show"
SKIP_WHOLE_SHOW_NO_EPISODES = "whole show, no episode list"
NO_IDS_DETAIL = "no id WeTrakr understands"
NO_IDS_LOOKED_UP = "no id WeTrakr understands (looked up, no exact match)"

# Records after which an event is never looked at again. ERROR is not one of
# them: it is retried (until MAX_ATTEMPTS turns it into FAILED). UNCERTAIN is:
# an unconfirmed rewatch is never sent again by itself.
TERMINAL = (
    PushRecord.Status.SENT, PushRecord.Status.ALREADY, PushRecord.Status.NOT_FOUND,
    PushRecord.Status.NO_IDS, PushRecord.Status.SKIPPED, PushRecord.Status.FAILED,
    PushRecord.Status.UNCERTAIN,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)


class PushInterrupted(Exception):
    """A send stopped on something that left rewatches' outcome unknown."""


def active_options(account):
    """The extras a send may use: switched on and reviewed."""
    wanted = set(account.push_options or []) & set(account.push_options_confirmed or [])
    return frozenset(wanted & set(OPTION_KEYS))


def wanted_options(account):
    """The extras switched on, reviewed or not (what a preview shows)."""
    return frozenset(set(account.push_options or []) & set(OPTION_KEYS))


def _iso(moment):
    moment = moment.astimezone(dt_timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _second(moment):
    """Whole seconds since the epoch: WeTrakr matches plays to the second."""
    return int((moment.astimezone(dt_timezone.utc) - _EPOCH).total_seconds() // 1)


def title_ref(title):
    """How to name a title to WeTrakr: its own id when Spool has one (exact),
    else the external ids it accepts; None when there is nothing to go on."""
    external = title.external_ids or {}
    wetrakr_id = str(external.get("wetrakr") or "")
    if wetrakr_id.isdigit():
        return {"id": int(wetrakr_id)}
    ids = {}
    tmdb_id = str(external.get("tmdb") or "")
    if tmdb_id.isdigit():
        ids["tmdb"] = int(tmdb_id)
    imdb = str(external.get("imdb") or "")
    if imdb.startswith("tt"):
        ids["imdb"] = imdb
    return {"ids": ids} if ids else None


def _ref_keys(ref):
    if "id" in ref:
        return {("id", str(ref["id"]))}
    return {(key, str(value)) for key, value in ref["ids"].items()}


def _entry_keys(entry):
    """The keys an item in a response's notFound/errored lists answers to -
    WeTrakr echoes the item as it was sent."""
    keys = set()
    if not isinstance(entry, dict):
        return keys
    if entry.get("id") is not None:
        keys.add(("id", str(entry["id"])))
    for key, value in (entry.get("ids") or {}).items():
        keys.add((key, str(value)))
    nested = entry.get("show")
    if isinstance(nested, dict):
        keys |= _entry_keys(nested)
    return keys


def _title_is_movie(title):
    external = title.external_ids or {}
    return title.media_type == MediaType.MOVIE or external.get("tmdb_kind") == "movie"


def _is_movie(event):
    if event.episode_id is not None:
        return False
    return _title_is_movie(event.title)


def label(event):
    if event.episode_id:
        return f"{event.title.name} S{event.episode.season}E{event.episode.episode}"
    return event.title.name


def pending_events(profile, options=frozenset()):
    """Events still to be looked at: not from WeTrakr, and without a terminal
    record. A record that only says "not sent, because that option was off" is
    not final once the option is on: rewatches, whole shows and titles with no
    id come up again."""
    done = PushRecord.objects.filter(provider=PROVIDER, status__in=TERMINAL)
    reopened = Q()
    if "rewatches" in options:
        reopened |= Q(status=PushRecord.Status.SKIPPED, detail=SKIP_REWATCH)
    if "whole_shows" in options:
        reopened |= Q(status=PushRecord.Status.SKIPPED, detail=SKIP_WHOLE_SHOW)
        reopened |= Q(
            status=PushRecord.Status.SKIPPED, detail=SKIP_REWATCH, watch_event__episode__isnull=True
        )
    if "find_ids" in options:
        reopened |= Q(status=PushRecord.Status.NO_IDS, detail=NO_IDS_DETAIL)
    if reopened:
        done = done.exclude(reopened)
    return (
        WatchEvent.objects.filter(profile=profile)
        .exclude(source=WatchEvent.Source.WETRAKR)
        .exclude(id__in=done.values("watch_event_id"))
        .select_related("title", "episode")
        .order_by("watched_at", "id")
    )


def _new_group(target, event, ref):
    return target.setdefault(event.title_id, {"ref": ref, "title": event.title, "events": [], "entries": []})


class Plan:
    """What the pending events turn into: movies to send, episodes grouped
    by show, the same for rewatches (a separate request, allow_rewatch=true),
    the events that wait for an id lookup, and the ones that will not be sent
    (with why)."""

    def __init__(self):
        self.movies = []  # [(event, ref)]
        self.shows = {}  # show title id -> {"ref", "title", "events": [event], "entries": [(event, episode)]}
        self.rewatch_movies = []
        self.rewatch_shows = {}
        self.unresolved = []  # events whose title has no id yet (find_ids)
        self.skipped = []  # [(event, status, detail)]
        self.whole_show_events = 0

    @property
    def episode_count(self):
        return sum(len(group["entries"]) for group in self.shows.values())

    @property
    def rewatch_count(self):
        return len(self.rewatch_movies) + sum(len(g["entries"]) for g in self.rewatch_shows.values())

    def counts(self):
        by_status = {}
        for _event, status, _detail in self.skipped:
            by_status[status] = by_status.get(status, 0) + 1
        lookup_titles = {e.title_id for e in self.unresolved}
        return {
            "movies": len(self.movies),
            "episodes": self.episode_count,
            "shows": len(self.shows),
            "rewatches": sum(1 for _e, _s, d in self.skipped if d == SKIP_REWATCH),
            "rewatches_to_send": self.rewatch_count,
            "whole_shows": self.whole_show_events,
            "lookups": len(lookup_titles),
            "no_ids": by_status.get(PushRecord.Status.NO_IDS, 0),
            "other_skipped": sum(1 for _e, s, d in self.skipped if s == PushRecord.Status.SKIPPED and d != SKIP_REWATCH),
        }


def build_plan(profile, options=frozenset(), lookups=True, no_match=frozenset(), deferred=frozenset()):
    """Sorts the pending events into what is sent and what is not.
    lookups=False: stop expecting an id lookup - a title in `no_match` is
    given up on (NO_IDS, looked up); one in `deferred` is left pending."""
    options = frozenset(options or ())
    plan = Plan()
    for event in pending_events(profile, options):
        whole_show = event.episode_id is None and not _is_movie(event)
        if whole_show:
            if "whole_shows" not in options:
                # Not expanded, so never sent as a rewatch either.
                detail = SKIP_REWATCH if event.is_rewatch and "rewatches" not in options else SKIP_WHOLE_SHOW
                plan.skipped.append((event, PushRecord.Status.SKIPPED, detail))
                continue
            rewatch = False  # a whole-show watch always counts as a first watch
        elif event.is_rewatch:
            if "rewatches" not in options:
                plan.skipped.append((event, PushRecord.Status.SKIPPED, SKIP_REWATCH))
                continue
            rewatch = True
        else:
            rewatch = False

        ref = title_ref(event.title)
        if ref is None:
            if event.title_id in deferred:
                continue  # the lookup could not run: try again next time
            if "find_ids" in options and lookups:
                plan.unresolved.append(event)
            elif event.title_id in no_match:
                plan.skipped.append((event, PushRecord.Status.NO_IDS, NO_IDS_LOOKED_UP))
            else:
                plan.skipped.append((event, PushRecord.Status.NO_IDS, NO_IDS_DETAIL))
            continue

        if whole_show:
            episodes = list(Episode.objects.filter(title=event.title, season__gt=0).order_by("season", "episode"))
            if not episodes:
                plan.skipped.append((event, PushRecord.Status.SKIPPED, SKIP_WHOLE_SHOW_NO_EPISODES))
                continue
            group = _new_group(plan.shows, event, ref)
            group["events"].append(event)
            group["entries"] += [(event, episode) for episode in episodes]
            plan.whole_show_events += 1
        elif event.episode_id is None:
            (plan.rewatch_movies if rewatch else plan.movies).append((event, ref))
        else:
            group = _new_group(plan.rewatch_shows if rewatch else plan.shows, event, ref)
            group["events"].append(event)
            group["entries"].append((event, event.episode))
    return plan


def preview(profile, options=frozenset()):
    """What a send would do, from the database alone: counts and a few
    examples, plus what has already gone."""
    options = frozenset(options or ())
    plan = build_plan(profile, options)
    records = PushRecord.objects.filter(profile=profile, provider=PROVIDER)
    counts = plan.counts()
    extras = {"ratings": 0, "watchlist": 0, "lists": 0, "list_items": 0, "statuses": 0, "progress": 0}
    if "statuses" in options:
        from . import wetrakr_statuses

        extras["statuses"] = wetrakr_statuses.pending_sends(profile)
    if "progress" in options:
        from . import wetrakr_progress

        extras["progress"] = wetrakr_progress.pending_sends(profile)
    if "ratings" in options:
        extras["ratings"] = len(_pending_ratings(profile))
    if "watchlist" in options:
        extras["watchlist"] = len(_pending_watchlist(profile))
    if "lists" in options:
        pending_lists = _pending_lists(profile)
        extras["lists"] = len(pending_lists)
        extras["list_items"] = sum(len(items) for _list, items in pending_lists)
    to_send = (
        len(plan.movies) + plan.episode_count + plan.rewatch_count
        + extras["ratings"] + extras["watchlist"] + extras["list_items"] + extras["statuses"] + extras["progress"]
    )
    return {
        **counts,
        **extras,
        "to_send": to_send,
        "samples": [label(e) for e, _r in plan.movies[:PREVIEW_SAMPLE]]
        + [label(g["events"][0]) for g in list(plan.shows.values())[:PREVIEW_SAMPLE]],
        "sent_before": records.filter(status__in=(PushRecord.Status.SENT, PushRecord.Status.ALREADY)).count(),
        "failed": records.filter(status=PushRecord.Status.FAILED).count(),
        "uncertain": records.filter(status=PushRecord.Status.UNCERTAIN).count(),
        "options": sorted(options),
    }


def status(profile):
    """What the card shows beyond the totals: rewatches nobody could confirm,
    and the titles WeTrakr cannot identify (so they can be fixed by hand)."""
    records = PushRecord.objects.filter(profile=profile, provider=PROVIDER)
    no_ids = (
        records.filter(status=PushRecord.Status.NO_IDS)
        .values_list("watch_event__title_id", "watch_event__title__name")
        .distinct()
        .order_by("watch_event__title__name")
    )
    titles = [(pk, name) for pk, name in no_ids[:200]]
    uncertain = records.filter(status=PushRecord.Status.UNCERTAIN)
    missing = uncertain.filter(detail=MISSING_DETAIL).count()
    return {"uncertain": uncertain.count(), "missing": missing, "unclear": uncertain.count() - missing,
            "no_id_titles": titles}


# --- settling unconfirmed rewatches from WeTrakr's history (0.220.1) --------

# Bounds the history read: 200 compact pages are a million plays.
CHECK_MAX_PAGES = 200
# A record written more recently than this is never called missing: a play
# just written may not show in the history yet (the automatic check runs
# tasks.REWATCH_CHECK_DELAY after a send).
MIN_AGE_FOR_NOT_THERE = 5 * 60
NEAR_SECONDS = 60 * 60
CONFIRMED_DETAIL = "found in WeTrakr's history"
WITHIN_HOUR_DETAIL = "already on WeTrakr, within the hour"
SAME_DAY_DETAIL = "already on WeTrakr, the same day"
ALREADY_ANSWER_DETAIL = "already on WeTrakr (its answer)"
# Still UNCERTAIN, and never sent by itself: missing ones wait for the
# person's go-ahead on the review page, unclear ones are only listed.
MISSING_DETAIL = "missing on WeTrakr, waiting for your go-ahead"
UNCLEAR_DETAIL = "unclear: WeTrakr's history can't settle it"
GO_AHEAD_DETAIL = "missing on WeTrakr, sent after your go-ahead"
# 0.221.0: a rewatch never sent that WeTrakr's history can't settle (see
# settle_before_send): not sent, listed as unclear, never sent by itself.
NOT_SENT_DETAIL = "not sent: WeTrakr's history can't tell whether it is there"
# Details of records a check has looked at already (the automatic check
# after a send is only for ones that no check has seen).
CHECKED_DETAILS = (MISSING_DETAIL, UNCLEAR_DETAIL, NOT_SENT_DETAIL)
ALREADY_DETAILS = (CONFIRMED_DETAIL, WITHIN_HOUR_DETAIL, SAME_DAY_DETAIL, ALREADY_ANSWER_DETAIL)


class CheckIncomplete(Exception):
    """WeTrakr's history could not be read in full, or in a shape Spool
    knows: nothing was changed. The message names field names only."""


def _fields(value):
    """The field names of one answer entry, never its values."""
    return ", ".join(sorted(str(k) for k in value)) if isinstance(value, dict) else type(value).__name__


def _title_keys(title):
    """Every id WeTrakr may name this title by."""
    external = title.external_ids or {}
    keys = set()
    for name in ("wetrakr", "tmdb", "imdb"):
        value = str(external.get(name) or "").strip()
        if value:
            keys.add((name, value))
    return keys


def _row_time(row):
    if not isinstance(row, dict):
        return None
    try:
        when = datetime.fromisoformat(str(row.get("watched_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=dt_timezone.utc)


def _row_play(row, target):
    """(kind, title keys, season, episode, second) for one compact row, or
    None when it doesn't have what a match needs. WeTrakr's compact rows:
    type, id, ids, play_id, watched_at (id and ids are the movie's or the
    episode's); an episode row adds show_id, show_ids, season_id,
    season_number and number."""
    when = _row_time(row)
    if when is None:
        return None
    if target == "movies":
        own_id, ids, season, episode = row.get("id"), row.get("ids"), None, None
    else:
        own_id, ids = row.get("show_id"), row.get("show_ids")
        season, episode = row.get("season_number"), row.get("number")
        if not isinstance(season, int) or not isinstance(episode, int):
            return None
    keys = {("wetrakr", str(own_id))} if own_id is not None else set()
    for name, value in (ids or {}).items() if isinstance(ids, dict) else ():
        if name in ("tmdb", "imdb") and value not in (None, ""):
            keys.add((name, str(value)))
    if not keys:
        return None
    return ("movie" if target == "movies" else "episode", frozenset(keys), season, episode, _second(when))


def _event_play(event):
    episode = event.episode
    return (
        "movie" if _is_movie(event) else "episode", _title_keys(event.title),
        episode.season if episode else None, episode.episode if episode else None, _second(event.watched_at),
    )


def _day(second, tz=dt_timezone.utc):
    return (_EPOCH + timedelta(seconds=second)).astimezone(tz).date()


def _same_day(a, b, tz):
    """Two moments (epoch seconds) on the same calendar day, in UTC or in
    the profile's own timezone (the days Spool shows)."""
    return _day(a) == _day(b) or _day(a, tz) == _day(b, tz)


def _read_history(targets, read_page, page_size):
    """Every play of these targets, read to the end before anything is
    decided: (plays, complete, oldest, unreadable)."""
    plays, complete, oldest, unreadable = [], {}, {}, []
    for target in targets:
        kind = "movie" if target == "movies" else "episode"
        after, pages, rows_read, bad_fields = None, 0, 0, None
        while True:
            if pages >= CHECK_MAX_PAGES:
                raise CheckIncomplete(f"WeTrakr's {target} history has more than {CHECK_MAX_PAGES} pages")
            rows, after = read_page(target, after)
            pages += 1
            if not isinstance(rows, list):
                logger.warning("check_uncertain: unexpected %s history answer, fields: %s", target, _fields(rows))
                raise CheckIncomplete(f"WeTrakr's {target} history came back in an unexpected shape ({_fields(rows)})")
            for row in rows:
                rows_read += 1
                play = _row_play(row, target)
                if play is None:
                    if bad_fields is None:
                        bad_fields = _fields(row)
                        logger.warning("check_uncertain: a %s history row Spool can't read, fields: %s", target, bad_fields)
                    when = _row_time(row)
                    unreadable.append((kind, _second(when) if when else None))
                    continue
                plays.append(play)
                oldest[kind] = min(oldest.get(kind, play[4]), play[4])
            if not rows or not after:
                # A full page with no next one may have been cut short.
                complete[kind] = len(rows) < page_size
                break
        if rows_read and not any(p[0] == kind for p in plays):
            raise CheckIncomplete(f"no row of WeTrakr's {target} history could be read (fields: {bad_fields})")
    return plays, complete, oldest, unreadable


def _match_one_to_one(watches, plays, tz=dt_timezone.utc):
    """watches: [(event, (kind, keys, season, episode, second))]. Each play
    of WeTrakr's history pairs with one watch at most: the exact second
    first, then the closest within an hour, then the closest on the same
    day (UTC or the profile's timezone, see _same_day). Returns {event id:
    1 | 2 | 3} (the tier it matched in)."""
    by_item = {}
    for index, (kind, keys, season, episode, second) in enumerate(plays):
        by_item.setdefault((kind, season, episode), []).append(index)

    def candidates(play):
        kind, keys, season, episode, _s = play
        return [i for i in by_item.get((kind, season, episode), ()) if plays[i][1] & keys]

    matched, used = {}, set()
    for tier, fits in ((1, lambda a, b: a == b), (2, lambda a, b: abs(a - b) <= NEAR_SECONDS),
                       (3, lambda a, b: _same_day(a, b, tz))):
        pairs = []
        for event, play in watches:
            if event.id in matched:
                continue
            for index in candidates(play):
                if index not in used and fits(play[4], plays[index][4]):
                    pairs.append((abs(play[4] - plays[index][4]), event.watched_at, event.id, index))
        for _gap, _when, event_id, index in sorted(pairs):
            if event_id in matched or index in used:
                continue
            matched[event_id] = tier
            used.add(index)
    return matched


def check_uncertain(profile, read_page, page_size=None, now=None):
    """Settles this profile's unconfirmed rewatches from WeTrakr's history.
    read_page(target, after) -> (rows, next after or None) reads one compact
    page ("movies" / "episodes"); it may raise (a daily quota) - then, like
    any failure here, nothing is changed. The whole history is read before
    anything is decided, and nothing is sent from here.

    Spool's watches of the same title (any id both know), season and episode
    are paired one to one with WeTrakr's plays (see _match_one_to_one), the
    watches Spool sent or got from WeTrakr included, so three watches need
    three plays. Paired at the same second: SENT. Within the hour or the
    same day (a play imported with another time): ALREADY. Neither is ever
    sent. Not paired: still UNCERTAIN, as MISSING_DETAIL - shown on the
    review page and sent only after the person's go-ahead - when it is
    provably not there:
    - the same movie or episode is on WeTrakr at other times (the ids match);
    - the history was read to its end (the last page was not full), and the
      watch is not older than the oldest play read;
    - no unreadable row is from the same day;
    - its record was last written over MIN_AGE_FOR_NOT_THERE ago.
    Otherwise UNCLEAR_DETAIL: listed, never sent by itself.
    Returns {"checked", "confirmed", "already", "missing", "unclear"}."""
    from django.utils import timezone

    page_size = page_size or wetrakr.COMPACT_PAGE_SIZE
    now = now or timezone.now()
    records = list(
        PushRecord.objects.filter(profile=profile, provider=PROVIDER, status=PushRecord.Status.UNCERTAIN)
        .select_related("watch_event__title", "watch_event__episode")
    )
    result = {"checked": len(records), "confirmed": 0, "already": 0, "missing": 0, "unclear": 0}
    if not records:
        return result
    loaded = {r.watch_event_id: (r.updated_at, r.detail) for r in records}
    events = [r.watch_event for r in records]
    targets = [t for t, wanted in (("movies", any(_is_movie(e) for e in events)),
                                   ("episodes", any(e.episode_id for e in events))) if wanted]
    plays, complete, oldest, unreadable = _read_history(targets, read_page, page_size)

    # Spool's other watches of these titles that WeTrakr holds too take
    # their plays in the same pairing.
    uncertain_ids = {e.id for e in events}
    known = list(
        WatchEvent.objects.filter(profile=profile, title_id__in={e.title_id for e in events})
        .exclude(id__in=uncertain_ids)
        .filter(Q(source=WatchEvent.Source.WETRAKR) | Q(
            id__in=PushRecord.objects.filter(
                provider=PROVIDER, status__in=(PushRecord.Status.SENT, PushRecord.Status.ALREADY)
            ).values("watch_event_id")))
        .select_related("title", "episode")
    )
    watches = [(e, _event_play(e)) for e in sorted(known + events, key=lambda e: (e.watched_at, e.id))]
    from .selectors import profile_zoneinfo

    tz = profile_zoneinfo(profile)
    matched = _match_one_to_one(watches, plays, tz)
    # A rewatch at the very second of a watch Spool got from WeTrakr is that
    # same play coming back: confirmed with it, never a missing one.
    echoes = {
        (e.title_id, e.episode_id, _second(e.watched_at))
        for e in known if e.source == WatchEvent.Source.WETRAKR and matched.get(e.id) == 1
    }

    outcome = {}
    for event in events:
        tier = matched.get(event.id)
        if tier is None and (event.title_id, event.episode_id, _second(event.watched_at)) in echoes:
            tier = 1
        if tier == 1:
            outcome[event.id] = (PushRecord.Status.SENT, CONFIRMED_DETAIL)
            continue
        if tier in (2, 3):
            outcome[event.id] = (PushRecord.Status.ALREADY, WITHIN_HOUR_DETAIL if tier == 2 else SAME_DAY_DETAIL)
            continue
        kind, keys, season, episode, second = _event_play(event)
        missing = (
            any(p[0] == kind and p[2] == season and p[3] == episode and p[1] & keys for p in plays)
            and complete.get(kind, False)
            and second >= oldest.get(kind, second)
            and not any(k == kind and (at is None or _same_day(at, second, tz)) for k, at in unreadable)
            and (now - loaded[event.id][0]).total_seconds() >= MIN_AGE_FOR_NOT_THERE
        )
        outcome[event.id] = (PushRecord.Status.UNCERTAIN, MISSING_DETAIL if missing else UNCLEAR_DETAIL)

    for event in events:
        status, detail = outcome[event.id]
        # Only if it is still the same unconfirmed record (a send may have
        # run meanwhile), in one statement. updated_at stays the send's, so
        # a second check still sees how old the send is.
        still = PushRecord.objects.filter(
            provider=PROVIDER, watch_event=event, status=PushRecord.Status.UNCERTAIN, updated_at=loaded[event.id][0]
        ).update(status=status, detail=detail[:255])
        if not still:
            continue
        if status == PushRecord.Status.SENT:
            result["confirmed"] += 1
        elif status == PushRecord.Status.ALREADY:
            result["already"] += 1
        elif detail == MISSING_DETAIL:
            result["missing"] += 1
        else:
            result["unclear"] += 1
    return result


def check_note(result):
    """The Logs line for a check."""
    there = result["confirmed"] + result["already"]
    parts = [f"{there:,} already on WeTrakr"]
    if result["missing"]:
        parts.append(f"{result['missing']:,} missing, waiting for your go-ahead")
    if result["unclear"]:
        parts.append(f"{result['unclear']:,} unclear")
    n = result["checked"]
    return f"Checked {n:,} unconfirmed rewatch{'' if n == 1 else 'es'}: " + ", ".join(parts)


def settle_before_send(profile, plan, read_page, new_since=None, page_size=None):
    """Rewatches never sent before, looked up in WeTrakr's history before
    they go (0.221.0), with check_uncertain's one-to-one pairing: the same
    second, then the closest within the hour, then the closest on the same
    day. The other watches of those titles that WeTrakr may hold - sent,
    already there, from WeTrakr, or unconfirmed - are paired too, so three
    watches need three plays. One already there is recorded ALREADY and not
    sent: a play imported into WeTrakr from a Spool export, with another
    time, is never added a second time.

    Not paired:
    - watched after the last send (new_since): sent, as any new watch;
    - the history not read to its end, or an unreadable row that day: left
      pending, tried again next run;
    - WeTrakr has no play of that movie or episode at all although Spool
      sent or got one (its ids may not match), or the watch is older than
      every play read: not sent, recorded unconfirmed (NOT_SENT_DETAIL) -
      listed on the review page, never sent by itself;
    - otherwise: sent.
    The history can't be read: all wait (pending). A daily limit or a
    refused sign-in (401/403) propagates. Takes every one not to be sent
    now out of the plan; returns (already, held, unclear)."""
    from .selectors import profile_zoneinfo

    page_size = page_size or wetrakr.COMPACT_PAGE_SIZE
    units = [(e, r) for e, r in plan.rewatch_movies] + [
        (e, g["ref"]) for g in plan.rewatch_shows.values() for e in g["events"]
    ]
    events = [e for e, _r in units]
    if not events:
        return 0, 0, 0
    targets = [t for t, wanted in (("movies", any(_is_movie(e) for e in events)),
                                   ("episodes", any(e.episode_id for e in events))) if wanted]
    try:
        plays, complete, oldest, unreadable = _read_history(targets, read_page, page_size)
    except wetrakr.WeTrakrQuotaError:
        raise
    except requests.HTTPError as exc:
        if _http_status(exc) in (401, 403):
            raise  # a refused sign-in: the run fails and says so
        return _hold_all(plan, events, exc)
    except (CheckIncomplete, requests.RequestException, ValueError) as exc:
        return _hold_all(plan, events, exc)

    pending_ids = {e.id for e in events}
    others = list(
        WatchEvent.objects.filter(profile=profile, title_id__in={e.title_id for e in events})
        .exclude(id__in=pending_ids)
        .filter(Q(source=WatchEvent.Source.WETRAKR) | Q(
            id__in=PushRecord.objects.filter(
                provider=PROVIDER,
                status__in=(PushRecord.Status.SENT, PushRecord.Status.ALREADY, PushRecord.Status.UNCERTAIN),
            ).values("watch_event_id")))
        .select_related("title", "episode")
    )
    uncertain_ids = set(PushRecord.objects.filter(
        provider=PROVIDER, watch_event__in=others, status=PushRecord.Status.UNCERTAIN
    ).values_list("watch_event_id", flat=True))
    # Items (title, episode) WeTrakr should hold: sent, already there, or from it.
    held_by_wetrakr = {(e.title_id, e.episode_id) for e in others if e.id not in uncertain_ids}
    tz = profile_zoneinfo(profile)
    watches = [(e, _event_play(e)) for e in sorted(others + events, key=lambda e: (e.watched_at, e.id))]
    matched = _match_one_to_one(watches, plays, tz)
    echoes = {
        (e.title_id, e.episode_id, _second(e.watched_at))
        for e in others if e.source == WatchEvent.Source.WETRAKR and matched.get(e.id) == 1
    }
    done, held, unclear = set(), set(), set()
    for event in events:
        tier = matched.get(event.id)
        if tier is None and (event.title_id, event.episode_id, _second(event.watched_at)) in echoes:
            tier = 1
        if tier:
            detail = {1: CONFIRMED_DETAIL, 2: WITHIN_HOUR_DETAIL, 3: SAME_DAY_DETAIL}[tier]
            _record(profile, event, PushRecord.Status.ALREADY, detail)
            done.add(event.id)
            continue
        if new_since is not None and event.watched_at > new_since:
            continue  # a new watch: it goes
        kind, keys, season, episode, second = _event_play(event)
        if not complete.get(kind, False) or any(
            k == kind and (at is None or _same_day(at, second, tz)) for k, at in unreadable
        ):
            held.add(event.id)
            continue
        item_there = any(p[0] == kind and p[2] == season and p[3] == episode and p[1] & keys for p in plays)
        if (not item_there and (event.title_id, event.episode_id) in held_by_wetrakr) or (
            kind in oldest and second < oldest[kind]
        ):
            _record(profile, event, PushRecord.Status.UNCERTAIN, NOT_SENT_DETAIL)
            unclear.add(event.id)
    _drop_rewatches(plan, done | held | unclear)
    return len(done), len(held), len(unclear)


def _hold_all(plan, events, exc):
    logger.warning("settle_before_send: history not read (%s) - %d rewatches wait", type(exc).__name__, len(events))
    _drop_rewatches(plan, {e.id for e in events})
    return 0, len(events), 0


def _drop_rewatches(plan, ids):
    plan.rewatch_movies = [(e, r) for e, r in plan.rewatch_movies if e.id not in ids]
    for key in list(plan.rewatch_shows):
        group = plan.rewatch_shows[key]
        group["events"] = [e for e in group["events"] if e.id not in ids]
        group["entries"] = [(e, ep) for e, ep in group["entries"] if e.id not in ids]
        if not group["events"]:
            del plan.rewatch_shows[key]


def _rewatch_records(profile):
    # Every unconfirmed record, as status() and check_uncertain count them.
    return PushRecord.objects.filter(profile=profile, provider=PROVIDER)


def _titled(records, limit=500):
    events = [r.watch_event for r in records.select_related("watch_event__title", "watch_event__episode")
              .order_by("watch_event__title__name", "watch_event__watched_at")[:limit]]
    return [(e.title_id, label(e), e.watched_at) for e in events]


def rewatch_review(profile):
    """The review page after a check: how many rewatches are already on
    WeTrakr, which are missing (sent only after the go-ahead) and which are
    unclear (never sent by themselves), with their titles."""
    records = _rewatch_records(profile)
    missing = records.filter(status=PushRecord.Status.UNCERTAIN, detail=MISSING_DETAIL)
    unclear = records.filter(status=PushRecord.Status.UNCERTAIN).exclude(detail=MISSING_DETAIL)
    already = records.filter(detail__in=ALREADY_DETAILS)
    missing_ids = sorted(missing.values_list("id", flat=True))
    return {
        "already": already.count(),
        # Released on this page, waiting for the next send (0.221.0).
        "released": records.filter(status=PushRecord.Status.ERROR, detail=GO_AHEAD_DETAIL).count(),
        "missing": len(missing_ids),
        "unclear": unclear.count(),
        "missing_titles": _titled(missing),
        "unclear_titles": _titled(unclear),
        "missing_key": _missing_key(missing_ids),
    }


def _missing_key(ids):
    import hashlib

    return hashlib.sha256(",".join(map(str, ids)).encode()).hexdigest()[:16]


def release_missing(profile, key):
    """The go-ahead for the missing rewatches shown on the review page: they
    become pending (sent by the next send). Only when the page showed
    exactly these (key); returns how many, or None when they changed."""
    missing = _rewatch_records(profile).filter(status=PushRecord.Status.UNCERTAIN, detail=MISSING_DETAIL)
    ids = sorted(missing.values_list("id", flat=True))
    if _missing_key(ids) != key:
        return None
    # Still missing at the moment of the update: one a check settled
    # meanwhile is never reopened.
    return PushRecord.objects.filter(
        id__in=ids, status=PushRecord.Status.UNCERTAIN, detail=MISSING_DETAIL
    ).update(status=PushRecord.Status.ERROR, detail=GO_AHEAD_DETAIL)


# --- payloads ---------------------------------------------------------------


def movie_item(event, ref):
    return {**ref, "status": "watched", "tracked_at": _iso(event.watched_at)}


def show_item(group, events=None):
    entries = group.get("entries") or [(event, event.episode) for event in events or group["events"]]
    seasons = {}
    for event, episode in entries:
        seasons.setdefault(episode.season, []).append(
            {"number": episode.episode, "status": "watched", "tracked_at": _iso(event.watched_at)}
        )
    return {
        **group["ref"],
        "status": "watched",
        "seasons": [{"number": number, "episodes": eps} for number, eps in sorted(seasons.items())],
    }


# --- results ----------------------------------------------------------------


def _classify(error):
    return PushRecord.Status.ALREADY if "already" in (error or "").lower() else PushRecord.Status.ERROR


def _failures(response):
    """[(entry, status, detail)] from a Tracking Update's notFound/errored."""
    found = []
    for entries in (response.get("notFound") or {}).values():
        for entry in entries or []:
            found.append((entry, PushRecord.Status.NOT_FOUND, "not in WeTrakr's catalog"))
    for entries in (response.get("errored") or {}).values():
        for entry in entries or []:
            error = entry.get("error") if isinstance(entry, dict) else str(entry)
            found.append((entry, _classify(error), (error or "refused")[:255]))
    return found


def _record(profile, event, status, detail=""):
    record = PushRecord.objects.filter(provider=PROVIDER, watch_event=event).first()
    attempts = record.attempts if record else 0
    if status == PushRecord.Status.ERROR:
        attempts += 1
        if attempts >= MAX_ATTEMPTS:
            status = PushRecord.Status.FAILED
    PushRecord.objects.update_or_create(
        provider=PROVIDER, watch_event=event,
        defaults={"profile": profile, "status": status, "detail": detail[:255], "attempts": attempts},
    )
    return status


def apply_movie_response(profile, batch, response):
    """batch: [(event, ref)]. Marks each event from a Tracking Update."""
    by_key = {}
    for event, ref in batch:
        for key in _ref_keys(ref):
            by_key.setdefault(key, []).append(event)
    outcome = {event.id: (PushRecord.Status.SENT, "") for event, _ref in batch}
    for entry, status, detail in _failures(response):
        for key in _entry_keys(entry):
            for event in by_key.get(key, []):
                outcome[event.id] = (status, detail)
    return _save(profile, [e for e, _r in batch], outcome)


def apply_show_response(profile, groups, response):
    """groups: [(group, events)] sent in one request."""
    by_key = {}
    for index, (group, _events) in enumerate(groups):
        for key in _ref_keys(group["ref"]):
            by_key.setdefault(key, set()).add(index)
    outcome = {}
    for _group, events in groups:
        for event in events:
            outcome[event.id] = (PushRecord.Status.SENT, "")
    unattributed = []
    for entry, status, detail in _failures(response):
        indexes = set()
        for key in _entry_keys(entry):
            indexes |= by_key.get(key, set())
        if not indexes:
            unattributed.append(detail)
            continue
        for index in indexes:
            for event in groups[index][1]:
                outcome[event.id] = (status, detail)
    if unattributed:
        # WeTrakr refused something we cannot tie to a show: do not call the
        # batch sent - keep it to be tried again.
        for _group, events in groups:
            for event in events:
                if outcome[event.id][0] == PushRecord.Status.SENT:
                    outcome[event.id] = (PushRecord.Status.ERROR, ("unmatched: " + unattributed[0])[:255])
    return _save(profile, [e for _g, events in groups for e in events], outcome)


def _played(response):
    """How many plays the answer says it created, by (kind, time): from
    added.plays, which names every play a write made."""
    plays = Counter()
    added = response.get("added") if isinstance(response, dict) else None
    entries = (added or {}).get("plays") if isinstance(added, dict) else None
    if entries and isinstance(entries, list):
        # What WeTrakr's added.plays entries carry, by field name only (the
        # docs show play_id; matching needs type and watched_at).
        logger.info("WeTrakr added.plays entry fields: %s", _fields(entries[0]))
    for play in entries if isinstance(entries, list) else []:
        if not isinstance(play, dict):
            continue
        try:
            when = datetime.fromisoformat(str(play.get("watched_at") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt_timezone.utc)
        plays[(play.get("type"), _second(when))] += 1
    return plays


def remember_play_ids(events, response):
    """Stores WeTrakr's play id on a sent watch the answer names (added.plays;
    SPL-68 ties a removal on WeTrakr to it). The docs only promise play_id in
    those rows, so a play is matched by kind and moment to the second, and
    only when exactly one sent watch and one play share that: episodes
    marked watched together at one moment are left without an id rather
    than risk a wrong one (the next read of WeTrakr's history gives each its
    own, by title and episode)."""
    added = response.get("added") if isinstance(response, dict) else None
    named = [p for p in (added or {}).get("plays") or [] if isinstance(p, dict) and p.get("play_id")]
    unnamed = [e for e in events if not e.wetrakr_play_id]
    if len(named) == 1 and len(unnamed) == 1 and not named[0].get("watched_at"):
        # WeTrakr's real answer names only play_id (0.220.1): with one watch
        # sent and one play written, that play is this watch's. The others
        # get theirs when the next sync reads them back from WeTrakr.
        WatchEvent.objects.filter(pk=unnamed[0].pk).update(wetrakr_play_id=str(named[0]["play_id"])[:40])
        return
    by_moment = {}
    for play in (added or {}).get("plays") or []:
        if not isinstance(play, dict) or not play.get("play_id"):
            continue
        try:
            when = datetime.fromisoformat(str(play.get("watched_at") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt_timezone.utc)
        by_moment.setdefault((play.get("type"), _second(when)), []).append(str(play["play_id"])[:40])
    sent = {}
    for event in events:
        if not event.wetrakr_play_id:
            sent.setdefault(("movie" if _is_movie(event) else "episode", _second(event.watched_at)), []).append(event)
    for key, same in sent.items():
        ids = by_moment.get(key) or []
        if len(same) == 1 and len(ids) == 1:
            WatchEvent.objects.filter(pk=same[0].pk).update(wetrakr_play_id=ids[0])


def apply_rewatch_response(profile, units, response):
    """units: [(event, ref)] - one per rewatch in a request that was sent with
    allow_rewatch=true. An event is SENT only when the answer names the play
    it made; a refusal WeTrakr attributes to it is NOT_FOUND / ALREADY / ERROR
    (nothing was written); anything else is UNCERTAIN."""
    plays = _played(response)
    by_key = {}
    for event, ref in units:
        for key in _ref_keys(ref):
            by_key.setdefault(key, []).append(event)
    refused = {}
    for entry, status, detail in _failures(response):
        for key in _entry_keys(entry):
            for event in by_key.get(key, []):
                refused[event.id] = (status, detail)
    outcome = {}
    for event, _ref in units:
        play = ("movie" if _is_movie(event) else "episode", _second(event.watched_at))
        if plays[play] > 0:
            plays[play] -= 1
            outcome[event.id] = (PushRecord.Status.SENT, "")
        elif event.id in refused:
            outcome[event.id] = refused[event.id]
    # The rest: WeTrakr's counts may still settle them (its added.plays names
    # only play_id). Every one written, or every one already there
    # ("existing"), and nothing else: settled. Anything in between can't be
    # told apart per watch: UNCERTAIN, for the history check.
    rest = [event for event, _ref in units if event.id not in outcome]
    if rest:
        named = sum(1 for status, _d in outcome.values() if status == PushRecord.Status.SENT)
        added_left = _added_count(response) - named
        existing = _existing_count(response)
        if added_left == len(rest) and existing == 0:
            settled = (PushRecord.Status.SENT, "")
        elif added_left <= 0 and existing >= len(rest):
            settled = (PushRecord.Status.ALREADY, ALREADY_ANSWER_DETAIL)
        else:
            settled = (PushRecord.Status.UNCERTAIN, "WeTrakr's answer did not name this play")
        for event in rest:
            outcome[event.id] = settled
    return _save(profile, [e for e, _r in units], outcome)


def _added_count(response):
    """How many plays WeTrakr says a write added."""
    added = response.get("added") if isinstance(response, dict) else None
    if not isinstance(added, dict):
        return 0
    if isinstance(added.get("plays"), list):
        return len(added["plays"])
    return sum(v for k, v in added.items() if k in ("movies", "episodes") and isinstance(v, int))


def _existing_count(response):
    """How many of a write's items WeTrakr says it had already ("existing")."""
    existing = response.get("existing") if isinstance(response, dict) else None
    if not isinstance(existing, dict):
        return 0
    return sum(v for k, v in existing.items() if k in ("movies", "episodes") and isinstance(v, int))


def _save(profile, events, outcome):
    counts = {}
    for event in events:
        status, detail = outcome[event.id]
        final = _record(profile, event, status, detail)
        counts[final] = counts.get(final, 0) + 1
    return counts


# --- id lookups -------------------------------------------------------------


def resolve_ids(plan):
    """Looks up a TMDB id for each title in plan.unresolved and keeps it on
    the title (exact name, year and kind only). Returns (resolved, no_match,
    deferred) as sets of title ids: found; searched without an exact match;
    could not be searched (no TMDB key, or TMDB unreachable) - left to try
    again."""
    resolved, no_match, deferred = set(), set(), set()
    titles = {event.title_id: event.title for event in plan.unresolved}
    if titles and not tmdb._api_key():
        return resolved, no_match, set(titles)
    for title_id, title in titles.items():
        try:
            match = tmdb.find_exact_match(title.media_type, title.name, title.year)
        except requests.RequestException as exc:
            # No traceback: a requests error's text carries the request URL, which has the API key.
            logger.warning("WeTrakr send: TMDB lookup failed for %r (%s)", title.name, type(exc).__name__)
            deferred.add(title_id)
            continue
        if not match:
            no_match.add(title_id)
            continue
        if Title.objects.exclude(pk=title.pk).filter(
            Q(external_ids__tmdb=match["id"]) | Q(external_ids__tmdb=str(match["id"]))
        ).exists():
            # Another title already has that id: it is a duplicate to merge by
            # hand, not something to give a second copy of the id.
            no_match.add(title_id)
            continue
        external = dict(title.external_ids or {})
        external["tmdb"] = match["id"]
        external["tmdb_kind"] = match["kind"]
        title.external_ids = external
        title.save(update_fields=["external_ids"])
        resolved.add(title_id)
    return resolved, no_match, deferred


# --- ratings, the Watchlist, lists (the ledger) -----------------------------


def _ledger(profile, kind):
    return {
        item.key: item
        for item in PushedItem.objects.filter(profile=profile, provider=PROVIDER, kind=kind)
    }


def _needs_sending(row, value):
    """Not sent yet, changed since it was sent, or a failure still worth
    another try. Anything else (sent, not found, given up on) is final for
    that value."""
    if row is None or row.value != value:
        return True
    return row.status == PushRecord.Status.ERROR


def _ledger_save(profile, kind, key, value, status, detail="", previous=None):
    attempts = previous.attempts if previous is not None and previous.value == value else 0
    if status == PushRecord.Status.ERROR:
        attempts += 1
        if attempts >= MAX_ATTEMPTS:
            status = PushRecord.Status.FAILED
    PushedItem.objects.update_or_create(
        profile=profile, provider=PROVIDER, kind=kind, key=key,
        defaults={"value": value[:60], "status": status, "detail": detail[:255], "attempts": attempts},
    )
    return status


def _rating_targets(profile):
    """The latest rating of each movie and of each show, and each season rating. Ratings that came from WeTrakr are not sent back."""
    targets = {}
    events = (
        WatchEvent.objects.filter(profile=profile, user_rating__isnull=False)
        .exclude(source=WatchEvent.Source.WETRAKR)
        .select_related("title", "episode")
        .order_by("watched_at", "id")
    )
    for event in events:  # oldest first, so the latest rating wins
        # Spool keeps a show's own rating on its latest rated watch, which is
        # usually an episode, so it cannot tell that from an episode rating:
        # like the title page, a show gets the latest score of any of its
        # watches, as one show rating. Episodes are not rated one by one.
        if _title_is_movie(event.title):
            key, kind = f"movie:{event.title_id}", "movie"
        else:
            key, kind = f"show:{event.title_id}", "show"
        targets[key] = {
            "key": key, "kind": kind, "title": event.title, "rating": event.user_rating,
            "season": None, "episode": None,
        }
    for rating in SeasonRating.objects.filter(profile=profile).select_related("title"):
        key = f"season:{rating.title_id}:{rating.season}"
        targets[key] = {
            "key": key, "kind": "season", "title": rating.title, "rating": rating.rating,
            "season": rating.season, "episode": None,
        }
    return list(targets.values())


def _pending_ratings(profile):
    ledger = _ledger(profile, PushedItem.Kind.RATING)
    return [t for t in _rating_targets(profile) if _needs_sending(ledger.get(t["key"]), str(t["rating"]))]


def _rating_body(batch):
    """The /sync/ratings body for targets that all have a ref: movies and
    whole shows by themselves, seasons and episodes nested in their show by
    number (a show item then rates only what is nested in it)."""
    movies, shows, nested = [], [], {}
    for target in batch:
        ref, rating = target["ref"], target["rating"]
        if target["kind"] == "movie":
            movies.append({**ref, "rating": rating})
        elif target["kind"] == "show":
            shows.append({**ref, "rating": rating})
        else:
            show = nested.setdefault(target["title"].id, {"ref": ref, "seasons": {}})
            season = show["seasons"].setdefault(target["season"], {"rating": None, "episodes": []})
            if target["kind"] == "season":
                season["rating"] = rating
            else:
                season["episodes"].append({"number": target["episode"], "rating": rating})
    for show in nested.values():
        seasons = []
        for number, season in sorted(show["seasons"].items()):
            item = {"number": number}
            if season["rating"] is not None:
                item["rating"] = season["rating"]
            if season["episodes"]:
                item["episodes"] = season["episodes"]
            seasons.append(item)
        shows.append({**show["ref"], "seasons": seasons})
    body = {}
    if movies:
        body["movies"] = movies
    if shows:
        body["shows"] = shows
    return body


def _apply_extra(profile, kind, batch, response):
    """batch: [{"key", "value", "ref"}] sent in one request that is safe to
    repeat (a rating replaces, the planning list and a list add are no-ops the
    second time). Marks each from the answer's notFound/errored."""
    by_key = {}
    for item in batch:
        for key in _ref_keys(item["ref"]):
            by_key.setdefault(key, []).append(item)
    outcome = {item["key"]: (PushRecord.Status.SENT, "") for item in batch}
    unattributed = []
    for entry, status, detail in _failures(response if isinstance(response, dict) else {}):
        matched = False
        for key in _entry_keys(entry):
            for item in by_key.get(key, []):
                outcome[item["key"]] = (status, detail)
                matched = True
        if not matched:
            unattributed.append(detail)
    if unattributed:
        for item in batch:
            if outcome[item["key"]][0] == PushRecord.Status.SENT:
                outcome[item["key"]] = (PushRecord.Status.ERROR, ("unmatched: " + unattributed[0])[:255])
    ledger = _ledger(profile, kind)
    counts = {}
    for item in batch:
        status, detail = outcome[item["key"]]
        final = _ledger_save(profile, kind, item["key"], item["value"], status, detail, ledger.get(item["key"]))
        counts[final] = counts.get(final, 0) + 1
    return counts


def _watchlist_titles(profile):
    """Titles on the Watchlist that Spool has no watch of at all."""
    watched = WatchEvent.objects.filter(profile=profile).values("title_id")
    items = (
        WatchListItem.objects.filter(watchlist__profile=profile, watchlist__is_watchlist=True)
        .exclude(title_id__in=watched)
        .select_related("title")
        .order_by("added_at", "id")
    )
    seen, titles = set(), []
    for item in items:
        if item.title_id not in seen:
            seen.add(item.title_id)
            titles.append(item.title)
    return titles


def _pending_watchlist(profile):
    ledger = _ledger(profile, PushedItem.Kind.WATCHLIST)
    return [t for t in _watchlist_titles(profile) if _needs_sending(ledger.get(f"title:{t.id}"), "planning")]


def _pending_lists(profile):
    """[(WatchList, [WatchListItem])] - the profile's own lists (not the
    Watchlist) with the items not yet on WeTrakr."""
    ledger = _ledger(profile, PushedItem.Kind.LIST)
    sent = _ledger(profile, PushedItem.Kind.LIST_ITEM)
    pending = []
    for wl in WatchList.objects.filter(profile=profile, is_watchlist=False).order_by("id"):
        remote = ledger.get(f"list:{wl.id}")
        if remote is not None and remote.status == PushRecord.Status.FAILED:
            continue  # WeTrakr refused to make it (plan limit): not asked again
        remote_id = remote.value if remote is not None and remote.status == PushRecord.Status.SENT else ""
        items = [
            item for item in wl.items.select_related("title")
            if _needs_sending(sent.get(f"{wl.id}:{item.title_id}"), remote_id or "new")
        ]
        if items:
            pending.append((wl, items))
    return pending


# --- the send ---------------------------------------------------------------


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _show_requests(plan_shows, show_batch=SHOW_BATCH, episodes_per_request=EPISODES_PER_REQUEST):
    """Shows grouped into requests of at most show_batch shows and
    episodes_per_request episodes (a single show with more is sent whole)."""
    current, episodes = [], 0
    for group in plan_shows.values():
        size = len(group["entries"])
        if current and (len(current) >= show_batch or episodes + size > episodes_per_request):
            yield current
            current, episodes = [], 0
        current.append((group, group["events"]))
        episodes += size
    if current:
        yield current


def _http_status(exc):
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None)


def run(profile, post, sleep=time.sleep, max_requests=None, options=frozenset(), api=None, read_page=None,
        new_since=None):
    """Sends everything pending. post(body) -> the Tracking Update dict; it
    may raise (a daily quota, a network failure) - what was already saved
    stays saved and the rest is simply still pending next time.
    `options`: the extras in use (OPTIONS keys). `api`: an object with
    post_ratings(body), get_lists(), create_list(body) and add_list_items(
    list_id, body), needed for ratings and lists (the Watchlist uses `post`).
    `read_page(target, after)`: reads WeTrakr's compact history (see
    check_uncertain); given, rewatches never sent before are first looked up
    there (see settle_before_send) - the history is read at most once a run,
    and only when there are rewatches to send. `new_since`: the last send's
    time; a rewatch watched after it goes without being held.
    Returns {"sent", "already", "not_found", "errors", "skipped", "uncertain",
    "requests", "labels", "extras", "rewatch_already", "rewatch_held",
    "rewatch_unclear"}."""
    options = frozenset(options or ())
    plan = build_plan(profile, options)
    totals = {
        "sent": 0, "already": 0, "not_found": 0, "errors": 0, "skipped": 0, "uncertain": 0,
        "requests": 0, "labels": [], "extras": {"ratings": 0, "watchlist": 0, "lists": 0, "list_items": 0},
        "show_titles": set(),  # shows whose episodes were sent (SPL-66 sends their status again)
        "rewatch_already": 0, "rewatch_held": 0, "rewatch_unclear": 0,
    }

    if plan.unresolved:
        _resolved, no_match, deferred = resolve_ids(plan)
        plan = build_plan(profile, options, lookups=False, no_match=no_match, deferred=deferred)

    for event, status, detail in plan.skipped:
        _record(profile, event, status, detail)
        totals["skipped"] += 1

    def add(counts):
        totals["sent"] += counts.get(PushRecord.Status.SENT, 0)
        totals["already"] += counts.get(PushRecord.Status.ALREADY, 0)
        totals["not_found"] += counts.get(PushRecord.Status.NOT_FOUND, 0)
        totals["errors"] += counts.get(PushRecord.Status.ERROR, 0) + counts.get(PushRecord.Status.FAILED, 0)
        totals["uncertain"] += counts.get(PushRecord.Status.UNCERTAIN, 0)

    def spend():
        """True when another request may go out (and counts it)."""
        if max_requests is not None and totals["requests"] >= max_requests:
            return False
        if totals["requests"]:
            sleep(SECONDS_BETWEEN_WRITES)
        totals["requests"] += 1
        return True

    def send(body, allow_rewatch=False):
        if not spend():
            return None
        return post({**body, "allow_rewatch": allow_rewatch})

    # First watches, exactly as before.
    for batch in _chunks(plan.movies, MOVIE_BATCH):
        response = send({"movies": [movie_item(e, r) for e, r in batch]})
        if response is None:
            return totals
        add(apply_movie_response(profile, batch, response))
        remember_play_ids([e for e, _r in batch], response)
        totals["labels"] += [label(e) for e, _r in batch][: PREVIEW_SAMPLE * 4]

    for groups in _show_requests(plan.shows):
        response = send({"shows": [show_item(group) for group, _events in groups]})
        if response is None:
            return totals
        add(apply_show_response(profile, groups, response))
        remember_play_ids([e for _g, events in groups for e in events], response)
        totals["labels"] += [label(events[0]) for _g, events in groups]
        totals["show_titles"].update(e.title_id for _g, events in groups for e in events)

    # Rewatches: after every first watch, in requests of their own. First
    # looked up in WeTrakr's history (after the first watches, so a first
    # watch WeTrakr already had takes its own play).
    if (plan.rewatch_movies or plan.rewatch_shows) and read_page is not None:
        already, held, unclear = settle_before_send(profile, plan, read_page, new_since=new_since)
        totals["rewatch_already"], totals["rewatch_held"], totals["rewatch_unclear"] = already, held, unclear
        totals["already"] += already
    if plan.rewatch_movies or plan.rewatch_shows:
        if not _send_rewatches(profile, plan, send, add, totals):
            return totals

    if options & {"ratings", "watchlist", "lists"}:
        _send_extras(profile, options, post, api, spend, totals)
    return totals


def _send_rewatches(profile, plan, send, add, totals):
    """False when the run was cut short by max_requests."""

    def attempt(body, units):
        """One rewatch request. units: [(event, ref)]. An answer that cannot
        settle what was written leaves the events UNCERTAIN, never retried."""
        try:
            response = send(body, allow_rewatch=True)
        except wetrakr.WeTrakrQuotaError:
            raise  # refused before anything was written: still pending
        except requests.HTTPError as exc:
            code = _http_status(exc)
            if code is not None and 400 <= code < 500:
                raise  # refused outright: nothing was written, still pending
            _mark_uncertain(profile, units, exc, totals)
            raise PushInterrupted(_uncertain_message(units, exc)) from exc
        except Exception as exc:  # a timeout, a dropped connection, anything unreadable
            _mark_uncertain(profile, units, exc, totals)
            raise PushInterrupted(_uncertain_message(units, exc)) from exc
        if response is None:
            return None
        if not isinstance(response, dict):
            response = {}
        remember_play_ids([e for e, _r in units], response)
        return apply_rewatch_response(profile, units, response)

    for batch in _chunks(plan.rewatch_movies, REWATCH_MOVIE_BATCH):
        counts = attempt({"movies": [movie_item(e, r) for e, r in batch]}, batch)
        if counts is None:
            return False
        add(counts)
        totals["labels"] += [label(e) + " (rewatch)" for e, _r in batch][: PREVIEW_SAMPLE * 4]

    for groups in _show_requests(plan.rewatch_shows, REWATCH_SHOW_BATCH, REWATCH_EPISODES_PER_REQUEST):
        units = [(event, group["ref"]) for group, events in groups for event in events]
        counts = attempt({"shows": [show_item(group) for group, _events in groups]}, units)
        if counts is None:
            return False
        add(counts)
        totals["labels"] += [label(events[0]) + " (rewatch)" for _g, events in groups]
        totals["show_titles"].update(e.title_id for _g, events in groups for e in events)
    return True


def _mark_uncertain(profile, units, exc, totals):
    detail = f"no answer WeTrakr could confirm ({type(exc).__name__})"
    for event, _ref in units:
        _record(profile, event, PushRecord.Status.UNCERTAIN, detail)
    totals["uncertain"] += len(units)


def _uncertain_message(units, exc):
    n = len(units)
    return f"{n} rewatch{'' if n == 1 else 'es'} not confirmed - WeTrakr may or may not have logged them: {exc}"[:500]


def _send_extras(profile, options, post, api, spend, totals):
    """Ratings, the Watchlist and lists, in that order. Stops quietly when
    max_requests is reached; a quota or network error propagates (what was
    saved to the ledger stays)."""
    done = totals["extras"]

    if "ratings" in options and api is not None:
        pending = _pending_ratings(profile)
        ledger = _ledger(profile, PushedItem.Kind.RATING)
        sendable = []
        for target in pending:
            ref = title_ref(target["title"])
            if ref is None:
                _ledger_save(profile, PushedItem.Kind.RATING, target["key"], str(target["rating"]),
                             PushRecord.Status.NO_IDS, NO_IDS_DETAIL, ledger.get(target["key"]))
            else:
                sendable.append({**target, "ref": ref, "value": str(target["rating"])})
        for batch in _chunks(sendable, RATING_BATCH):
            if not spend():
                return
            response = api.post_ratings(_rating_body(batch))
            counts = _apply_extra(profile, PushedItem.Kind.RATING, batch, response)
            done["ratings"] += counts.get(PushRecord.Status.SENT, 0)

    if "watchlist" in options:
        ledger = _ledger(profile, PushedItem.Kind.WATCHLIST)
        sendable = []
        for title in _pending_watchlist(profile):
            ref = title_ref(title)
            key = f"title:{title.id}"
            if ref is None:
                _ledger_save(profile, PushedItem.Kind.WATCHLIST, key, "planning",
                             PushRecord.Status.NO_IDS, NO_IDS_DETAIL, ledger.get(key))
            else:
                sendable.append({"key": key, "value": "planning", "ref": ref, "movie": _title_is_movie(title)})
        for batch in _chunks(sendable, MOVIE_BATCH):
            if not spend():
                return
            body = {"allow_rewatch": False}
            movies = [{**i["ref"], "status": "planning"} for i in batch if i["movie"]]
            shows = [{**i["ref"], "status": "planning"} for i in batch if not i["movie"]]
            if movies:
                body["movies"] = movies
            if shows:
                body["shows"] = shows
            response = post(body)
            counts = _apply_extra(profile, PushedItem.Kind.WATCHLIST, batch, response)
            done["watchlist"] += counts.get(PushRecord.Status.SENT, 0)

    if "lists" in options and api is not None:
        _send_lists(profile, api, spend, totals)


def _send_lists(profile, api, spend, totals):
    done = totals["extras"]
    lists_ledger = _ledger(profile, PushedItem.Kind.LIST)
    pending = _pending_lists(profile)
    if not pending:
        return
    if not spend():
        return
    # The lists this account has now: a stored list id is only used if it is
    # still one of them (it may belong to an account that was disconnected),
    # and only a private list of the same name is adopted - never a public one.
    remote_ids, remote_by_name = set(), {}
    for existing in api.get_lists() or []:
        if isinstance(existing, dict) and existing.get("id") and existing.get("name"):
            remote_ids.add(str(existing["id"]))
            if existing.get("privacy") == "private":
                remote_by_name.setdefault(existing["name"], existing["id"])
    for wl, items in pending:
        row = lists_ledger.get(f"list:{wl.id}")
        remote_id = row.value if row is not None and row.status == PushRecord.Status.SENT and row.value else ""
        if remote_id and remote_id not in remote_ids:
            remote_id = ""
        if not remote_id:
            name = wl.name[:100]
            remote_id = remote_by_name.get(name)
            if remote_id is None:
                if not spend():
                    return
                try:
                    created = api.create_list({"name": name, "privacy": "private"})
                except requests.HTTPError as exc:
                    if _http_status(exc) != 420:  # 420: the plan's number of lists is reached
                        raise
                    _ledger_save(profile, PushedItem.Kind.LIST, f"list:{wl.id}", "", PushRecord.Status.FAILED,
                                 "WeTrakr's plan limit for lists", row)
                    continue
                remote_id = created.get("id") if isinstance(created, dict) else None
                if remote_id is None:
                    # Not confirmed: leave it. The next send looks the list up
                    # by name first, so nothing is made twice.
                    totals["errors"] += 1
                    continue
                remote_by_name[name] = remote_id
                done["lists"] += 1
            _ledger_save(profile, PushedItem.Kind.LIST, f"list:{wl.id}", str(remote_id), PushRecord.Status.SENT,
                         previous=row)
        sent = _ledger(profile, PushedItem.Kind.LIST_ITEM)
        sendable = []
        for item in items:
            ref = title_ref(item.title)
            key = f"{wl.id}:{item.title_id}"
            if ref is None:
                _ledger_save(profile, PushedItem.Kind.LIST_ITEM, key, str(remote_id),
                             PushRecord.Status.NO_IDS, NO_IDS_DETAIL, sent.get(key))
            else:
                sendable.append({"key": key, "value": str(remote_id), "ref": ref, "movie": _title_is_movie(item.title)})
        for batch in _chunks(sendable, LIST_ITEM_BATCH):
            if not spend():
                return
            body = {
                "movies": [i["ref"] for i in batch if i["movie"]],
                "shows": [i["ref"] for i in batch if not i["movie"]],
            }
            body = {key: value for key, value in body.items() if value}
            try:
                response = api.add_list_items(remote_id, body)
            except requests.HTTPError as exc:
                if _http_status(exc) != 420:  # 420: the plan's list size is reached
                    raise
                for entry in batch:
                    _ledger_save(profile, PushedItem.Kind.LIST_ITEM, entry["key"], entry["value"],
                                 PushRecord.Status.FAILED, "WeTrakr's plan limit for this list", sent.get(entry["key"]))
                break
            counts = _apply_extra(profile, PushedItem.Kind.LIST_ITEM, batch, response)
            done["list_items"] += counts.get(PushRecord.Status.SENT, 0)
