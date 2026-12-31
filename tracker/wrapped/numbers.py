"""0.219.0: the numbers Wrapped, Stats and Badges share, worked out one way.

- A watch's day is its date in the profile's own time zone (blank: the
  server's TIME_ZONE, as everywhere else in Spool).
- The longest run of days in a row comes from longest_run() alone.
- A level is worked out from the XP of the badge tiers earned by then
  (the 100-level scale), never from the old ProfileLevelUp rows.
"""

from dataclasses import dataclass
from datetime import date, datetime, time

from django.db.models.functions import TruncDate

from tracker import badges
from tracker.models import ProfileBadgeTier, WatchEvent

from .entries import profile_tz


def _dt(profile, d):
    return datetime.combine(d, time.min, tzinfo=profile_tz(profile))


def local_days(profile, since=None, until=None):
    """The distinct days with a watch, in the profile's time zone, in the
    half-open range of dates [since, until) (everything when no range).
    Deduplicated by the database: years of plays are a few thousand days."""
    events = WatchEvent.objects.filter(profile=profile)
    if since is not None:
        events = events.filter(watched_at__gte=_dt(profile, since))
    if until is not None:
        events = events.filter(watched_at__lt=_dt(profile, until))
    days = events.order_by().annotate(day=TruncDate("watched_at", tzinfo=profile_tz(profile)))
    return sorted(days.values_list("day", flat=True).distinct())


@dataclass(frozen=True)
class Run:
    days: int = 0
    start: date | None = None
    end: date | None = None


def longest_run(days):
    """The most days in a row among a set of dates, and where it was (the
    earliest of equally long runs)."""
    days = sorted(set(days))
    best = Run()
    start = None
    for i, d in enumerate(days):
        if i == 0 or (d - days[i - 1]).days != 1:
            start = d
        length = (d - start).days + 1
        if length > best.days:
            best = Run(length, start, d)
    return best


@dataclass(frozen=True)
class LevelChange:
    start: int | None  # None: not known (tiers without a date could be from before)
    end: int
    end_name: str
    new_rank: str  # the rank reached in the period, "" when it stayed the same or the start isn't known

    @property
    def moved(self):
        return self.start is not None and self.end > self.start


def _tiers(profile):
    return list(ProfileBadgeTier.objects.filter(profile=profile).values_list("pk", "xp", "earned_at"))


def level_change(profile, since=None, until=None, tiers=None):
    """The level at the start and the end of [since, until), from the XP of
    the tiers earned by then. No range: the current level only.

    A tier without a date was added quietly (the first count, an import),
    and rows are only ever added, so its place among the dated tiers tells
    when it came: before a moment if a later row is dated before it, after
    it if an earlier row is dated at or after it. Otherwise the level at
    that moment can't be told."""
    tiers = _tiers(profile) if tiers is None else tiers
    total = sum(xp for _pk, xp, _at in tiers)
    if since is None:
        info = badges.level_info(total)
        return LevelChange(None, info.level, info.name, "")
    dated = [(pk, at) for pk, _xp, at in tiers if at is not None]

    def xp_before(moment):
        """XP earned before `moment`, or None when it can't be told."""
        xp = 0
        for pk, value, at in tiers:
            if at is not None:
                before = at < moment
            elif any(d_pk > pk and d_at < moment for d_pk, d_at in dated):
                before = True
            elif any(d_pk < pk and d_at >= moment for d_pk, d_at in dated):
                before = False
            else:
                return None
            xp += value if before else 0
        return xp

    end_xp = xp_before(_dt(profile, until))
    end = badges.level_info(total if end_xp is None else end_xp)
    start_xp = xp_before(_dt(profile, since))
    if start_xp is None:
        return LevelChange(None, end.level, end.name, "")
    start = badges.level_info(start_xp)
    new_rank = badges.RANKS[end.rank - 1] if end.rank > start.rank else ""
    return LevelChange(start.level, end.level, end.name, new_rank)


def tiers_in(profile, since=None, until=None):
    """Badge tiers for a period. All time: every tier. A month or year: only
    the tiers with a date in it (one without a date says nothing about when)."""
    tiers = ProfileBadgeTier.objects.filter(profile=profile)
    if since is not None:
        tiers = tiers.filter(earned_at__gte=_dt(profile, since), earned_at__lt=_dt(profile, until))
    return tiers
