"""Creates/updates the django-celery-beat PeriodicTask backing a connected
account's configured sync schedule. Called both when the schedule is saved
from Settings (immediate effect) and by bootstrap_periodic_tasks on every
scheduler boot (reconciles anything that drifted, and backfills accounts
connected before this feature existed)."""

from django_celery_beat.models import CrontabSchedule, PeriodicTask

from .models import ExternalAccount

_TASK_NAME = {
    ExternalAccount.Provider.TRAKT: "tracker.tasks.sync_trakt_history",
    ExternalAccount.Provider.SIMKL: "tracker.tasks.sync_simkl_history",
    ExternalAccount.Provider.NUVIO: "tracker.tasks.sync_nuvio_history",
    ExternalAccount.Provider.WETRAKR: "tracker.tasks.sync_wetrakr_history",
    ExternalAccount.Provider.TMDB: "tracker.tasks.sync_tmdb_lists",
    ExternalAccount.Provider.MAL: "tracker.tasks.sync_mal_history",
    ExternalAccount.Provider.ANILIST: "tracker.tasks.sync_anilist_history",
    ExternalAccount.Provider.KITSU: "tracker.tasks.sync_kitsu_history",
}


def sync_periodic_task_name(account):
    return f"sync-{account.provider}-{account.id}"


def ensure_periodic_task(account):
    """(Re)creates the PeriodicTask matching account's sync_interval_days/
    sync_hour/sync_minute - see the field comments on ExternalAccount for
    the day_of_month=*/N approximation this relies on."""
    every_minutes = getattr(account, "sync_every_minutes", 0)
    if every_minutes:
        # Sub-daily (Nuvio only): every 30 minutes, or hourly on the hour.
        minute = "*/30" if every_minutes < 60 else "0"
        hour, day_of_month = "*", "*"
    else:
        minute, hour = str(account.sync_minute), str(account.sync_hour)
        day_of_month = "*" if account.sync_interval_days <= 1 else f"*/{account.sync_interval_days}"
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=minute,
        hour=hour,
        day_of_week="*",
        day_of_month=day_of_month,
        month_of_year="*",
    )
    PeriodicTask.objects.update_or_create(
        name=sync_periodic_task_name(account),
        defaults={
            "crontab": schedule,
            "task": _TASK_NAME[account.provider],
            "args": f"[{account.profile_id}]",
            # Only a connection that reads from or sends to the service has
            # a daily sync to run (sync_direction).
            "enabled": account.sync_direction in ("pull", "both", "push"),
        },
    )


def remove_periodic_task(account):
    PeriodicTask.objects.filter(name=sync_periodic_task_name(account)).delete()


RELEASE_SYNC_TASK_NAME = "sync-release-schedules"
RELEASE_NOTIFICATIONS_TASK_NAME = "generate-release-notifications"
UPDATE_CHECK_TASK_NAME = "check-for-new-version"
LOG_RETENTION_TASK_NAME = "prune-old-logs"
MDBLIST_REFRESH_TASK_NAME = "queue-due-mdblist-refreshes"
FANART_REFRESH_TASK_NAME = "queue-due-fanart-refreshes"
TITLE_DETAILS_TASK_NAME = "nightly-title-details"
WATCHLIST_STALE_TASK_NAME = "generate-watchlist-stale-notifications"
STREAMING_CHECK_TASK_NAME = "check-streaming-availability"
ANILIST_TIMES_TASK_NAME = "apply-anilist-air-times"
WRAPPED_TASK_NAME = "generate-wrapped-recaps"
RECLASSIFY_ANIME_TASK_NAME = "reclassify-anime-titles"
IMPORT_CLEANUP_TASK_NAME = "expire-import-sessions"
BACKUP_TASK_NAME = "run-due-backups"
WETRAKR_RESUME_TASK_NAME = "resume-paused-wetrakr-imports"
CONTENT_WARNINGS_CLEANUP_TASK_NAME = "clean-up-content-warnings"


def ensure_release_sync_task(hour=3, minute=0):
    """(Re)creates the single, non-per-account PeriodicTask that refreshes
    ReleaseSchedule from TMDB - unlike ensure_periodic_task above, this
    isn't tied to a connected ExternalAccount, so there's exactly one of
    these instance-wide rather than one per account."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=RELEASE_SYNC_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.sync_release_schedules",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_release_notifications_task(hour=3, minute=30):
    """(Re)creates the nightly PeriodicTask that turns near-term
    ReleaseSchedule rows into Notification rows - 30 minutes after
    ensure_release_sync_task's own default, so a title's release schedule
    is already refreshed by the time this scans it."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=RELEASE_NOTIFICATIONS_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.generate_release_notifications",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_update_check_task(hour=3, minute=45):
    """(Re)creates the nightly PeriodicTask that checks for a newer Spool
    release (see tracker/update_check.py) - instance-wide, not tied to
    any account, same as the two release-schedule tasks above."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=UPDATE_CHECK_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.check_for_new_version",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_log_retention_task(hour=4, minute=15):
    """(Re)creates the nightly PeriodicTask that prunes SyncLog/DataLog
    rows past InstanceConfig.log_retention_days (see tasks.prune_old_logs)
    - unconditionally scheduled, same as the other instance-wide nightly
    tasks above, regardless of whether retention is actually configured;
    the task itself is a no-op on a night nothing needs pruning."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=LOG_RETENTION_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.prune_old_logs",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_content_warnings_cleanup_task(hour=4, minute=25):
    """(Re)creates the daily PeriodicTask that deletes DoesTheDogDie copies
    older than 30 days (tasks.cleanup_content_warnings). It never sends a
    request - their data is only ever asked for when a person clicks."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=CONTENT_WARNINGS_CLEANUP_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.cleanup_content_warnings",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_watchlist_stale_task(hour=4, minute=0):
    """(Re)creates the nightly PeriodicTask that nudges profiles about
    long-parked Watchlist items - instance-wide, same shape as the other
    nightly notification-generating tasks above."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=WATCHLIST_STALE_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.generate_watchlist_stale_notifications",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_anilist_times_task(hour=3, minute=25):
    """(Re)creates the nightly PeriodicTask that adds AniList's exact air
    times to anime releases (tasks.apply_anilist_air_times) - late in the
    30-minute gap after the 03:00 release sync (whose fanned-out per-title
    tasks write TMDB's dates back) and before the 03:30 release
    notifications."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=ANILIST_TIMES_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.apply_anilist_air_times",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_streaming_check_task(hour=4, minute=40):
    """(Re)creates the nightly PeriodicTask behind "X is now on Netflix"
    (tasks.check_streaming_availability, streaming_alerts.py)."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=STREAMING_CHECK_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.check_streaming_availability",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_wrapped_task(hour="*", minute=0):
    """(Re)creates the PeriodicTask that makes any monthly/yearly Wrapped
    recap that has come due (tasks.generate_wrapped_recaps). Hourly since
    0.219.0: recaps come at 09:00 in each profile's own time zone."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=WRAPPED_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.generate_wrapped_recaps",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_reclassify_anime_task(hour=4, minute=30):
    """(Re)creates the nightly PeriodicTask that promotes any TV title
    that's actually anime to MediaType.ANIME (see tasks.reclassify_anime_titles
    and the management command it wraps) - instance-wide, same shape as
    the other nightly instance-wide tasks above. 30 minutes after
    ensure_log_retention_task's own default, no particular ordering
    dependency between the two - just spread out so a night with several
    of these nightly jobs doesn't fire them all in the same minute."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=RECLASSIFY_ANIME_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.reclassify_anime_titles",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_fanart_refresh_task(hour=3, minute=15):
    """(Re)creates the daily PeriodicTask that queues only the
    TitleFanartCache rows whose next_refresh_at has passed (see
    tasks.queue_due_fanart_refreshes) - daily rather than hourly like
    ensure_mdblist_refresh_task below, since FANART_REFRESH_DAYS (30 days
    by default) is measured in weeks, not days, so an hourly sweep would
    be needless churn for artwork that's near-static once uploaded."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=FANART_REFRESH_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.queue_due_fanart_refreshes",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_mdblist_refresh_task():
    """(Re)creates the hourly PeriodicTask that queues only the
    TitleRatingsCache rows whose next_refresh_at has passed (see
    tasks.queue_due_mdblist_refreshes) - hourly rather than nightly like
    the other instance-wide tasks above, since the shortest refresh tier
    (upcoming/newly-released titles) is measured in a couple of days, not
    weeks, so a once-a-day sweep would be too coarse to hit those on time."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute="0", hour="*", day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=MDBLIST_REFRESH_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.queue_due_mdblist_refreshes",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_import_cleanup_task(hour=4, minute=45):
    """(Re)creates the nightly PeriodicTask that expires stale Import
    Review sessions (see tasks.expire_import_sessions) - instance-wide,
    same shape as the other nightly instance-wide tasks above. 15 minutes
    after ensure_reclassify_anime_task's own default, no particular
    ordering dependency - just spread out so a night with several of
    these nightly jobs doesn't fire them all in the same minute."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=IMPORT_CLEANUP_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.expire_import_sessions",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_wetrakr_resume_task(hour=0, minute=5):
    """(Re)creates the PeriodicTask that re-dispatches any WeTrakr Import
    Review session left PAUSED by the daily quota (tasks.
    resume_paused_wetrakr_imports). Unlike every other nightly task above
    (spread across 3:00-4:45 UTC just to avoid collisions with each
    other - their exact minute doesn't otherwise matter), this one's
    timing is deliberately tied to something real: WeTrakr's quota resets
    exactly at UTC midnight, so 00:05 gives the reset a few minutes of
    margin rather than racing it, instead of landing in the unrelated
    3:00-4:45 maintenance block."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=WETRAKR_RESUME_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.resume_paused_wetrakr_imports",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_backup_task(minute=20):
    """(Re)creates the hourly PeriodicTask that runs whichever profiles'
    scheduled backups are due (tasks.run_due_backups) - hourly rather
    than one PeriodicTask per destination, so changing a destination's
    frequency in Settings never needs a beat schedule rewrite."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour="*", day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=BACKUP_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.run_due_backups",
            "args": "[]",
            "enabled": True,
        },
    )


TMDB_COPIES_TASK_NAME = "nightly-tmdb-copies"


def ensure_tmdb_copies_task(hour=4, minute=10):
    """(Re)creates the nightly PeriodicTask for titles TMDB removes (0.215.0,
    tmdb_copies.py) - after the 03:00 release sync, so the airing shows'
    copies are made from the answers it just loaded."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=TMDB_COPIES_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.tmdb_copies_nightly",
            "args": "[]",
            "enabled": True,
        },
    )


def ensure_title_details_task(hour=2, minute=40):
    """(Re)creates the nightly PeriodicTask that fills in missing title
    details (0.214.0, title_details.py) - it carries on in batches by itself
    until nothing is left, so one start a night is enough."""
    schedule, _ = CrontabSchedule.objects.get_or_create(
        minute=str(minute), hour=str(hour), day_of_week="*", day_of_month="*", month_of_year="*"
    )
    PeriodicTask.objects.update_or_create(
        name=TITLE_DETAILS_TASK_NAME,
        defaults={
            "crontab": schedule,
            "task": "tracker.tasks.fill_title_details",
            "args": "[]",
            "enabled": True,
        },
    )

