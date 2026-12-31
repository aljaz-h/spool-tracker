"""New season announced: "Season 3 of Severance is announced" / "... starts Mar 4".

Runs inside the nightly release sync (release_sync.sync_title_releases) on the
TMDB details that sync already fetched - no extra request. Title.known_season
remembers the highest season number seen (specials never count). The first
time a title is seen it is only recorded, so the first night after the update,
and a show added later, send nothing.

Who hears about it: everyone who watched at least one of its episodes and has
not dropped it. Once per season and person (Notification.data["season"]).

When the season's first episode lands inside the window the normal release
reminders cover (a day ago to three days ahead - notifications.NEW_RELEASE_WINDOW
and UPCOMING_RELEASE_WINDOW), this stays quiet: the "Coming ..." or "Now
available" reminder that same night says it already.
"""

import datetime

from django.utils import timezone

from .models import Notification, Profile, WatchEvent, WatchProgress
from .notifications import NEW_RELEASE_WINDOW, UPCOMING_RELEASE_WINDOW, notify


def _season_numbers(details):
    numbers = []
    for entry in details.get("seasons") or []:
        try:
            number = int(entry[0])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if number > 0:
            numbers.append(number)
    return numbers


def _air_date(details, season):
    dates = details.get("season_air_dates") or {}
    raw = dates.get(season) or dates.get(str(season))
    if not raw:
        return None
    try:
        return datetime.date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _recipients(title):
    dropped = WatchProgress.objects.filter(
        title=title, status__in=[WatchProgress.Status.DROPPED, WatchProgress.Status.ON_HOLD]
    ).values("profile_id")
    return Profile.objects.filter(
        id__in=WatchEvent.objects.filter(title=title, episode__isnull=False).values("profile_id")
    ).exclude(id__in=dropped)


def message_for(title, season, air_date, today):
    if air_date and air_date >= today:
        return f"Season {season} of {title.name} starts {air_date.strftime('%b')} {air_date.day}"[:255]
    if air_date:
        return f"Season {season} of {title.name} is out"[:255]
    return f"Season {season} of {title.name} is announced"[:255]


def check(title, details, now=None):
    """Compares TMDB's highest season with the one we knew, records the new
    one and notifies. Returns how many notifications were made."""
    numbers = _season_numbers(details)
    if not numbers:
        return 0
    highest = max(numbers)
    known = title.known_season
    if known is not None and highest <= known:
        return 0
    title.known_season = highest
    title.save(update_fields=["known_season"])
    if known is None:
        return 0  # first look: record only

    now = now or timezone.now()
    today = timezone.localdate(now)
    air_date = _air_date(details, highest)
    if air_date is not None:
        starts = timezone.make_aware(datetime.datetime.combine(air_date, datetime.time()))
        if now - NEW_RELEASE_WINDOW <= starts <= now + UPCOMING_RELEASE_WINDOW:
            return 0  # the release reminder covers it tonight
    message = message_for(title, highest, air_date, today)
    made = 0
    for profile in _recipients(title):
        already = Notification.objects.filter(
            profile=profile, kind=Notification.Kind.NEW_SEASON, title=title, data__season=highest
        ).exists()
        if already:
            continue
        _note, created = notify(
            profile, Notification.Kind.NEW_SEASON, title=title, message=message, data={"season": highest}
        )
        made += bool(created)
    return made
