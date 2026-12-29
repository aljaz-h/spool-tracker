from django.apps import AppConfig


def _mark_badges_stale_on_history_change(sender, instance, **kwargs):
    # Module-level for the same weak-reference reason as the receiver below.
    # Cheap on purpose (one UPDATE, a no-op once flagged): the recount itself
    # happens on the next page that needs a level - see tracker/badges.py.
    from .badges import mark_stale

    profile_id = getattr(instance, "profile_id", None) or getattr(instance, "from_profile_id", None)
    if profile_id:
        mark_stale(profile_id)


def _invalidate_stats_cache_on_watchevent_change(sender, instance, **kwargs):
    # Module-level, not a closure inside ready() below - Signal.connect()
    # keeps only a *weak* reference to its receiver by default, so a
    # locally-defined function with nothing else holding a strong
    # reference to it gets garbage-collected almost immediately after
    # ready() returns, silently dropping the connection (confirmed live:
    # post_save._live_receivers(WatchEvent) came back empty even though
    # connect() itself never raised). A module-level function stays alive
    # for as long as the module does, same as every other Django signal
    # receiver in the wild that isn't a bound method.
    from .selectors import invalidate_profile_stats_cache

    invalidate_profile_stats_cache(instance.profile_id)


def _ensure_watchlist_on_profile_create(sender, instance, created, raw=False, **kwargs):
    # Every profile gets its auto-managed Watchlist the moment it exists
    # (see tracker/watchlists.py) - module-level for the same weak-
    # reference reason as the receiver above. raw=True is a fixture load;
    # the fixture brings its own lists.
    if created and not raw:
        from .watchlists import ensure_watchlist

        ensure_watchlist(instance)


class TrackerConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'tracker'

    def ready(self):
        # Invalidates the Dashboard/Stats computed-data cache (see
        # selectors._cache_get_or_set/invalidate_profile_stats_cache)
        # whenever a profile's watch history actually changes. Every
        # production WatchEvent write goes through .objects.create() or a
        # queryset .delete() - both fire post_save/post_delete once a
        # receiver is connected (Django disables the fast-delete SQL-only
        # path automatically whenever a receiver exists), so this one
        # signal covers every real call site (mark/unmark watched, bulk
        # season/show catch-up, History deletes, CSV import, Trakt/Simkl/
        # Nuvio/webhook sync) without needing to touch any of them.
        from django.db.models.signals import post_delete, post_save

        from .models import WatchEvent

        post_save.connect(
            _invalidate_stats_cache_on_watchevent_change,
            sender=WatchEvent,
            dispatch_uid="watchevent_stats_cache_invalidate_save",
        )
        post_delete.connect(
            _invalidate_stats_cache_on_watchevent_change,
            sender=WatchEvent,
            dispatch_uid="watchevent_stats_cache_invalidate_delete",
        )

        # Keys and tokens in stored error messages (a failed request's URL)
        # are hidden before they are saved (tracker/redact.py).
        from django.db.models.signals import pre_save

        from . import models as tracker_models
        from .redact import STORED_ERROR_FIELDS, redact_stored_fields

        for model_name in STORED_ERROR_FIELDS:
            pre_save.connect(
                redact_stored_fields,
                sender=getattr(tracker_models, model_name),
                dispatch_uid=f"redact_secrets_{model_name}",
            )

        from .models import Recommendation, WatchProgress

        for model in (WatchEvent, WatchProgress, Recommendation):
            for signal, name in ((post_save, "save"), (post_delete, "delete")):
                signal.connect(
                    _mark_badges_stale_on_history_change,
                    sender=model,
                    dispatch_uid=f"badges_stale_{model.__name__}_{name}",
                )

        from .models import Profile

        post_save.connect(
            _ensure_watchlist_on_profile_create,
            sender=Profile,
            dispatch_uid="profile_ensure_watchlist",
        )

        # Every ImportSession status/progress change is mirrored into the
        # admin Logs and the user's notification bell (transfer_tracking.py).
        from .models import ImportSession
        from .transfer_tracking import on_import_session_saved

        post_save.connect(
            on_import_session_saved,
            sender=ImportSession,
            dispatch_uid="import_session_transfer_tracking",
        )

        # A newly-created Notification (not import_status/backup_status -
        # see notifications.on_notification_saved's own docstring) also
        # goes out through Apprise (tracker/push.py) for any profile
        # that's configured it.
        from .models import Notification
        from .notifications import on_notification_saved

        post_save.connect(
            on_notification_saved,
            sender=Notification,
            dispatch_uid="notification_push_dispatch",
        )

        # An export's ZIP holds a person's history: whenever its job goes (a
        # deleted profile cascades too), the file goes with it.
        from .models import ExportJob

        post_delete.connect(on_export_job_deleted, sender=ExportJob, dispatch_uid="export_job_file_cleanup")

        # Saved secrets (tracker/secret_keys.py): values under OLD_SECRET_KEY
        # are re-encrypted right after `migrate`, before gunicorn, the worker
        # and the scheduler start; the owner's banner is recounted when a row
        # holding one is deleted (setters clear it themselves).
        from django.db.models.signals import post_migrate

        from . import secret_keys

        post_migrate.connect(secret_keys.on_post_migrate, sender=self, dispatch_uid="secret_keys_reencrypt")
        for model_name in {model_name for model_name, _field in secret_keys.FIELDS}:
            model = getattr(tracker_models, model_name)
            post_delete.connect(secret_keys.invalidate_status, sender=model, dispatch_uid=f"secret_keys_status_{model_name}")


def on_export_job_deleted(sender, instance, **kwargs):
    """Module-level, not a closure: a signal receiver is weakly referenced."""
    from .exports import remove_job_file

    remove_job_file(instance)
