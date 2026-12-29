from django.core.management.base import BaseCommand
from django_celery_beat.models import PeriodicTask

from tracker import scheduling
from tracker.models import ExternalAccount


class Command(BaseCommand):
    help = (
        "Idempotently ensures every connected Trakt/Simkl account has a "
        "PeriodicTask matching its configured sync schedule, plus the single "
        "nightly release-schedule sync task (run by the scheduler service on "
        "start). Superseded the old single daily-external-sync job that fired "
        "for every account at once - each account gets its own schedule now "
        "(see tracker/scheduling.py)."
    )

    def handle(self, *args, **options):
        # Old blanket job from before per-account scheduling existed -
        # remove it so an upgraded install doesn't double-sync (once via
        # this and once via each account's own new PeriodicTask).
        removed, _ = PeriodicTask.objects.filter(name="daily-external-sync").delete()
        if removed:
            self.stdout.write("Removed the old blanket daily-external-sync periodic task.")

        count = 0
        for account in ExternalAccount.objects.all():
            scheduling.ensure_periodic_task(account)
            count += 1
        self.stdout.write(self.style.SUCCESS(f"Confirmed sync schedules for {count} connected account(s)."))

        scheduling.ensure_release_sync_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly release-schedule sync task."))

        scheduling.ensure_release_notifications_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly release-notifications task."))

        scheduling.ensure_update_check_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly update-check task."))

        scheduling.ensure_log_retention_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly log-retention task."))

        scheduling.ensure_content_warnings_cleanup_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the daily content-warnings cleanup task."))

        scheduling.ensure_mdblist_refresh_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the hourly MDBList ratings-refresh task."))

        scheduling.ensure_fanart_refresh_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the daily Fanart.tv artwork-refresh task."))

        scheduling.ensure_watchlist_stale_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly watchlist time-capsule task."))

        scheduling.ensure_anilist_times_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly AniList air-times task."))

        scheduling.ensure_streaming_check_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly streaming-availability task."))

        scheduling.ensure_wrapped_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the daily Wrapped recap task."))

        scheduling.ensure_reclassify_anime_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly anime-reclassification task."))

        scheduling.ensure_import_cleanup_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly Import Review cleanup task."))

        scheduling.ensure_backup_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the hourly scheduled-backups task."))

        scheduling.ensure_wetrakr_resume_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the WeTrakr paused-import resume task."))

        scheduling.ensure_title_details_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly title-details task."))

        scheduling.ensure_tmdb_copies_task()
        self.stdout.write(self.style.SUCCESS("Confirmed the nightly TMDB copies task."))
        # 0.214.0: after an update, start filling in title details right away
        # (it carries on in batches; a broker that isn't up yet just means it
        # starts with the nightly run instead).
        try:
            from tracker.tasks import fill_title_details

            fill_title_details.apply_async(countdown=60, retry=False)
            self.stdout.write(self.style.SUCCESS("Queued the title-details fill."))
        except Exception as exc:
            self.stdout.write(f"Could not queue the title-details fill now ({exc}); the nightly run will.")
