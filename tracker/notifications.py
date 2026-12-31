"""In-app notification generation - every Notification row a profile
sees in the header bell starts here (or in transfer_tracking.py/
recommendations.py/tasks.check_for_new_version for the kinds this module
doesn't itself create). tracker/tasks.py's generate_release_notifications
periodic task drives the two release-based kinds, and its own
generate_watchlist_stale_notifications task drives the watchlist-nudge
kind; _run_sync's failure path calls notify_sync_failure directly
(event-driven, no periodic scan needed). Kept out of tracker/tasks.py
itself for the same reason completion.py and
rewatches.py are their own modules - the "who's eligible + what does this
dedupe on" logic is substantial enough to want its own tests without
Celery task machinery in the way.

on_notification_saved (bottom of this file) is this module's other job:
tracker/apps.py's post_save signal receiver, mirroring a subset of
Notification rows out through tracker/push.py's Apprise delivery -
in-app-only no longer tells the whole story, see that function's own
docstring for exactly which kinds and why.
"""

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from . import notification_prefs, push, selectors
from .models import Notification, Profile, ReleaseSchedule, SyncLog, WatchEvent, WatchListItem, WatchProgress

# How close to "now" a release has to be to notify on it at all - a
# release more than a day past is stale news, one more than three days
# out isn't a reminder yet. sync_release_schedules runs nightly, so a
# release entering either window is caught well before it expires out
# the other side.
NEW_RELEASE_WINDOW = timedelta(days=1)
UPCOMING_RELEASE_WINDOW = timedelta(days=3)


def notify(profile, kind, lookup=None, **fields):
    """The one way to create a Notification: honours the profile's
    Settings -> Notifications choice for this kind. Returns
    (notification, created); (None, False) when both channels are off.

    Push-only profiles still get a row - release kinds dedupe on it, and
    the push task reads its message - but flagged in_app=False and born
    read, so it never reaches the bell or the unread count. lookup: when
    given, get_or_create on it (plus profile/kind) instead of create, with
    fields as the defaults."""
    in_app, wants_push = notification_prefs.channels(profile, kind)
    if not (in_app or wants_push):
        return None, False
    fields = {**fields, "in_app": in_app}
    if not in_app:
        fields["read"] = True
    if lookup is None:
        return Notification.objects.create(profile=profile, kind=kind, **fields), True
    return Notification.objects.get_or_create(profile=profile, kind=kind, **lookup, defaults=fields)


def push_wanted(profile, kind):
    """Push is set up for this profile and they want this kind pushed."""
    if not profile.push_notifications_enabled or not profile.get_push_notification_urls().strip():
        return False
    return notification_prefs.channels(profile, kind)[1]


def web_push_wanted(profile, kind):
    """The profile has at least one browser/app subscribed (Settings >
    Notifications > This device) and wants this kind pushed. Independent of
    Apprise: either channel alone is enough."""
    return notification_prefs.channels(profile, kind)[1] and profile.push_subscriptions.exists()


def dispatch_push(notification):
    """Queues the push delivery (Apprise and/or browser) for a notification
    whose final text is already saved - the explicit call for the kinds the
    post_save receiver skips (see push.PUSH_ELIGIBLE_KINDS)."""
    if not (
        push_wanted(notification.profile, notification.kind)
        or web_push_wanted(notification.profile, notification.kind)
    ):
        return
    from . import tasks

    tasks.send_push_notification.delay(notification.id)


def _profiles_watching(title):
    """Actively watching - has WatchProgress or any watch history for this
    title. Deliberately narrower than "tracking" (see below): a title
    merely sitting on a watchlist isn't something you're watching yet, so
    it shouldn't trigger a "new episode" alert."""
    # Two IN-subqueries rather than LEFT JOINs to both tables: joining
    # progress x history multiplies the rows per profile and needed a
    # DISTINCT on top (hundreds of ms on a big history table).
    return Profile.objects.filter(
        Q(id__in=WatchProgress.objects.filter(title=title).values("profile_id"))
        | Q(id__in=WatchEvent.objects.filter(title=title).values("profile_id"))
    ).exclude(id__in=_profiles_on_hold(title))


def _profiles_on_hold(title):
    """SPL-60: whoever put this show On hold gets no new-episode alerts for
    it until they resume it."""
    return WatchProgress.objects.filter(title=title, status=WatchProgress.Status.ON_HOLD).values("profile_id")


def _profiles_tracking(title):
    """Watching (see _profiles_watching) plus anyone with this title on a
    watchlist visible to them - their own list, or literally every
    profile on the instance if it's on any *shared* list, matching
    selectors.calendar_releases()'s own "shared means everyone's
    calendar" semantics, just inverted (per-title, not per-profile)."""
    eligible_ids = set(_profiles_watching(title).values_list("id", flat=True))
    eligible_ids |= set(
        WatchListItem.objects.filter(title=title, watchlist__is_shared=False).values_list(
            "watchlist__profile_id", flat=True
        )
    )
    if WatchListItem.objects.filter(title=title, watchlist__is_shared=True).exists():
        eligible_ids |= set(Profile.objects.values_list("id", flat=True))
    return Profile.objects.filter(id__in=eligible_ids).exclude(id__in=_profiles_on_hold(title))


def _release_label(title, episodes, release_type):
    """Human label for one title's release-day batch (see
    generate_release_notifications - episodes is every episode landing
    for this title on this calendar day, not just one row). A lone
    season-opener still says "Season N premiere"; 2+ episodes releasing
    together (a full-season or multi-episode drop) instead get the same
    episode-range caption as the dashboard's own Up Next card
    (selectors.episode_range_caption) - "premiere" would undersell the
    other episodes dropping alongside it in the same notification."""
    if release_type == ReleaseSchedule.ReleaseType.MOVIE_RELEASE or not episodes:
        return title.name
    if len(episodes) > 1:
        return f"{title.name}: {selectors.episode_range_caption(episodes)}"
    episode = episodes[0]
    if release_type == ReleaseSchedule.ReleaseType.SEASON_PREMIERE:
        return f"{title.name}: Season {episode.season} premiere"
    return f"{title.name}: S{episode.season}E{episode.episode}"


def generate_release_notifications(now=None, labels_out=None):
    """Scans ReleaseSchedule for anything landing in either window and
    creates the matching Notification per eligible profile with that
    source enabled.

    Multiple episodes of the same title landing on the same calendar day
    (a full-season or multi-episode drop) are collapsed into a single
    notification per profile instead of one per episode - matches
    selectors.up_next()'s own same-day grouping, for the same reason: a
    profile watching a show that drops 8 episodes at once shouldn't get
    8 separate "now available" notifications (plus a 9th for the
    season-premiere row) cluttering their bell. Grouped on
    (title, calendar day, new-vs-upcoming release_date <= now) - a
    release_date's own new/upcoming split can't itself change mid-group
    since every row in a group shares the same release_date, but keeping
    it in the key rather than assumed is what lets a title with both an
    already-aired batch and a separately-dated upcoming one in the same
    window still land in two notifications, matching what would have
    happened one release at a time before this was grouped.

    get_or_create on (profile, kind, release_schedule) is what makes
    this idempotent across nightly reruns - each group only ever ties
    its Notification rows to one anchor ReleaseSchedule row (the
    lowest-numbered episode in the group, stable across reruns since
    sync_title_releases only ever updates existing rows in place, never
    replaces them), so the other rows in the group are never checked or
    used as a Notification FK on their own - a later run can't
    "rediscover" them as unnotified and fire one-off notifications for
    them individually.

    Returns the count of newly created rows. labels_out (optional list) -
    same contract as trakt.py/simkl.py/csv_import.py's own labels_out
    param: append a human-readable label for each notification actually
    created, so tasks.generate_release_notifications can log what fired
    to DataLog - skipped entirely (None default) when the caller doesn't
    need it, same as every other labels_out caller."""
    now = now or timezone.now()
    created = 0
    releases = (
        ReleaseSchedule.objects.filter(
            release_date__gte=now - NEW_RELEASE_WINDOW, release_date__lte=now + UPCOMING_RELEASE_WINDOW
        )
        .exclude(release_type=ReleaseSchedule.ReleaseType.DIGITAL_RELEASE)
        .select_related("title", "episode")
    )

    groups = {}
    for release in releases:
        is_new = release.release_date <= now
        key = (release.title_id, timezone.localtime(release.release_date).date(), is_new)
        groups.setdefault(key, {"title": release.title, "is_new": is_new, "releases": []})
        groups[key]["releases"].append(release)

    for group in groups.values():
        title = group["title"]
        releases_in_group = sorted(group["releases"], key=lambda r: r.episode.episode if r.episode else 0)
        anchor = releases_in_group[0]
        episodes = [r.episode for r in releases_in_group if r.episode]
        label = _release_label(title, episodes, anchor.release_type)

        if group["is_new"]:
            profiles = _profiles_watching(title)
            message = f"Now available: {label}"
            kind = Notification.Kind.NEW_RELEASE
        else:
            # Portable day-of-month formatting - strftime's no-leading-zero
            # flag is spelled differently on Windows (%#d) than everywhere
            # else (%-d), so this composes it by hand instead.
            local_date = timezone.localtime(anchor.release_date)
            when = f"{local_date.strftime('%b')} {local_date.day}"
            profiles = _profiles_tracking(title)
            message = f"Coming {when}: {label}"
            kind = Notification.Kind.UPCOMING_RELEASE

        for profile in profiles:
            _, made = notify(
                profile, kind, lookup={"release_schedule": anchor}, title=title, message=message
            )
            created += made
            if made and labels_out is not None:
                labels_out.append(f"{label} ({profile.display_name})")
    return created


def generate_digital_release_notifications(now=None, labels_out=None):
    """Movies that just became available at home (a DIGITAL_RELEASE row,
    written by release_sync from TMDB's type-4 date) -> one notification per
    profile that has the movie on a watchlist and hasn't watched it yet.
    Same one-day look-back and (profile, kind, release_schedule) dedupe as
    generate_release_notifications, so nightly reruns are idempotent. Off
    by default per profile (notification_prefs), so most runs create
    nothing. Returns the count of newly created rows; labels_out as there."""
    now = now or timezone.now()
    created = 0
    releases = ReleaseSchedule.objects.filter(
        release_type=ReleaseSchedule.ReleaseType.DIGITAL_RELEASE,
        release_date__gte=now - NEW_RELEASE_WINDOW,
        release_date__lte=now,
    ).select_related("title")
    for release in releases:
        title = release.title
        waiting = _profiles_tracking(title).exclude(watch_events__title=title)
        for profile in waiting:
            _, made = notify(
                profile,
                Notification.Kind.DIGITAL_RELEASE,
                lookup={"release_schedule": release},
                title=title,
                message=f"Now available digitally: {title.name}",
            )
            created += made
            if made and labels_out is not None:
                labels_out.append(f"{title.name} ({profile.display_name})")
    return created


# How long an item sits untouched on the default Watchlist before it's
# eligible for a "still interested?" nudge, and the minimum gap between
# repeat nudges for the same title - long enough that a genuinely-parked
# item doesn't get nagged every night once it clears the age bar, but
# short enough that a years-old item gets a nudge more than once.
WATCHLIST_STALE_AGE = timedelta(days=180)
WATCHLIST_STALE_COOLDOWN = timedelta(days=180)


def generate_watchlist_stale_notifications(now=None, labels_out=None):
    """Nightly beat job (see bootstrap_periodic_tasks.py) - scans every
    profile's default Watchlist (WatchList.is_watchlist=True) for items
    older than WATCHLIST_STALE_AGE and notifies their owner, skipping any
    title already nudged within WATCHLIST_STALE_COOLDOWN. No unique
    constraint to lean on here (unlike the release-based kinds, there's no
    per-notification FK to dedupe against - see the Notification.Kind
    docstring), so this checks directly with a created_at window instead.
    Watching a title removes it from the default Watchlist (see
    completion.py), so anything this finds is still genuinely unwatched.
    Returns the count of newly created rows. labels_out - see
    generate_release_notifications's own docstring for the contract."""
    now = now or timezone.now()
    cooldown_start = now - WATCHLIST_STALE_COOLDOWN
    created = 0
    items = WatchListItem.objects.filter(
        watchlist__is_watchlist=True, added_at__lte=now - WATCHLIST_STALE_AGE
    ).select_related("watchlist__profile", "title")
    for item in items:
        profile = item.watchlist.profile
        already_nudged = Notification.objects.filter(
            profile=profile,
            kind=Notification.Kind.WATCHLIST_STALE,
            title=item.title,
            created_at__gte=cooldown_start,
        ).exists()
        if already_nudged:
            continue
        days = (now - item.added_at).days
        note, _ = notify(
            profile,
            Notification.Kind.WATCHLIST_STALE,
            title=item.title,
            message=f'"{item.title.name}" has been on your watchlist for {days} days - still interested?',
        )
        if note is None:
            continue
        created += 1
        if labels_out is not None:
            labels_out.append(f"{item.title.name} ({profile.display_name})")
    return created


SYNC_FAILURES_BEFORE_ALERT = 3


def sync_failure_needs_alert(log):
    """True for exactly one failed run per outage: the one that makes it
    SYNC_FAILURES_BEFORE_ALERT failures in a row for this profile, service
    and direction. A one-off timeout or a short outage stays in Settings >
    Logs without pinging anyone, and a long one pings once, not on every
    scheduled run. Only finished runs count - a success ends the streak; a
    run that is paused or still going says nothing either way."""
    recent = list(
        SyncLog.objects.filter(
            profile_id=log.profile_id,
            provider=log.provider,
            direction=log.direction,
            status__in=[SyncLog.Status.SUCCESS, SyncLog.Status.FAILED],
        )
        .order_by("-started_at", "-id")
        .values_list("status", flat=True)[: SYNC_FAILURES_BEFORE_ALERT + 1]
    )
    streak = recent[:SYNC_FAILURES_BEFORE_ALERT]
    if len(streak) < SYNC_FAILURES_BEFORE_ALERT or any(s != SyncLog.Status.FAILED for s in streak):
        return False
    # One further back must not be a failure too, or this streak was already
    # reported.
    return len(recent) == SYNC_FAILURES_BEFORE_ALERT or recent[-1] == SyncLog.Status.SUCCESS


def notify_sync_failure(profile, provider, error_message, failures=None):
    """Called from tasks._run_sync's except block - event-driven, not
    part of the periodic scan above, since a failure is already a single
    concrete event with nothing to dedupe against. No-op (returns None)
    when the profile has this source turned off on both channels."""
    note, _ = notify(
        profile,
        Notification.Kind.SYNC_FAILED,
        message=f"{provider.title()} sync failed{f' {failures} times in a row' if failures else ''}: {error_message[:200]}",
    )
    return note


def on_notification_saved(sender, instance, created, raw=False, **kwargs):
    """tracker/apps.py's post_save receiver for Notification - dispatches
    tracker/push.py's Apprise delivery (via tasks.send_push_notification)
    for the subset of kinds that's actually a one-shot event (see
    push.PUSH_ELIGIBLE_KINDS's own docstring for exactly which, and why
    import_status/backup_status are deliberately excluded - both are
    rewritten in place via a queryset .update() for their useful
    finished/failed state, which never reaches this receiver at all,
    .update() doesn't fire post_save). created=True only - every
    in-scope kind is a single Notification.objects.create()/
    get_or_create() call, never updated afterward, so a later .save() on
    the same row (none of these kinds have one today, but if that ever
    changed) still wouldn't double-push. Module-level, not a closure -
    see apps.py's own comment on why that matters for a weakly-
    referenced signal receiver."""
    if not created or raw:
        return
    if instance.kind not in push.PUSH_ELIGIBLE_KINDS:
        return
    dispatch_push(instance)
