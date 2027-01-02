import os
import time
from collections.abc import Mapping
from datetime import date, timedelta
from datetime import timezone as dt_timezone
from io import StringIO
from types import SimpleNamespace

import requests
from celery import shared_task
from celery.utils.log import get_task_logger
from django.conf import settings as django_settings
from django.core.management import call_command
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from . import (
    backup,
    completion,
    csv_import,
    imdb_import,
    import_pipeline,
    instance_config,
    letterboxd_import,
    notifications,
    push,
    release_sync,
    selectors,
    sync_direction,
    tvtime_import,
    update_check,
    version,
    watching,
    web_push,
    wetrakr_pull,
    wetrakr_push,
    wetrakr_removed,
    wetrakr_progress,
    wetrakr_statuses,
)
from .integrations import animelist, fanart, mdblist, myanimelist, nuvio, simkl, tmdb, tmdb_account, trakt, tvmaze, wetrakr
from .models import (
    DataLog,
    ExternalAccount,
    IMPORTED_TITLES_LOG_CAP,
    ImportSession,
    InstanceConfig,
    Notification,
    NuvioConnection,
    Profile,
    PushRecord,
    SyncLog,
    Title,
    WatchEvent,
    WatchProgress,
    PreviewFanartCache,
    PreviewRatingsCache,
    TitleFanartCache,
    TitleRatingsCache,
)

logger = get_task_logger(__name__)


def _refresh_account_token(account, provider_module, client_id, client_secret):
    """Attempts one token refresh via the stored refresh_token, saving the
    new tokens on success. Returns False (does nothing) rather than
    raising when refresh isn't possible - no refresh_token stored, or no
    redirect_uri captured (accounts connected before that field existed,
    see models.py) - so the caller falls through to the original 401.

    WeTrakr's refresh sends only the refresh token, so it needs no
    redirect_uri: a device sign-in (SPL-63) has none. A WeTrakr refresh
    answered with 401 never works again, so it raises
    wetrakr.WeTrakrSignedOut, which asks the person to connect again."""
    is_wetrakr = account.provider == ExternalAccount.Provider.WETRAKR
    refresh_token = account.get_refresh_token()
    if not refresh_token or (not account.redirect_uri and not is_wetrakr):
        return False
    try:
        token_data = provider_module.refresh_access_token(
            refresh_token, client_id, client_secret, account.redirect_uri
        )
    except requests.HTTPError as e:
        if is_wetrakr and e.response is not None and e.response.status_code == 401:
            raise wetrakr.WeTrakrSignedOut(wetrakr.SIGNED_OUT_MESSAGE, response=e.response) from e
        raise
    expires_in = token_data.get("expires_in")
    account.set_access_token(token_data.get("access_token", ""))
    account.set_refresh_token(token_data.get("refresh_token") or refresh_token)
    account.token_expires_at = timezone.now() + timedelta(seconds=expires_in) if expires_in else None
    account.save(update_fields=["encrypted_access_token", "encrypted_refresh_token", "token_expires_at"])
    return True


def _signed_out_already_reported(log):
    """True when the run before this one (same person and service) already
    failed with the same "signed out" message."""
    previous = (
        SyncLog.objects.filter(profile_id=log.profile_id, provider=log.provider)
        .exclude(pk=log.pk)
        .exclude(status=SyncLog.Status.RUNNING)
        .order_by("-started_at", "-id")
        .first()
    )
    return bool(previous and previous.status == SyncLog.Status.FAILED and previous.error_message == log.error_message)


def _call_with_refresh(account, provider_module, client_id, client_secret, call):
    """Runs call() once; on a 401 (expired/revoked access token), refreshes
    the token and retries call() exactly once more. Any other error, or a
    401 that can't be refreshed away, propagates as-is."""
    try:
        return call()
    except requests.HTTPError as e:
        if e.response is None or e.response.status_code != 401:
            raise
        # A MyAnimeList login used without a server key: there is nothing to
        # renew it with, so the 401 stands.
        if not client_id and account.provider == ExternalAccount.Provider.MAL:
            raise
        if not _refresh_account_token(account, provider_module, client_id, client_secret):
            raise
        return call()


def _run_sync(profile, provider, fetch_and_upsert, direction="pull"):
    """Wraps a sync call with a SyncLog row - records when it ran,
    whether it succeeded/failed, and (imported_titles, capped at
    models.IMPORTED_TITLES_LOG_CAP) a sample of what was actually
    imported for the Logs tab's collapsible detail view. fetch_and_upsert
    returns (created_count, labels) - a plain int wouldn't tell this
    function what to log beyond the count, and a shared closure-mutated
    list would risk double-counting across _call_with_refresh's retry-
    on-401 (this way each attempt builds its own fresh list). Re-raises
    on failure after recording it, so the sync still shows up as failed
    in Celery's own tracking/logs too, not just silently swallowed."""
    log = SyncLog.objects.create(profile=profile, provider=provider, direction=direction)
    try:
        result = fetch_and_upsert()
        created, labels = result[0], result[1]
        # An optional third element is a note to keep with a successful run
        # (a send's "N rewatches not confirmed").
        note = result[2] if len(result) > 2 else ""
    except (wetrakr.WeTrakrQuotaError, nuvio.NuvioRateLimited) as e:
        # Not a failure - WeTrakr's daily quota was reached mid-sync (or
        # Nuvio asked for a break, 0.220.1: "Nuvio asked for a break, Spool
        # carries on later").
        # PAUSED instead of FAILED so Settings -> Logs doesn't alarm the
        # user over something that resolves itself automatically, and no
        # notify_sync_failure bell ping - a quiet background daily-sync
        # deferral shouldn't page anyone (see sync_wetrakr_history's own
        # docstring for why last_synced_at also isn't advanced for this
        # case). Still re-raised so the caller's own post-_run_sync code
        # (which would otherwise unconditionally advance last_synced_at)
        # doesn't run.
        log.status = SyncLog.Status.PAUSED
        log.error_message = str(e)[:500]
        log.finished_at = timezone.now()
        log.save(update_fields=["status", "error_message", "finished_at"])
        raise
    except Exception as e:
        log.status = SyncLog.Status.FAILED
        log.error_message = str(e)[:500]
        log.finished_at = timezone.now()
        log.save(update_fields=["status", "error_message", "finished_at"])
        if isinstance(e, wetrakr.WeTrakrSignedOut):
            # Never fixes itself: say so at once, but only once.
            if not _signed_out_already_reported(log):
                notifications.notify_sync_failure(profile, provider, log.error_message)
        elif notifications.sync_failure_needs_alert(log):
            notifications.notify_sync_failure(
                profile, provider, log.error_message, failures=notifications.SYNC_FAILURES_BEFORE_ALERT
            )
        raise
    log.status = SyncLog.Status.SUCCESS
    log.item_count = created
    log.imported_titles = labels[:IMPORTED_TITLES_LOG_CAP]
    log.finished_at = timezone.now()
    fields = ["status", "item_count", "imported_titles", "finished_at"]
    if note:
        log.error_message = note[:500]
        fields.append("error_message")
    log.save(update_fields=fields)
    if created:
        from . import badges

        badges.settle_imported_plays(profile)
    return created


@shared_task
def sync_trakt_history(profile_id):
    try:
        account = ExternalAccount.objects.select_related("profile").get(
            profile_id=profile_id, provider=ExternalAccount.Provider.TRAKT
        )
    except ExternalAccount.DoesNotExist:
        logger.info("sync_trakt_history: profile %s has no Trakt account connected", profile_id)
        return 0

    if not sync_direction.allows_pull(account):
        logger.info("sync_trakt_history: profile %s has Trakt set to %s - not reading from it", profile_id, account.sync_direction)
        return 0

    # Captured before the fetch, not after - so anything Trakt records
    # between now and this task finishing is still >= this value and gets
    # picked up by the *next* sync rather than falling in a gap.
    sync_start = timezone.now()

    if not instance_config.key_is_set("trakt"):
        # No Trakt key on this server: not a failure, so no SyncLog and no
        # notification. The next scheduled run works once a key is set.
        logger.info("sync_trakt_history: no Trakt key set on this server - skipped")
        return 0

    client_id, client_secret = instance_config.get_trakt_credentials()

    def fetch_and_upsert():
        labels = []
        items = trakt.fetch_history(account.get_access_token(), client_id, start_at=account.last_synced_at)
        created = trakt.upsert_history_items(account.profile, items, labels_out=labels)
        if account.import_lists:
            lists_data = trakt.fetch_lists(account.get_access_token(), client_id)
            created += trakt.upsert_lists(account.profile, lists_data, labels_out=labels)
        return created, labels

    def do_sync():
        return _call_with_refresh(account, trakt, client_id, client_secret, fetch_and_upsert)

    created = _run_sync(account.profile, ExternalAccount.Provider.TRAKT, do_sync)
    account.last_synced_at = sync_start
    account.save(update_fields=["last_synced_at"])
    logger.info("sync_trakt_history: profile %s, %d new watch events", profile_id, created)
    return created


@shared_task
def sync_simkl_history(profile_id):
    try:
        account = ExternalAccount.objects.select_related("profile").get(
            profile_id=profile_id, provider=ExternalAccount.Provider.SIMKL
        )
    except ExternalAccount.DoesNotExist:
        logger.info("sync_simkl_history: profile %s has no Simkl account connected", profile_id)
        return 0

    if not sync_direction.allows_pull(account):
        logger.info("sync_simkl_history: profile %s has Simkl set to %s - not reading from it", profile_id, account.sync_direction)
        return 0

    if not instance_config.key_is_set("simkl"):
        # No Simkl key on this server: not a failure, so no SyncLog and no
        # notification. The next scheduled run works once a key is set.
        logger.info("sync_simkl_history: no Simkl key set on this server - skipped")
        return 0

    client_id, client_secret = instance_config.get_simkl_credentials()

    def fetch_and_upsert():
        labels = []
        items = simkl.fetch_history(account.get_access_token(), client_id)
        created = simkl.upsert_history_items(account.profile, items, labels_out=labels)
        return created, labels

    def do_sync():
        return _call_with_refresh(account, simkl, client_id, client_secret, fetch_and_upsert)

    created = _run_sync(account.profile, ExternalAccount.Provider.SIMKL, do_sync)
    logger.info("sync_simkl_history: profile %s, %d new watch events", profile_id, created)
    return created


def _nuvio_go_ahead(connection, kind):
    """A fingerprint of the go-ahead a send ran under (0.220.1): the Nuvio
    account and profile, the direction and the confirmation. A send carried
    on later (after a break, or while the account was busy) is dropped when
    it no longer matches - switched off, reviewed again, signed in again."""
    import hashlib

    from . import nuvio_push

    if kind == "history":
        parts = (nuvio_push.identity(connection), connection.sync_direction, str(connection.push_confirmed_at or ""))
    else:
        parts = (nuvio_push.identity(connection), connection.sync_direction, str(connection.send_watchlist),
                 str(connection.watchlist_confirmed_at or ""))
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def _gentle_nuvio_job(task, connection, args, tries, run, go_ahead=None):
    """Runs one Nuvio job (0.220.1, see nuvio_jobs): skipped quietly during
    a break; tried again a little later while another job for the same Nuvio
    account runs; after a 429, a break and one carry-on with the same
    arguments, from where it stopped."""
    import time

    from . import nuvio_jobs

    later = {"go_ahead": go_ahead} if go_ahead is not None else {}
    until = nuvio_jobs.break_until(connection)
    if until:
        # No request during a break; the job runs once after it (a send
        # confirmed meanwhile isn't lost), never once per skipped run.
        wait = nuvio_jobs.hop(int(until - time.time()) + 5)
        if nuvio_jobs.carry_on_once(connection, task.name, wait, go_ahead):
            task.apply_async(args=args, kwargs=later, countdown=wait)
        logger.info("%s: profile %s - Nuvio asked for a break, carrying on later", task.name, connection.profile_id)
        return 0
    with nuvio_jobs.job(connection) as free:
        if not free:
            if tries < nuvio_jobs.BUSY_RETRIES:
                task.apply_async(args=args, kwargs={"tries": tries + 1, **later}, countdown=nuvio_jobs.BUSY_RETRY_SECONDS)
            else:
                logger.warning("%s: profile %s - another Nuvio job kept running, not run", task.name, connection.profile_id)
            return 0
        try:
            return run()
        except nuvio.NuvioRateLimited as e:
            nuvio_jobs.start_break(connection, e.retry_after)
            wait = nuvio_jobs.hop(e.retry_after + 5)
            if nuvio_jobs.carry_on_once(connection, task.name, wait, go_ahead):
                task.apply_async(args=args, kwargs=later, countdown=wait)
            logger.info("%s: profile %s - Nuvio asked for a break of %ss", task.name, connection.profile_id, e.retry_after)
            return 0


@shared_task
def sync_nuvio_history(profile_id, tries=0):
    """One Celery invocation per profile, same shape as sync_trakt_history/
    sync_simkl_history above - a task instance never iterates other
    profiles' NuvioConnections, so one profile's sync can't read or write
    another's rows. _run_sync already records/re-raises any failure onto
    this profile's own SyncLog row without affecting any other profile's
    already-independent task run."""
    try:
        connection = NuvioConnection.objects.select_related("profile").get(profile_id=profile_id)
    except NuvioConnection.DoesNotExist:
        logger.info("sync_nuvio_history: profile %s has no Nuvio connection", profile_id)
        return 0

    pulls = sync_direction.allows_pull(connection)
    # SPL-57: "Send from Spool"/"Both ways", once the person reviewed it.
    pushes = sync_direction.allows_push(connection) and connection.push_confirmed_at is not None
    # SPL-58: "Send Watchlist", once switched on and reviewed; never while
    # the connection is set to do nothing.
    watchlist = (
        connection.send_watchlist and connection.watchlist_confirmed_at is not None
        and connection.sync_direction != sync_direction.OFF
    )
    if not pulls and not pushes and not watchlist:
        logger.info("sync_nuvio_history: profile %s has Nuvio set to %s - nothing to do", profile_id, connection.sync_direction)
        return 0

    def run():
        # A break in one part (Nuvio's 429) stops the parts after it too.
        created = _pull_nuvio(connection, profile_id) if pulls else 0
        if pushes:
            # After the read, so what just came from Nuvio is known to be
            # from Nuvio and is never sent back.
            _push_nuvio(connection)
        if watchlist:
            _push_nuvio_watchlist(connection)
        return created

    return _gentle_nuvio_job(sync_nuvio_history, connection, [profile_id], tries, run)


def _push_nuvio_watchlist(connection):
    from . import nuvio_watchlist

    # 0.221.0: "list", so Logs can tell the Watchlist part of a sync from the
    # history part ("Watchlist up to date").
    sent = _run_sync(connection.profile, ExternalAccount.Provider.NUVIO, lambda: nuvio_watchlist.send(connection), direction="list")
    logger.info("send_nuvio_watchlist: profile %s, %d titles added to the library", connection.profile_id, sent)
    return sent


def _push_nuvio(connection):
    from . import nuvio_push

    sent = _run_sync(connection.profile, ExternalAccount.Provider.NUVIO, lambda: nuvio_push.send(connection), direction="push")
    connection.last_pushed_at = timezone.now()
    connection.save(update_fields=["last_pushed_at"])
    logger.info("send_nuvio_history: profile %s, %d watches sent", connection.profile_id, sent)
    return sent


def _nuvio_changes(access_token, connection, kind, cursor, read_all):
    """(items, cursor to keep) for one of Nuvio's feeds. With a cursor, the
    changes after it; without one, or when the changes can't be trusted,
    everything - with the feed's position taken before reading, so nothing
    that happens during the read is missed next time (reading it twice is
    harmless: every row is matched, never added twice). None as the cursor
    to keep means the next sync reads everything again."""
    profile_id = connection.nuvio_profile_id
    if cursor is not None:
        try:
            now_at = nuvio.fetch_delta_cursor(access_token, profile_id, kind)
            if now_at < cursor:
                raise nuvio.DeltaUnusable(f"{kind} feed went back from {cursor} to {now_at}")
            rows, new_cursor = nuvio.fetch_changes(access_token, profile_id, kind, cursor)
            if new_cursor == cursor and now_at > cursor:
                # The feed moved on but the answer was empty: not trusted.
                raise nuvio.DeltaUnusable(f"{kind} changes: empty, though the feed is at {now_at}")
            return rows, new_cursor
        except nuvio.NuvioRateLimited:
            raise  # a 429 pauses the sync (0.220.1); it never turns into a full read
        except Exception as exc:  # noqa: BLE001 - any doubt: read everything instead
            logger.warning("Nuvio %s changes unusable for profile %s (%s) - reading everything", kind, connection.profile_id, exc)
    try:
        start = nuvio.fetch_delta_cursor(access_token, profile_id, kind)
    except nuvio.NuvioRateLimited:
        raise
    except Exception as exc:  # noqa: BLE001 - no position: the next sync reads everything again
        logger.warning("Nuvio %s feed position unavailable for profile %s (%s)", kind, connection.profile_id, exc)
        start = None
    return read_all(), start


def _pull_nuvio(connection, profile_id):
    def fetch_and_upsert():
        from . import nuvio_push

        # Supabase rotates the refresh token on every use (per scrob) -
        # open_session saves the new one at once, under a row lock shared
        # with the send (SPL-56), before anything else can fail.
        access_token = nuvio_push.open_session(connection)

        # SPL-61: only what changed since the last sync, when that can be
        # trusted; otherwise everything, as before.
        watched, watched_cursor = _nuvio_changes(
            access_token, connection, "watched", connection.watched_cursor,
            lambda: nuvio.fetch_watched_items(access_token, connection.nuvio_profile_id),
        )
        progress, progress_cursor = _nuvio_changes(
            access_token, connection, "progress", connection.progress_cursor,
            lambda: nuvio.fetch_watch_progress(access_token, connection.nuvio_profile_id),
        )
        cursors["watched"], cursors["progress"] = watched_cursor, progress_cursor
        labels = []
        created = nuvio.upsert_history_items(connection.profile, watched, labels_out=labels)
        had_status = set(WatchProgress.objects.filter(profile=connection.profile).values_list("title_id", flat=True))
        nuvio.upsert_progress_items(connection.profile, progress)
        if connection.get_library:
            # SPL-59: after the history, so a title already watched isn't
            # put on the Watchlist.
            from . import nuvio_library

            library = nuvio.fetch_library(access_token, connection.nuvio_profile_id)
            new_progress = set(
                WatchProgress.objects.filter(profile=connection.profile).exclude(title_id__in=had_status)
                .values_list("title_id", flat=True)
            )
            created += nuvio_library.import_library(connection, library, labels_out=labels, new_progress=new_progress)
        return created, labels

    cursors = {}
    created = _run_sync(connection.profile, ExternalAccount.Provider.NUVIO, fetch_and_upsert)
    # Moved on only now the sync succeeded, so a failed one loses nothing.
    connection.watched_cursor = cursors.get("watched")
    connection.progress_cursor = cursors.get("progress")
    connection.last_synced_at = timezone.now()
    connection.save(update_fields=["last_synced_at", "watched_cursor", "progress_cursor"])
    try:
        # Friends menu "Watching" state - never allowed to fail the sync itself.
        watching.refresh_nuvio_watching(connection.profile)
    except Exception:
        logger.exception("sync_nuvio_history: could not refresh the watching state for profile %s", profile_id)
    logger.info("sync_nuvio_history: profile %s, %d new watch events", profile_id, created)
    return created


# Hard safety bound on sync_wetrakr_history's own in-memory page loop,
# same reasoning as trakt.fetch_history's max_pages - two targets x 500
# pages x 200 items is far beyond any real incremental delta.
_WETRAKR_SYNC_MAX_PAGES = 500


@shared_task
def sync_wetrakr_history(profile_id):
    """Routine incremental sync, same shape as sync_trakt_history above -
    captures sync_start before fetching, loops _fetch_wetrakr_page_quota_checked
    page by page (same budget-checked-before-every-request helper
    _scan_wetrakr_session uses) with start_at to only pull what's new. On
    a WeTrakrQuotaError mid-fetch, deliberately does NOT advance
    last_synced_at (the except branch below returns before reaching that
    save) - the account's own already-scheduled PeriodicTask (see
    scheduling.ensure_periodic_task) just retries the same incremental
    delta on its next normal run, with no new cursor/resume machinery
    needed for this path. A routine sync's delta is normally small for
    an already-synced account, so this simple "just don't advance the
    watermark" approach is enough - contrast with _scan_wetrakr_session
    below, which needs real page-level resumability because a first-time
    full history pull can be thousands of items."""
    try:
        account = ExternalAccount.objects.select_related("profile").get(
            profile_id=profile_id, provider=ExternalAccount.Provider.WETRAKR
        )
    except ExternalAccount.DoesNotExist:
        logger.info("sync_wetrakr_history: profile %s has no WeTrakr account connected", profile_id)
        return 0

    pulls = sync_direction.allows_pull(account)
    pushes = sync_direction.allows_push(account) and account.push_confirmed_at is not None
    if not pulls and not pushes:
        logger.info(
            "sync_wetrakr_history: profile %s has WeTrakr set to %s - nothing to do", profile_id, account.sync_direction
        )
        return 0

    if not instance_config.key_is_set("wetrakr"):
        # No WeTrakr key on this server: not a failure, so no SyncLog and no
        # notification. The next scheduled run works once a key is set.
        logger.info("sync_wetrakr_history: no WeTrakr key set on this server - skipped")
        return 0

    created = 0
    if pulls:
        created = _pull_wetrakr(account, profile_id)
        _note_wetrakr_removals(account)
        _pull_wetrakr_extras(account)
    if pushes:
        _push_wetrakr(account)
    _sync_wetrakr_statuses(account)  # after the plays: they can move a show to watching on WeTrakr
    _sync_wetrakr_progress(account)
    return created


def _wetrakr_getter(account, client_id, client_secret):
    """get(path, params) -> (data, page_count): a budget-checked, counted
    WeTrakr GET, for tracker/wetrakr_pull.py."""
    def get(path, params):
        return _wetrakr_call(account, client_id, client_secret, wetrakr.get_page, path, params)

    return get


# SPL-65: keep-in-sync reads only what moved since the last run, from a little
# before it (adds are "if not there yet", so the overlap adds nothing twice).
_WETRAKR_PULL_OVERLAP = timedelta(minutes=10)


def _wetrakr_pull_stamps(activities):
    """The last_activities stamps each Get option watches."""
    def stamp(section, field="all"):
        return (activities.get(section) or {}).get(field) or ""

    return {
        "ratings": stamp("ratings"),
        "watchlist": max(stamp("movies", "last_tracking_planning_at"), stamp("shows", "last_tracking_planning_at")),
        "lists": stamp("lists"),
    }


def _note_wetrakr_removals(account):
    """SPL-68: turns plays removed on WeTrakr into questions (never deletes).
    Only with "Ask about watches removed on WeTrakr" on; the one-time play id
    match runs first if it hasn't finished yet."""
    if not account.wetrakr_ask_removed:
        return 0
    if not (account.wetrakr_sync_state or {}).get("play_ids_mapped"):
        _map_wetrakr_play_ids(account)
    return wetrakr_removed.note_removed(account.profile, getattr(account, "_wetrakr_journal_removed", None) or [])


def _map_wetrakr_play_ids(account):
    """The one-time match of WeTrakr play ids to the watches synced before
    (compact history, 5,000 plays a request). A daily limit leaves it for
    the next sync."""
    client_id, client_secret = instance_config.get_wetrakr_credentials()

    def fetch_rows(target, after):
        return _wetrakr_call(account, client_id, client_secret, wetrakr.compact_rows, target, after)

    try:
        mapped = wetrakr_removed.map_play_ids(account.profile, fetch_rows)
    except wetrakr.WeTrakrQuotaError:
        return 0
    account.refresh_from_db(fields=["wetrakr_sync_state"])
    account.wetrakr_sync_state = {
        **(account.wetrakr_sync_state or {}), "play_ids_mapped": timezone.now().isoformat(),
    }
    account.save(update_fields=["wetrakr_sync_state"])
    logger.info("wetrakr play ids: profile %s, %d watches matched", account.profile_id, mapped)
    return mapped


@shared_task
def wetrakr_map_play_ids(profile_id):
    """Run when "Ask about watches removed on WeTrakr" is switched on."""
    account = ExternalAccount.objects.select_related("profile").filter(
        profile_id=profile_id, provider=ExternalAccount.Provider.WETRAKR,
    ).first()
    if account is None or not account.wetrakr_ask_removed or not instance_config.key_is_set("wetrakr"):
        return 0
    return _map_wetrakr_play_ids(account)


def _wetrakr_status_directions(account):
    """(get, send) for SPL-66's show statuses: each its own reviewed switch,
    and only while the card syncs that way. Getting them carries on only
    with Keep in sync; Once is the confirm itself."""
    can_get = (
        sync_direction.allows_pull(account) and account.wetrakr_pull_keep
        and "statuses" in wetrakr_pull.confirmed(account)
    )
    can_send = (
        sync_direction.allows_push(account) and account.push_confirmed_at is not None
        and "statuses" in wetrakr_push.active_options(account)
    )
    return bool(can_get), bool(can_send)


def _sync_wetrakr_statuses(account):
    """SPL-66: On hold / Dropped / picked up again, both ways as switched on
    (tracker/wetrakr_statuses.py). Reads WeTrakr's two status lists only when
    they moved there or Spool has something to send; nothing at all when
    both switches are off. Returns how many statuses changed."""
    can_get, can_send = _wetrakr_status_directions(account)
    if not (can_get or can_send) or not instance_config.key_is_set("wetrakr"):
        return 0
    client_id, client_secret = instance_config.get_wetrakr_credentials()
    profile = account.profile
    sent_titles = getattr(account, "_wetrakr_sent_titles", None) or set()
    state = dict((account.wetrakr_sync_state or {}).get("statuses") or {})
    try:
        activities = getattr(account, "_wetrakr_activities", None) or _wetrakr_call(
            account, client_id, client_secret, wetrakr.get_last_activities,
        )
        current = wetrakr_statuses.stamps(activities)
        if not wetrakr_statuses.needs_read(profile, state.get("stamps"), current, can_send, sent_titles):
            return 0
        rows = wetrakr_statuses.read_remote(_wetrakr_getter(account, client_id, client_secret))
    except wetrakr.WeTrakrQuotaError:
        return 0
    result = wetrakr_statuses.plan(profile, rows, current.get("last_tracking_removed_at"), sent_titles)
    wetrakr_statuses.record_agreed(profile, result["agree"])
    to_spool = result["to_spool"] if can_get else []
    to_wetrakr = result["to_wetrakr"] if can_send else []

    if to_spool or to_wetrakr:
        writes = []

        def spend():
            if writes:
                time.sleep(wetrakr_push.SECONDS_BETWEEN_WRITES)
            writes.append(1)
            return True

        def post(body):
            return _wetrakr_call(account, client_id, client_secret, wetrakr.post_tracking, {**body, "allow_rewatch": False})

        def run():
            labels = wetrakr_statuses.apply_to_spool(profile, to_spool)
            labels += wetrakr_statuses.send(profile, to_wetrakr, post, spend)
            return len(labels), labels

        try:
            changed = _run_sync(
                profile, ExternalAccount.Provider.WETRAKR, run, direction="push" if to_wetrakr else "pull",
            )
        except wetrakr.WeTrakrQuotaError:
            return 0
    else:
        changed = 0
    account.refresh_from_db(fields=["wetrakr_sync_state"])
    account.wetrakr_sync_state = {**(account.wetrakr_sync_state or {}), "statuses": {"stamps": current}}
    account.save(update_fields=["wetrakr_sync_state"])
    return changed


def _wetrakr_progress_directions(account):
    """(get, send) for SPL-67's Continue watching, the same way as statuses."""
    can_get = (
        sync_direction.allows_pull(account) and account.wetrakr_pull_keep
        and "progress" in wetrakr_pull.confirmed(account)
    )
    can_send = (
        sync_direction.allows_push(account) and account.push_confirmed_at is not None
        and "progress" in wetrakr_push.active_options(account)
    )
    return bool(can_get), bool(can_send)


def _sync_wetrakr_progress(account):
    """SPL-67: Continue watching positions, both ways as switched on
    (tracker/wetrakr_progress.py). Reads WeTrakr's playing list only when it
    moved there (last_playback_at); sends only positions that moved in Spool,
    all in one request per 100 titles - however often a title was paused.
    Nothing at all when both switches are off. Returns how many moved."""
    can_get, can_send = _wetrakr_progress_directions(account)
    if not (can_get or can_send) or not instance_config.key_is_set("wetrakr"):
        return 0
    client_id, client_secret = instance_config.get_wetrakr_credentials()
    profile = account.profile
    state = dict((account.wetrakr_sync_state or {}).get("progress") or {})
    current = state.get("stamps")
    rows = None
    try:
        if can_get:
            activities = getattr(account, "_wetrakr_activities", None) or _wetrakr_call(
                account, client_id, client_secret, wetrakr.get_last_activities,
            )
            current = wetrakr_progress.stamps(activities)
            if wetrakr_progress.needs_read(state.get("stamps"), current):
                rows = wetrakr_progress.read_remote(_wetrakr_getter(account, client_id, client_secret))
    except wetrakr.WeTrakrQuotaError:
        return 0
    result = wetrakr_progress.plan(profile, rows)
    wetrakr_progress.record_agreed(profile, result["agree"])
    to_spool = result["to_spool"] if can_get else []
    to_wetrakr = result["to_wetrakr"] if can_send else []

    moved = 0
    if to_spool or to_wetrakr:
        writes = []

        def spend():
            if writes:
                time.sleep(wetrakr_push.SECONDS_BETWEEN_WRITES)
            writes.append(1)
            return True

        def post(body):
            return _wetrakr_call(account, client_id, client_secret, wetrakr.post_tracking, body)

        def run():
            labels = wetrakr_progress.apply_to_spool(profile, to_spool)
            labels += wetrakr_progress.send(profile, to_wetrakr, post, spend)
            return len(labels), labels

        try:
            moved = _run_sync(
                profile, ExternalAccount.Provider.WETRAKR, run, direction="push" if to_wetrakr else "pull",
            )
        except wetrakr.WeTrakrQuotaError:
            return 0
    if rows is not None or (can_get and current):
        account.refresh_from_db(fields=["wetrakr_sync_state"])
        account.wetrakr_sync_state = {**(account.wetrakr_sync_state or {}), "progress": {"stamps": current}}
        account.save(update_fields=["wetrakr_sync_state"])
    return moved


def _wetrakr_live_budget_ok(account):
    """Start and pause stop a little before the daily limit Spool keeps for
    itself (wetrakr_live.LIVE_RESERVE), so stops and the sync still go out."""
    from . import wetrakr_live

    _roll_wetrakr_account_quota(account)
    if not _wetrakr_account_budget_ok(account):
        return False
    if account.wetrakr_plan in ("vip", "patron"):
        return True
    return account.wetrakr_quota_count < django_settings.WETRAKR_FREE_QUOTA_PAUSE_AT - wetrakr_live.LIVE_RESERVE


def _wetrakr_live_lease(account_pk, take):
    """take=True: holds the live queue for one flush (False if another flush
    holds it). take=False: lets it go - only when nothing is ready to send,
    checked in the same step, so an event queued meanwhile is never left."""
    from . import wetrakr_live

    with transaction.atomic():
        account = ExternalAccount.objects.select_for_update().get(pk=account_pk)
        state = dict(account.wetrakr_live_state or {})
        now = timezone.now().timestamp()
        if take:
            if state.get("lease", 0) > now:
                return False
            state["lease"] = now + wetrakr_live.LEASE
        else:
            step, _event = wetrakr_live.next_step(state.get("queue") or [], state.get("sent"), now)
            if step in ("send", "skip"):
                return False  # more to do: keep it
            state.pop("lease", None)
        ExternalAccount.objects.filter(pk=account_pk).update(wetrakr_live_state=state)
        return True


def _wetrakr_live_pop(account_pk):
    """(step, event): takes the queue's next event off under the lock."""
    from . import wetrakr_live

    with transaction.atomic():
        account = ExternalAccount.objects.select_for_update().get(pk=account_pk)
        state = dict(account.wetrakr_live_state or {})
        queue = list(state.get("queue") or [])
        step, event = wetrakr_live.next_step(queue, state.get("sent"), timezone.now().timestamp())
        if step in ("send", "skip"):
            state["queue"] = queue[1:]
            ExternalAccount.objects.filter(pk=account_pk).update(wetrakr_live_state=state)
        return step, event


def _wetrakr_live_sent(account_pk, event):
    from . import wetrakr_live

    with transaction.atomic():
        account = ExternalAccount.objects.select_for_update().get(pk=account_pk)
        state = wetrakr_live.after_send(dict(account.wetrakr_live_state or {}), event)
        ExternalAccount.objects.filter(pk=account_pk).update(wetrakr_live_state=state)


@shared_task
def fetch_wetrakr_score(title_id):
    """SPL-69: WeTrakr's community rating of one title, for its page
    (tracker/wetrakr_score.py). Started only when someone with the option on
    opens the title."""
    from . import wetrakr_score

    wetrakr_score.fetch(title_id)


@shared_task
def wetrakr_live_flush(profile_id):
    """SPL-67: passes the queued player events on to WeTrakr, one after
    another and in order (tracker/wetrakr_live.py). Returns how many went."""
    from . import wetrakr_live

    account = ExternalAccount.objects.select_related("profile").filter(
        profile_id=profile_id, provider=ExternalAccount.Provider.WETRAKR,
    ).first()
    if account is None or not _wetrakr_live_lease(account.pk, take=True):
        return 0
    sent = 0
    try:
        for _round in range(wetrakr_live.QUEUE_MAX * 2):
            account.refresh_from_db()
            if not account.wetrakr_live or not sync_direction.allows_push(account):
                # Switched off meanwhile: what is queued is dropped.
                ExternalAccount.objects.filter(pk=account.pk).update(wetrakr_live_state={})
                return sent
            step, event = _wetrakr_live_pop(account.pk)
            if step in ("wait", "done"):
                if _wetrakr_live_lease(account.pk, take=False):
                    return sent
                continue
            if step == "skip":
                continue
            title = Title.objects.filter(pk=event["title_id"]).first()
            body = wetrakr_live.body_for(event, title) if title else None
            if body is None:
                continue
            if event["action"] != "stop" and not _wetrakr_live_budget_ok(account):
                account.save(update_fields=["wetrakr_quota_date", "wetrakr_quota_count"])
                continue
            client_id, client_secret = instance_config.get_wetrakr_credentials()
            min_progress = wetrakr_live.MIN_PROGRESS if event["action"] in ("start", "stop") else None
            try:
                status, answer = _wetrakr_call(
                    account, client_id, client_secret, wetrakr.post_scrobble, event["action"], body, min_progress,
                )
            except wetrakr.WeTrakrQuotaError:
                # A stop that can't go out leaves its watch unsent: the
                # history send takes it later. Nothing else is retried.
                continue
            except requests.RequestException as exc:
                logger.info("wetrakr live: %s not passed on (%s)", event["action"], type(exc).__name__)
                continue
            _wetrakr_live_sent(account.pk, event)
            sent += 1
            finished = event["action"] == "stop" and (status == 201 or (answer or {}).get("action") == "scrobble")
            if finished and event.get("event_id"):
                wetrakr_live.mark_scrobbled(account.profile, event["event_id"])
            elif not finished and event["action"] in ("pause", "stop"):
                wetrakr_live.remember_position(account.profile, event)
    finally:
        with transaction.atomic():
            locked = ExternalAccount.objects.select_for_update().filter(pk=account.pk).first()
            if locked is not None and (locked.wetrakr_live_state or {}).get("lease"):
                state = dict(locked.wetrakr_live_state)
                state.pop("lease", None)
                ExternalAccount.objects.filter(pk=account.pk).update(wetrakr_live_state=state)
    return sent


def _save_pull_state(account, pull_state):
    account.refresh_from_db(fields=["wetrakr_sync_state"])
    account.wetrakr_sync_state = {**(account.wetrakr_sync_state or {}), "pull": pull_state}
    account.save(update_fields=["wetrakr_sync_state"])


def _pull_wetrakr_extras(account):
    """Keep in sync (SPL-65): ratings, Watchlist and lists from WeTrakr on
    every sync, once confirmed - only the options whose last_activities stamp
    moved, and only what changed since the last run. Only adds (see
    tracker/wetrakr_pull.py). A quota pause leaves everything for next time."""
    from . import wetrakr_pull

    options = wetrakr_pull.confirmed(account)
    pull_state = dict((account.wetrakr_sync_state or {}).get("pull") or {})
    # SPL-66/67: _sync_wetrakr_statuses and _sync_wetrakr_progress
    options = [o for o in options if o not in ("statuses", "progress")]
    if not options or not account.wetrakr_pull_keep or not pull_state.get("since"):
        return 0
    client_id, client_secret = instance_config.get_wetrakr_credentials()
    try:
        activities = getattr(account, "_wetrakr_activities", None) or _wetrakr_call(
            account, client_id, client_secret, wetrakr.get_last_activities,
        )
    except wetrakr.WeTrakrQuotaError:
        return 0
    stamps = _wetrakr_pull_stamps(activities)
    moved = [o for o in options if stamps.get(o) and stamps[o] != pull_state.get(o)]
    if not moved:
        return 0
    run_start = timezone.now()
    since = _wetrakr_parse(pull_state["since"])

    def fetch_and_apply():
        data = wetrakr_pull.fetch(
            _wetrakr_getter(account, client_id, client_secret), moved, since=_wetrakr_iso(since - _WETRAKR_PULL_OVERLAP),
        )
        labels = []
        result = wetrakr_pull.apply(account.profile, data, labels_out=labels)
        account.wetrakr_pull_result = result
        account.save(update_fields=["wetrakr_pull_result"])
        return result["ratings"] + result["watchlist"] + result["list_items"] + result.get("statuses", 0) + result.get(
            "progress", 0), labels

    try:
        added = _run_sync(account.profile, ExternalAccount.Provider.WETRAKR, fetch_and_apply)
    except wetrakr.WeTrakrQuotaError:
        return 0
    pull_state.update({o: stamps[o] for o in moved}, since=_wetrakr_iso(run_start))
    _save_pull_state(account, pull_state)
    return added


@shared_task
def wetrakr_pull_check(profile_id):
    """Builds the Get-from-WeTrakr preview (SPL-65): reads what the switched-on
    options need and says what would be added, already is in Spool, or
    wasn't found. Writes nothing but the preview itself."""
    from . import wetrakr_pull

    account = ExternalAccount.objects.select_related("profile").filter(
        profile_id=profile_id, provider=ExternalAccount.Provider.WETRAKR,
    ).first()
    if account is None:
        return
    options = wetrakr_pull.wanted(account)
    client_id, client_secret = instance_config.get_wetrakr_credentials()
    started = timezone.now()
    try:
        data = wetrakr_pull.fetch(_wetrakr_getter(account, client_id, client_secret), options)
        preview = {
            "status": "ready", "options": options, "built_at": _wetrakr_iso(started),
            "preview": wetrakr_pull.classify(account.profile, data), "data": data,
        }
    except wetrakr.WeTrakrQuotaError:
        preview = {"status": "paused", "options": options}
    except Exception:
        logger.exception("wetrakr_pull_check: profile %s", profile_id)
        preview = {"status": "error", "options": options}
    account.wetrakr_pull_preview = preview
    account.save(update_fields=["wetrakr_pull_preview"])


@shared_task
def wetrakr_pull_apply(profile_id):
    """Adds what the confirmed preview showed (SPL-65), checking each entry
    again first. Keep in sync then carries on from the preview's moment."""
    from . import wetrakr_pull

    account = ExternalAccount.objects.select_related("profile").filter(
        profile_id=profile_id, provider=ExternalAccount.Provider.WETRAKR,
    ).first()
    if account is None:
        return 0
    preview = dict(account.wetrakr_pull_preview or {})
    confirmed_options = wetrakr_pull.confirmed(account)
    data = {k: v for k, v in (preview.get("data") or {}).items() if k in confirmed_options or k == "episode_ratings"}
    # "applying" is set by the Confirm view so the page polls until this ends.
    if preview.get("status") not in ("ready", "applying") or not confirmed_options:
        if preview.get("status") == "applying":
            # Nothing it can add: never leave the page waiting.
            account.wetrakr_pull_preview = {**preview, "status": "error"}
            account.save(update_fields=["wetrakr_pull_preview"])
        return 0

    def run():
        labels = []
        result = wetrakr_pull.apply(account.profile, data, labels_out=labels)
        account.wetrakr_pull_result = result
        account.save(update_fields=["wetrakr_pull_result"])
        return result["ratings"] + result["watchlist"] + result["list_items"] + result.get("statuses", 0) + result.get(
            "progress", 0), labels

    try:
        added = _run_sync(account.profile, ExternalAccount.Provider.WETRAKR, run)
    except Exception:
        # Never leave the page polling: a failed apply asks for a new check.
        preview.pop("data", None)
        preview["status"] = "error"
        account.wetrakr_pull_preview = preview
        account.save(update_fields=["wetrakr_pull_preview"])
        raise
    preview.pop("data", None)
    preview["status"] = "applied"
    account.wetrakr_pull_preview = preview
    account.save(update_fields=["wetrakr_pull_preview"])
    built = _wetrakr_parse(preview.get("built_at")) or timezone.now()
    _save_pull_state(account, {"since": _wetrakr_iso(built)})
    return added


# The journal is re-read from a little before the stored mark (entries can
# share a moment; a play applied twice is a no-op, upsert_history_items
# dedupes). The first mark after the update starts further back, to cover a
# clock difference between this server and WeTrakr.
_WETRAKR_JOURNAL_OVERLAP = timedelta(seconds=5)
# wetrakr_sync_state keys the history sync doesn't own.
_WETRAKR_STATE_KEPT = ("quota_low_on", "pull", "statuses", "progress", "play_ids_mapped")
_WETRAKR_FIRST_MARK_OVERLAP = timedelta(minutes=10)
_WETRAKR_JOURNAL_MAX_PAGES = 100
# Plays/entries remembered so the journal's overlap never re-applies them.
_WETRAKR_REMEMBERED_MAX = 2000
# A title Spool doesn't have yet is read from this long before its journal entry.
_WETRAKR_UNRESOLVED_LEEWAY = timedelta(minutes=1)
_WETRAKR_PLAY_TARGETS = ("movies", "episodes")


def _pull_wetrakr(account, profile_id):
    """The import half of sync_wetrakr_history. Asks what changed first
    (SPL-64), so a day without new plays costs one request:

    - The first run after the update (no journal mark stored yet) is the
      read every earlier version did: plays added or moved since
      last_synced_at, both targets, page by page. It then stores a journal
      mark, so people already connected notice nothing.
    - Every later run reads GET /sync/last_activities first. When neither
      movies' nor episodes' last_tracking_watched_at moved, it stops there.
    - Otherwise it reads the journal (watched only) from a little before the
      mark, skipping entries it already applied (seen_entries) and plays the
      old read already brought (old_read_plays), so a play deleted in Spool
      never comes back. Plays of titles Spool already has are applied straight
      from it. The journal names no show and has no year, so plays of a title
      Spool doesn't have yet are read as full rows instead: that target's
      history from just before the first such entry, keeping only those
      plays. JOURNAL_EXPIRED (a mark older than 30 days) reads the old way,
      since last_synced_at.
    - Removed plays are left alone, as before.

    On a quota pause nothing is stored (marks, last_synced_at), so the next
    run reads the same changes again."""
    sync_start = timezone.now()
    client_id, client_secret = instance_config.get_wetrakr_credentials()
    state = dict(account.wetrakr_sync_state or {})
    since = account.last_synced_at
    new_state = {}

    def read_history(cursor, stop_after_target=None, start_at=None):
        items = []
        pages_fetched = 0
        while pages_fetched < _WETRAKR_SYNC_MAX_PAGES:
            page_items, cursor = _fetch_wetrakr_page_quota_checked(
                account, client_id, client_secret, cursor, start_at=start_at or since,
            )
            items.extend(page_items)
            pages_fetched += 1
            if cursor is None or (stop_after_target and not cursor.startswith(f"{stop_after_target}:")):
                break
        return items

    def read_targets(targets, start_at=None):
        items = []
        for target in _WETRAKR_PLAY_TARGETS:
            if target in targets:
                items.extend(read_history(f"{target}:1", stop_after_target=target, start_at=start_at))
        return items

    def old_read(targets=None):
        """The read every earlier version did. Its plays are remembered until
        the journal has moved past it, so the journal's overlap with it never
        brings back a play deleted in Spool meanwhile."""
        items = read_history(None) if targets is None else read_targets(targets)
        new_state["journal_mark"] = _wetrakr_iso(sync_start - _WETRAKR_FIRST_MARK_OVERLAP)
        new_state["old_read_until"] = _wetrakr_iso(sync_start)
        new_state["old_read_plays"] = [str(i["id"]) for i in items if i.get("id")][:_WETRAKR_REMEMBERED_MAX]
        new_state["seen_entries"] = []
        return items

    def gather():
        if since is None or not state.get("journal_mark"):
            new_state.update(state)
            return old_read()

        new_state.update(state)
        try:
            activities = _wetrakr_call(account, client_id, client_secret, wetrakr.get_last_activities)
            if not isinstance(activities, dict):
                raise ValueError("last_activities: not an object")
            visible = _wetrakr_parse(activities.get("journal_visible_until"))
            stamps = {t: (activities.get(t) or {}).get("last_tracking_watched_at") for t in _WETRAKR_PLAY_TARGETS}
        except Exception as exc:  # noqa: BLE001 - any doubt: the full read instead
            if _wetrakr_must_stop(exc):
                raise
            logger.warning("WeTrakr last activities unusable for profile %s (%s) - reading the old way", profile_id, exc)
            return old_read()
        account._wetrakr_activities = activities  # reused by _pull_wetrakr_extras, no second request
        moved = {t for t, stamp in stamps.items() if stamp and stamp != state.get(t)}

        def keep_stamps(bound):
            # A stamp newer than what the journal shows yet is read again
            # next time, not stored as seen (WeTrakr's docs).
            for target, stamp in stamps.items():
                parsed = _wetrakr_parse(stamp)
                if parsed and (bound is None or parsed <= bound):
                    new_state[target] = stamp

        if not moved:
            keep_stamps(visible)
            return []

        mark = _wetrakr_parse(state["journal_mark"])
        entries, visible_until, page = [], None, 1
        try:
            while page <= _WETRAKR_JOURNAL_MAX_PAGES:
                page_entries, visible_until, more = _wetrakr_call(
                    account, client_id, client_secret, wetrakr.fetch_journal_page,
                    _wetrakr_iso(mark - _WETRAKR_JOURNAL_OVERLAP), page=page,
                )
                entries.extend(page_entries)
                if not more:
                    break
                page += 1
        except wetrakr.WeTrakrJournalExpired:
            keep_stamps(visible)
            return old_read(moved)
        except Exception as exc:  # noqa: BLE001 - an error or an odd answer: the full read instead
            if _wetrakr_must_stop(exc):
                raise
            logger.warning("WeTrakr journal unusable for profile %s (%s) - reading the old way", profile_id, exc)
            keep_stamps(visible)
            return old_read(moved)
        journal_visible = _wetrakr_parse(visible_until)
        bound = min(v for v in (visible, journal_visible) if v) if (visible or journal_visible) else None
        keep_stamps(bound)
        if not entries and any(
            (parsed := _wetrakr_parse(stamps[t])) is None or bound is None or parsed <= bound for t in moved
        ):
            # Plays changed in a part the journal already shows, yet it
            # answered nothing: not trusted.
            logger.warning("WeTrakr journal empty though plays changed for profile %s - reading the old way", profile_id)
            return old_read(moved)

        seen = set(state.get("seen_entries") or [])
        old_plays = set(state.get("old_read_plays") or [])
        old_until = _wetrakr_parse(state.get("old_read_until"))

        def already_applied(entry):
            if entry.get("entry_id") in seen:
                return True
            at = _wetrakr_parse(entry.get("action_at"))
            return bool(old_until and at and at <= old_until and str(entry.get("play_id")) in old_plays)

        known = _wetrakr_known_titles(entries)
        items, unresolved = [], {}
        for entry in entries:
            if entry.get("category") != "watched" or entry.get("status") not in ("added", "updated"):
                continue
            target = {"movie": "movies", "episode": "episodes"}.get(entry.get("type"))
            if target is None or not entry.get("play_id") or already_applied(entry):
                continue
            item = wetrakr.journal_entry_to_item(entry, known)
            if item is None:
                unresolved.setdefault(target, []).append(entry)
            else:
                items.append(item)
        # SPL-68: plays removed on WeTrakr, for "Ask about watches removed".
        account._wetrakr_journal_removed = [
            e for e in entries
            if e.get("category") == "watched" and e.get("status") == "removed" and not already_applied(e)
        ]
        for target, pending in unresolved.items():
            # Titles Spool doesn't have yet: their full rows, read from just
            # before the first of them, and only those plays.
            first = min(_wetrakr_parse(e["action_at"]) for e in pending)
            wanted = {str(e["play_id"]) for e in pending}
            rows = read_targets({target}, start_at=first - _WETRAKR_UNRESOLVED_LEEWAY)
            items.extend(row for row in rows if str(row.get("id")) in wanted)

        marks = [m for m in (_wetrakr_parse(e.get("action_at")) for e in entries) if m]
        new_mark = max(marks) if marks else (journal_visible or mark)
        new_state["journal_mark"] = _wetrakr_iso(new_mark)
        window = new_mark - _WETRAKR_JOURNAL_OVERLAP
        new_state["seen_entries"] = [
            e["entry_id"] for e in entries
            if e.get("entry_id") and (_wetrakr_parse(e.get("action_at")) or new_mark) >= window
        ][-_WETRAKR_REMEMBERED_MAX:]
        if old_until and new_mark - _WETRAKR_JOURNAL_OVERLAP > old_until:
            new_state.pop("old_read_until", None)
            new_state.pop("old_read_plays", None)
        return items

    def fetch_and_upsert():
        labels = []
        items = gather()
        created = wetrakr.upsert_history_items(account.profile, items, labels_out=labels)
        return created, labels

    try:
        created = _run_sync(account.profile, ExternalAccount.Provider.WETRAKR, fetch_and_upsert)
    except wetrakr.WeTrakrQuotaError:
        logger.info("sync_wetrakr_history: profile %s paused on quota, last_synced_at unchanged", profile_id)
        return 0
    account.last_synced_at = sync_start
    account.refresh_from_db(fields=["wetrakr_sync_state"])
    fresh = account.wetrakr_sync_state or {}
    # Keys other parts write while this sync runs (the daily-limit note, Get
    # from WeTrakr's mark) are kept as they are now, not as they were at start.
    kept = {key: fresh[key] for key in _WETRAKR_STATE_KEPT if key in fresh}
    new_state = {key: value for key, value in new_state.items() if key not in _WETRAKR_STATE_KEPT}
    account.wetrakr_sync_state = {**new_state, **kept}
    account.save(update_fields=["last_synced_at", "wetrakr_sync_state"])
    logger.info("sync_wetrakr_history: profile %s, %d new watch events", profile_id, created)
    return created


def _push_wetrakr(account):
    """The send half: Spool's watches that WeTrakr does not have yet (see
    tracker/wetrakr_push.py). Budget-checked and counted per request like
    every other WeTrakr call; a daily quota ends the run quietly (PAUSED) and
    the rest is sent on the next one."""
    client_id, client_secret = instance_config.get_wetrakr_credentials()
    cfg = InstanceConfig.load()

    def request(fn, *args):
        """One WeTrakr call, budget-checked and counted like every other."""
        _ensure_wetrakr_budget(account, cfg)

        def call():
            return fn(
                account.get_access_token(), client_id, *args, on_request=lambda: _record_wetrakr_request(account, cfg),
                on_response=lambda resp: _note_wetrakr_limits(account, cfg, resp),
            )

        return _call_with_refresh(account, wetrakr, client_id, client_secret, call)

    def post(body):
        return request(wetrakr.post_tracking, body)

    def read_page(target, after):
        # 0.221.0: rewatches are looked up in WeTrakr's history before they
        # go; each page is budget-checked and counted.
        return request(wetrakr.compact_rows, target, after)

    api = SimpleNamespace(
        post_ratings=lambda body: request(wetrakr.post_ratings, body),
        get_lists=lambda: request(wetrakr.get_lists),
        create_list=lambda body: request(wetrakr.create_list, body),
        add_list_items=lambda list_id, body: request(wetrakr.add_list_items, list_id, body),
    )
    options = wetrakr_push.active_options(account)

    def send():
        totals = wetrakr_push.run(account.profile, post, options=options, api=api, read_page=read_page,
                                  new_since=account.last_pushed_at)
        account._wetrakr_sent_titles = totals.get("show_titles", set())
        extra = sum(totals["extras"].values())
        note = ""
        if totals.get("rewatch_already"):
            n = totals["rewatch_already"]
            note += f"{n} rewatch{'' if n == 1 else 'es'} already on WeTrakr, not sent again. "
        if totals.get("rewatch_held"):
            n = totals["rewatch_held"]
            note += (f"{n} rewatch{'' if n == 1 else 'es'} not sent: WeTrakr's history could not be read in full; "
                     "tried again next time. ")
        if totals.get("rewatch_unclear"):
            n = totals["rewatch_unclear"]
            note += (f"{n} rewatch{'' if n == 1 else 'es'} not sent: WeTrakr's history can't tell whether "
                     f"{'it is' if n == 1 else 'they are'} there; listed as unclear, never sent by "
                     f"{'itself' if n == 1 else 'themselves'}. ")
        if totals["uncertain"]:
            n = totals["uncertain"]
            note += (
                f"{n} rewatch{'' if n == 1 else 'es'} not confirmed - WeTrakr may or may not have logged "
                "them. Spool checks WeTrakr's history for them shortly; none is sent again before that."
            )
        return totals["sent"] + extra, totals["labels"], note.strip()

    try:
        sent = _run_sync(account.profile, ExternalAccount.Provider.WETRAKR, send, direction="push")
    except wetrakr.WeTrakrQuotaError:
        logger.info("push_wetrakr: profile %s paused on quota", account.profile_id)
        return 0
    except Exception:
        _queue_rewatch_check(account)  # a send cut short may leave some too
        raise
    _queue_rewatch_check(account)
    account.last_pushed_at = timezone.now()
    account.save(update_fields=["last_pushed_at"])
    logger.info("push_wetrakr: profile %s, %d watches sent", account.profile_id, sent)
    return sent


# How long after a send its unconfirmed rewatches are looked up in WeTrakr's
# history: a play just written may take a moment to show there.
REWATCH_CHECK_DELAY = 10 * 60


def _queue_rewatch_check(account):
    """After a send (0.220.1): when this profile has unconfirmed rewatches -
    from this send or an earlier one - check WeTrakr's history for them a
    little later, once."""
    from django.core.cache import cache

    # 0.221.0: only for ones no check has looked at yet - missing and
    # unclear ones wait for "Check again" or the go-ahead, not a daily read.
    if not PushRecord.objects.filter(
        profile=account.profile, provider=wetrakr_push.PROVIDER, status=PushRecord.Status.UNCERTAIN
    ).exclude(detail__in=wetrakr_push.CHECKED_DETAILS).exists():
        return
    try:
        if not cache.add(f"wetrakr:rewatch-check:{account.pk}", 1, REWATCH_CHECK_DELAY):
            return  # one is queued already
    except Exception:
        pass
    check_wetrakr_rewatches.apply_async(args=[account.profile_id], countdown=REWATCH_CHECK_DELAY)


@shared_task
def check_wetrakr_rewatches(profile_id):
    """Settles the unconfirmed rewatches from WeTrakr's own history (0.220.1,
    see wetrakr_push.check_uncertain): queued after a send that left any, and
    by "Check again". Reads compact history pages (5,000 plays a request),
    each budget-checked and counted like every other WeTrakr request; a daily
    limit or an answer Spool can't read changes nothing."""
    try:
        account = ExternalAccount.objects.select_related("profile").get(
            profile_id=profile_id, provider=ExternalAccount.Provider.WETRAKR
        )
    except ExternalAccount.DoesNotExist:
        return 0
    if not instance_config.key_is_set("wetrakr"):
        return 0
    if not PushRecord.objects.filter(
        profile=account.profile, provider=wetrakr_push.PROVIDER, status=PushRecord.Status.UNCERTAIN
    ).exists():
        return 0
    client_id, client_secret = instance_config.get_wetrakr_credentials()
    cfg = InstanceConfig.load()

    def read_page(target, after):
        _ensure_wetrakr_budget(account, cfg)

        def call():
            return wetrakr.compact_rows(
                account.get_access_token(), client_id, target, after,
                on_request=lambda: _record_wetrakr_request(account, cfg),
            )

        return _call_with_refresh(account, wetrakr, client_id, client_secret, call)

    def check():
        result = wetrakr_push.check_uncertain(account.profile, read_page)
        return result["confirmed"], [], wetrakr_push.check_note(result)

    try:
        return _run_sync(account.profile, ExternalAccount.Provider.WETRAKR, check, direction="push")
    except wetrakr.WeTrakrQuotaError:
        logger.info("check_wetrakr_rewatches: profile %s paused on quota, nothing changed", profile_id)
    except wetrakr_push.CheckIncomplete:
        logger.info("check_wetrakr_rewatches: profile %s - history not read in full, nothing changed", profile_id)
    return 0


@shared_task
def send_nuvio_watchlist(profile_id, seen=None, tries=0, go_ahead=None):
    """"Send Watchlist" (SPL-58), after the person confirmed its preview:
    adds the Watchlist titles the Nuvio library is missing. Does nothing
    unless the switch is on and confirmed."""
    try:
        connection = NuvioConnection.objects.select_related("profile").get(profile_id=profile_id)
    except NuvioConnection.DoesNotExist:
        return 0
    if not connection.send_watchlist or connection.watchlist_confirmed_at is None:
        logger.info("send_nuvio_watchlist: profile %s has not confirmed sending the Watchlist", profile_id)
        return 0
    from . import nuvio_push

    if seen is not None and seen != nuvio_push.identity(connection):
        logger.info("send_nuvio_watchlist: profile %s changed Nuvio account since the review - not sending", profile_id)
        return 0
    current = _nuvio_go_ahead(connection, "watchlist")
    if go_ahead is not None and go_ahead != current:
        logger.info("send_nuvio_watchlist: profile %s changed its go-ahead since this send was put off - dropped", profile_id)
        return 0
    return _gentle_nuvio_job(
        send_nuvio_watchlist, connection, [profile_id, seen], tries, lambda: _push_nuvio_watchlist(connection),
        go_ahead=current,
    )


@shared_task
def send_nuvio_history(profile_id, seen=None, tries=0, go_ahead=None):
    """"Send my history to Nuvio" (SPL-56), after the person confirmed the
    preview: sends the movies and episodes Nuvio is missing. Dispatched by
    that confirmation (and "Send now"); the scheduled sends of "Send from
    Spool"/"Both ways" (SPL-57) go through sync_nuvio_history."""
    try:
        connection = NuvioConnection.objects.select_related("profile").get(profile_id=profile_id)
    except NuvioConnection.DoesNotExist:
        return 0
    from . import nuvio_push

    if seen is not None and seen != nuvio_push.identity(connection):
        # Signed in to another Nuvio account or profile since the go-ahead.
        logger.info("send_nuvio_history: profile %s changed Nuvio account since the review - not sending", profile_id)
        return 0
    current = _nuvio_go_ahead(connection, "history")
    if go_ahead is not None and go_ahead != current:
        logger.info("send_nuvio_history: profile %s changed its go-ahead since this send was put off - dropped", profile_id)
        return 0
    return _gentle_nuvio_job(
        send_nuvio_history, connection, [profile_id, seen], tries, lambda: _push_nuvio(connection), go_ahead=current
    )


@shared_task
def push_wetrakr_history(profile_id):
    """"Send now" (and the confirmation of a first send): only the send half,
    and only for an account that is set to send and whose first send has been
    confirmed."""
    try:
        account = ExternalAccount.objects.select_related("profile").get(
            profile_id=profile_id, provider=ExternalAccount.Provider.WETRAKR
        )
    except ExternalAccount.DoesNotExist:
        return 0
    if not sync_direction.allows_push(account) or account.push_confirmed_at is None:
        logger.info("push_wetrakr_history: profile %s has not confirmed sending to WeTrakr", profile_id)
        return 0
    sent = _push_wetrakr(account)
    _sync_wetrakr_statuses(account)
    _sync_wetrakr_progress(account)
    return sent


@shared_task
def sync_tmdb_lists(profile_id):
    """Routine re-sync - TMDB has no watched-history feed at all (see
    tracker/integrations/tmdb_account.py's own module docstring), so
    unlike every other sync_<provider>_history task above, this only
    ever re-fetches favorites+watchlist and adds what's new - no
    fetch_history-equivalent call exists for TMDB to make here."""
    try:
        account = ExternalAccount.objects.select_related("profile").get(
            profile_id=profile_id, provider=ExternalAccount.Provider.TMDB
        )
    except ExternalAccount.DoesNotExist:
        logger.info("sync_tmdb_lists: profile %s has no TMDB account connected", profile_id)
        return 0

    if not sync_direction.allows_pull(account):
        logger.info("sync_tmdb_lists: profile %s has TMDB set to %s - not reading from it", profile_id, account.sync_direction)
        return 0

    if not instance_config.key_is_set("tmdb"):
        # No TMDB key on this server: not a failure, so no SyncLog and no
        # notification. The next scheduled run works once a key is set.
        logger.info("sync_tmdb_lists: no TMDB key set on this server - skipped")
        return 0

    api_key = instance_config.get_tmdb_api_key()

    def fetch_and_upsert():
        labels = []
        lists_data = tmdb_account.fetch_lists(api_key, account.get_access_token(), account.tmdb_account_id)
        created = tmdb_account.upsert_lists(account.profile, lists_data, labels_out=labels)
        return created, labels

    created = _run_sync(account.profile, ExternalAccount.Provider.TMDB, fetch_and_upsert)
    account.last_synced_at = timezone.now()
    account.save(update_fields=["last_synced_at"])
    logger.info("sync_tmdb_lists: profile %s, %d items added", profile_id, created)
    return created


@shared_task
def sync_mal_history(profile_id):
    """Routine re-sync - same shape as sync_trakt_history above, but
    always re-fetches the whole anime list (MAL's API has no
    incremental "since" param the way Trakt's /sync/history does) and
    splits the result between upsert_normalized_items (history) and
    upsert_watchlist (plan_to_watch) - see myanimelist.normalize_items'
    own docstring for why both read from the same normalized list
    rather than two independent fetches."""
    try:
        account = ExternalAccount.objects.select_related("profile").get(
            profile_id=profile_id, provider=ExternalAccount.Provider.MAL
        )
    except ExternalAccount.DoesNotExist:
        logger.info("sync_mal_history: profile %s has no MyAnimeList account connected", profile_id)
        return 0

    if not sync_direction.allows_pull(account):
        logger.info("sync_mal_history: profile %s has MyAnimeList set to %s - not reading from it", profile_id, account.sync_direction)
        return 0

    if not instance_config.account_can_sync(account):
        # No MyAnimeList key on this server and the member's saved login has
        # run out (renewing it needs the key): not a failure, so no SyncLog
        # and no notification. A login that is still valid keeps syncing
        # without the key; the next run works again once a key is set.
        logger.info("sync_mal_history: profile %s - login expired and no MyAnimeList key set on this server - skipped", profile_id)
        return 0

    client_id, client_secret = instance_config.get_mal_credentials()

    def fetch_and_upsert():
        labels = []
        entries = myanimelist.fetch_anime_list(account.get_access_token())
        history_items, watchlist_entry = myanimelist.normalize_items(entries)
        created = myanimelist.upsert_normalized_items(account.profile, history_items, labels_out=labels)
        created += myanimelist.upsert_watchlist(account.profile, watchlist_entry, labels_out=labels)
        return created, labels

    def do_sync():
        return _call_with_refresh(account, myanimelist, client_id, client_secret, fetch_and_upsert)

    created = _run_sync(account.profile, ExternalAccount.Provider.MAL, do_sync)
    account.last_synced_at = timezone.now()
    account.save(update_fields=["last_synced_at"])
    logger.info("sync_mal_history: profile %s, %d items added", profile_id, created)
    return created


def _sync_anime_list(profile_id, provider, source):
    """Routine re-sync of a username-based anime list (AniList, Kitsu):
    re-reads the whole public list (neither has a "since" parameter worth
    relying on) and writes it the way MyAnimeList's own sync does - history
    through myanimelist.upsert_normalized_items, plan-to-watch as the
    watchlist - since animelist.py hands back the same entry shape."""
    try:
        account = ExternalAccount.objects.select_related("profile").get(profile_id=profile_id, provider=provider)
    except ExternalAccount.DoesNotExist:
        logger.info("sync_%s_history: profile %s has no %s account connected", provider, profile_id, provider)
        return 0
    if not sync_direction.allows_pull(account):
        logger.info("sync_%s_history: profile %s has it set to %s - not reading from it", provider, profile_id, account.sync_direction)
        return 0

    def fetch_and_upsert():
        labels = []
        entries = animelist.fetch_list(provider, account.external_username)
        history_items, watchlist_entry = myanimelist.normalize_items(entries)
        created = myanimelist.upsert_normalized_items(account.profile, history_items, labels_out=labels, source=source)
        created += myanimelist.upsert_watchlist(account.profile, watchlist_entry, labels_out=labels)
        return created, labels

    created = _run_sync(account.profile, provider, fetch_and_upsert)
    account.last_synced_at = timezone.now()
    account.save(update_fields=["last_synced_at"])
    logger.info("sync_%s_history: profile %s, %d items added", provider, profile_id, created)
    return created


@shared_task
def sync_anilist_history(profile_id):
    return _sync_anime_list(profile_id, ExternalAccount.Provider.ANILIST, WatchEvent.Source.ANILIST)


@shared_task
def sync_kitsu_history(profile_id):
    return _sync_anime_list(profile_id, ExternalAccount.Provider.KITSU, WatchEvent.Source.KITSU)


def _scan_trakt_session(session):
    """Fetches this profile's full Trakt history (same trakt.fetch_history
    call routine sync uses, including its own 401-triggers-a-refresh
    handling via _call_with_refresh) and hands the normalized items to
    import_pipeline's source-agnostic scan_normalized_items. Only the
    fetch/credentials/token-refresh part is Trakt-specific - matching,
    duplicate detection, and ImportCandidate creation are the exact same
    code path CSV/JSON/ZIP scanning already uses."""
    account = ExternalAccount.objects.select_related("profile").get(
        profile=session.profile, provider=ExternalAccount.Provider.TRAKT
    )
    client_id, client_secret = instance_config.get_trakt_credentials()
    items = _call_with_refresh(
        account, trakt, client_id, client_secret,
        lambda: trakt.fetch_history(account.get_access_token(), client_id),
    )
    normalized = [trakt.normalize_history_item(item, i) for i, item in enumerate(items, start=1)]
    import_pipeline.scan_normalized_items(session, normalized)


def _scan_simkl_session(session):
    """Same shape as _scan_trakt_session above, for Simkl."""
    account = ExternalAccount.objects.select_related("profile").get(
        profile=session.profile, provider=ExternalAccount.Provider.SIMKL
    )
    client_id, client_secret = instance_config.get_simkl_credentials()
    items = _call_with_refresh(
        account, simkl, client_id, client_secret,
        lambda: simkl.fetch_history(account.get_access_token(), client_id),
    )
    normalized = [simkl.normalize_history_item(item, i) for i, item in enumerate(items, start=1)]
    import_pipeline.scan_normalized_items(session, normalized)


def _scan_nuvio_session(session):
    """Nuvio has no access-token persistence at all (see NuvioConnection's
    own docstring) - every scan/sync starts with a fresh refresh_token
    exchange, and Supabase rotates the refresh token on every use, so the
    new one is saved immediately, before any fetch that could still fail.
    Only watch history goes through Import Review so far - continue-
    watching progress (fetch_watch_progress/upsert_progress_items) stays
    routine-sync-only for now, same as Trakt's own list/watchlist import
    (account.import_lists) hasn't been wired into review yet either; it
    starts showing up via the normal daily sync the day after a first
    reviewed history import, not gated behind this scan at all."""
    import time

    from . import nuvio_jobs

    connection = NuvioConnection.objects.select_related("profile").get(profile=session.profile)
    # 0.220.1: one Nuvio job per account, and no request during a break.
    until = nuvio_jobs.break_until(connection)
    if until:
        raise _ScanLater(until - time.time(), nuvio.BREAK_MESSAGE)
    with nuvio_jobs.job(connection) as free:
        if not free:
            raise _ScanLater(nuvio_jobs.BUSY_RETRY_SECONDS, "Waiting for another Nuvio job to finish.")
        try:
            auth = nuvio.refresh_access_token(connection.get_refresh_token())
            connection.set_refresh_token(auth["refresh_token"])
            connection.save(update_fields=["encrypted_refresh_token"])
            items = nuvio.fetch_watched_items(auth["access_token"], connection.nuvio_profile_id)
        except nuvio.NuvioRateLimited as e:
            nuvio_jobs.start_break(connection, e.retry_after)
            raise _ScanLater(e.retry_after, nuvio.BREAK_MESSAGE) from e
    normalized = [nuvio.normalize_history_item(item, i) for i, item in enumerate(items, start=1)]
    import_pipeline.scan_normalized_items(session, normalized)


class _ScanLater(Exception):
    """A scan that can't run now (Nuvio's break, or the account is busy):
    the session stays scanning and the scan runs again `seconds` later."""

    def __init__(self, seconds, reason):
        super().__init__(reason)
        self.seconds = seconds


# How many times a scan is put off before it is given up on.
_SCAN_LATER_TRIES = 48


def _scan_wetrakr_session(session):
    """Resumable scan - unlike _scan_trakt_session/_scan_simkl_session's
    "fetch everything in one shot" shape, a WeTrakr full history pull can
    outlast one day's request quota (see tracker/integrations/wetrakr.py's
    own module docstring, point 2), so this checkpoints between pages
    instead of fetching everything in one task invocation.

    On entry, resumes from session.source_metadata["wetrakr_cursor"]/
    ["wetrakr_raw_items"] if a previous run already paused mid-pull;
    otherwise starts fresh from page 1. Every page fetched gets appended
    to the accumulated raw-item list and the cursor saved immediately, so
    a crash or a quota pause between any two pages loses nothing already
    fetched (the accumulated list re-saving in full on every page is a
    real but accepted cost - see the plan this shipped from - bounded by
    page count, not item count, so even a very large history is at most
    a few hundred saves, not thousands).

    Only once the very last page is reached (fetch_history_page returns
    next_cursor=None) does this normalize the full accumulated list and
    hand off to the shared scan_normalized_items - exactly like every
    other source's scan function. Nothing downstream of that call (the
    actual matching/candidate-building/commit pipeline) ever needs to
    know a multi-day pause happened in between.

    The plan (free/vip/patron) is force-refreshed from GET /plan-usage
    once, only on a fresh (non-resumed) scan - see _check_wetrakr_plan's
    own docstring for why a resume reuses the already-cached reading
    instead of re-checking it on every resumed page."""
    account = ExternalAccount.objects.select_related("profile").get(
        profile=session.profile, provider=ExternalAccount.Provider.WETRAKR
    )
    client_id, client_secret = instance_config.get_wetrakr_credentials()

    resuming = "wetrakr_cursor" in session.source_metadata or "wetrakr_raw_items" in session.source_metadata
    # A fresh scan reads compact pages (up to 5,000 plays a request, SPL-64);
    # a scan paused before that update carries on with its own cursor.
    cursor = session.source_metadata.get("wetrakr_cursor") if resuming else wetrakr.first_compact_cursor()
    raw_items = session.source_metadata.get("wetrakr_raw_items", [])

    _call_with_refresh(
        account, wetrakr, client_id, client_secret,
        lambda: _check_wetrakr_plan(account, client_id, force=not resuming),
    )

    while True:
        try:
            page_items, next_cursor = _fetch_wetrakr_page_quota_checked(account, client_id, client_secret, cursor)
        except wetrakr.WeTrakrQuotaError as e:
            if e.error_code == "APP_QUOTA_EXCEEDED":
                _saturate_wetrakr_app_quota(InstanceConfig.load())
            session.source_metadata["wetrakr_cursor"] = cursor
            session.source_metadata["wetrakr_raw_items"] = raw_items
            session.source_metadata["wetrakr_pause"] = {
                "reason": e.error_code, "paused_at": timezone.now().isoformat(),
            }
            session.status = ImportSession.Status.PAUSED
            session.processed_items = len(raw_items)
            # A slow multi-day pull shouldn't be swept by expire_import_sessions
            # just because it's outlived the original 7-day IMPORT_SESSION_EXPIRY
            # (views.py) - each pause extends the runway by a fresh grace
            # window rather than disabling expiry altogether, so a session a
            # bug leaves stuck PAUSED forever still eventually gets cleaned up.
            grace = timezone.now() + timedelta(days=3)
            if session.expires_at is None or session.expires_at < grace:
                session.expires_at = grace
            session.save(update_fields=["source_metadata", "status", "processed_items", "expires_at"])
            logger.info(
                "_scan_wetrakr_session: session %s paused (%s), %d items so far",
                session.id, e.error_code, len(raw_items),
            )
            return

        raw_items.extend(page_items)
        cursor = next_cursor
        session.source_metadata["wetrakr_raw_items"] = raw_items
        session.source_metadata["wetrakr_cursor"] = cursor
        session.processed_items = len(raw_items)
        session.save(update_fields=["source_metadata", "processed_items"])
        if cursor is None:
            break

    session.source_metadata.pop("wetrakr_pause", None)
    # A compact read that went back to normal pages part way (see
    # wetrakr._compact_page) has some plays twice: keep each play once.
    unique, seen_plays = [], set()
    for item in raw_items:
        key = (item.get("type"), str(item["id"])) if item.get("id") is not None else None
        if key is not None and key in seen_plays:
            continue
        if key is not None:
            seen_plays.add(key)
        unique.append(item)
    raw_items = unique
    normalized = [wetrakr.normalize_history_item(item, i) for i, item in enumerate(raw_items, start=1)]
    import_pipeline.scan_normalized_items(session, normalized)


def _scan_tmdb_session(session):
    """TMDB has no watched-history at all (see tracker/integrations/
    tmdb_account.py's own module docstring) - first connect goes
    straight to the lists-only review path IMDb/Letterboxd's own
    watchlist-only scan already established (backup_lists/
    backup_lists_data, see _scan_imdb_session below), with zero history
    candidates ever produced - scan_normalized_items is still called
    (with an empty list) so this session reaches READY the same way
    every other source's scan does, not a special-cased shortcut."""
    account = ExternalAccount.objects.select_related("profile").get(
        profile=session.profile, provider=ExternalAccount.Provider.TMDB
    )
    api_key = instance_config.get_tmdb_api_key()
    lists_data = tmdb_account.fetch_lists(api_key, account.get_access_token(), account.tmdb_account_id)
    session.source_metadata = {
        **session.source_metadata,
        "backup_lists": backup.list_summary({"lists": lists_data}),
        "backup_lists_data": lists_data,
    }
    session.save(update_fields=["source_metadata"])
    import_pipeline.scan_normalized_items(session, [])


def _scan_mal_session(session):
    """First-connect scan - fetches the whole anime list (no
    incremental fetch exists, same as sync_mal_history above) and
    hands normalize_items' own history_items to the normal source-
    agnostic scan_normalized_items, exactly like _scan_trakt_session.
    Unlike Trakt, a MAL session can ALSO carry a plan_to_watch
    watchlist, so this stashes backup_lists/backup_lists_data too when
    there is one - same dual history-plus-lists shape
    _scan_letterboxd_session already established for a source that can
    produce both at once."""
    account = ExternalAccount.objects.select_related("profile").get(
        profile=session.profile, provider=ExternalAccount.Provider.MAL
    )
    client_id, client_secret = instance_config.get_mal_credentials()
    entries = _call_with_refresh(
        account, myanimelist, client_id, client_secret,
        lambda: myanimelist.fetch_anime_list(account.get_access_token()),
    )
    history_items, watchlist_entry = myanimelist.normalize_items(entries)
    if watchlist_entry is not None:
        session.source_metadata = {
            **session.source_metadata,
            "backup_lists": backup.list_summary({"lists": [watchlist_entry]}),
            "backup_lists_data": [watchlist_entry],
        }
        session.save(update_fields=["source_metadata"])
    import_pipeline.scan_normalized_items(session, history_items)


def _stash_anime_scan(session, entries, fallback_date=None):
    """Shared tail of the anime-list scans: normalize (resolving TMDB
    matches, read-only) and hand the history to the source-agnostic scan,
    with plan-to-watch kept as a watchlist the review page shows beside it."""
    history_items, watchlist_entry = myanimelist.normalize_items(entries, fallback_date=fallback_date)
    if watchlist_entry is not None:
        session.source_metadata = {
            **session.source_metadata,
            "backup_lists": backup.list_summary({"lists": [watchlist_entry]}),
            "backup_lists_data": [watchlist_entry],
        }
        session.save(update_fields=["source_metadata"])
    import_pipeline.scan_normalized_items(session, history_items)


def _scan_anime_list_session(session):
    """First-connect scan of an AniList / Kitsu public list."""
    account = ExternalAccount.objects.select_related("profile").get(profile=session.profile, provider=session.source)
    _stash_anime_scan(session, animelist.fetch_list(session.source, account.external_username))


def _scan_animexml_session(session):
    """A MyAnimeList-format XML export the person uploaded (see
    animelist.parse_mal_xml). The file carries no "last updated" stamp, so a
    watched entry with no start/finish date is dated the day of the import."""
    with open(session.source_metadata["path"], "rb") as f:
        entries = animelist.parse_mal_xml(f.read())
    _stash_anime_scan(session, entries, fallback_date=timezone.now())


def _scan_imdb_session(session):
    """IMDb CSV import has no live data behind it at all (see
    tracker/imdb_import.py's own module docstring) - this just reads
    back the file the upload view already validated and staged, using
    the same "path on source_metadata" convention file sources use, so
    scan_import_session's own cleanup (removes session.source_metadata
    ["path"] once scanning is done) applies here for free. "imdb_kind"
    (set by the upload view from imdb_import.detect_file_kind) picks
    which of IMDb's two export shapes this session actually is - a
    ratings export becomes real history candidates through the normal
    scan_normalized_items path; a watchlist export has no watch event
    in it at all, so it piggybacks on the exact same backup_lists/
    backup_lists_data mechanism a Spool JSON backup's own lists use
    (see import_pipeline.scan_file_import and _commit_candidates) -
    scanned with zero normalized items, reviewed as "N lists restored"
    instead of a history summary."""
    path = session.source_metadata["path"]
    kind = session.source_metadata.get("imdb_kind")
    if kind == "watchlist":
        with open(path, "rb") as f:
            entry = imdb_import.parse_watchlist(f)
        session.source_metadata = {
            **session.source_metadata,
            "backup_lists": backup.list_summary({"lists": [entry]}),
            "backup_lists_data": [entry],
        }
        session.save(update_fields=["source_metadata"])
        import_pipeline.scan_normalized_items(session, [])
    else:
        with open(path, "rb") as f:
            normalized = imdb_import.parse_ratings(f)
        import_pipeline.scan_normalized_items(session, normalized)


def _scan_letterboxd_session(session):
    """Letterboxd ZIP import - see tracker/letterboxd_import.py's own
    module docstring. Unlike IMDb's two-separate-uploads shape, one
    Letterboxd export zip can carry both watch history AND a watchlist
    at once, so this session can end up with real history candidates
    AND a lists-restore banner together - the review page already
    supports showing both (built for a Spool backup's own JSON import
    doing exactly the same thing)."""
    path = session.source_metadata["path"]
    normalized, watchlist_entry = letterboxd_import.parse_zip(path)
    if watchlist_entry is not None:
        session.source_metadata = {
            **session.source_metadata,
            "backup_lists": backup.list_summary({"lists": [watchlist_entry]}),
            "backup_lists_data": [watchlist_entry],
        }
        session.save(update_fields=["source_metadata"])
    import_pipeline.scan_normalized_items(session, normalized)


def _scan_tvtime_session(session):
    """TV Time Liberator CSV import - see tracker/tvtime_import.py's own
    module docstring. Same dual history-plus-watchlist shape
    _scan_letterboxd_session already established: episode/movie rows
    become real history candidates, and any show/movie Liberator marks
    as still-to-watch is stashed as a backup_lists/backup_lists_data
    watchlist entry."""
    path = session.source_metadata["path"]
    with open(path, "rb") as f:
        normalized, watchlist_entry = tvtime_import.parse_csv(f)
    if watchlist_entry is not None:
        session.source_metadata = {
            **session.source_metadata,
            "backup_lists": backup.list_summary({"lists": [watchlist_entry]}),
            "backup_lists_data": [watchlist_entry],
        }
        session.save(update_fields=["source_metadata"])
    import_pipeline.scan_normalized_items(session, normalized)


# session.source values with a scan implementation wired in - dispatched
# by scan_import_session below.
SCAN_HANDLERS = {
    ImportSession.Source.TRAKT: _scan_trakt_session,
    ImportSession.Source.SIMKL: _scan_simkl_session,
    ImportSession.Source.NUVIO: _scan_nuvio_session,
    ImportSession.Source.WETRAKR: _scan_wetrakr_session,
    ImportSession.Source.TMDB: _scan_tmdb_session,
    ImportSession.Source.MAL: _scan_mal_session,
    ImportSession.Source.ANILIST: _scan_anime_list_session,
    ImportSession.Source.KITSU: _scan_anime_list_session,
    ImportSession.Source.ANIMEXML: _scan_animexml_session,
    ImportSession.Source.IMDB: _scan_imdb_session,
    ImportSession.Source.LETTERBOXD: _scan_letterboxd_session,
    ImportSession.Source.TVTIME: _scan_tvtime_session,
}


@shared_task
def scan_import_session(session_id, tries=0):
    """Import Review's scan step - see import_pipeline.py's own
    docstring for why this never writes to canonical Spool state, and
    for why file sources (scan_file_import) and provider sources (this
    task fetching, then import_pipeline.scan_normalized_items) split the
    fetch/parse step but share everything after it. Dispatched right
    after the session row is created (status=SCANNING) - by views.
    import_csv_commit for a file, or oauth_callback for a first Trakt
    connection; the review page polls until this flips the session to
    READY (or FAILED). Always removes a file import's own backing temp
    file once it's been fully read (kept if scanning raises before
    parsing even starts, so a manual retry could still find it) - a
    no-op for a provider source, which has no temp file at all."""
    session = ImportSession.objects.select_related("profile").get(id=session_id)
    try:
        if session.source in import_pipeline.FILE_SOURCES:
            import_pipeline.scan_file_import(session)
        elif session.source in SCAN_HANDLERS:
            SCAN_HANDLERS[session.source](session)
        else:
            raise NotImplementedError(f"Import scan not yet implemented for source={session.source!r}")
    except _ScanLater as later:
        if tries >= _SCAN_LATER_TRIES:
            session.status = ImportSession.Status.FAILED
            session.error_message = str(later)[:500]
            session.save(update_fields=["status", "error_message"])
            return
        from . import nuvio_jobs

        # Still scanning: it carries on by itself.
        session.error_message = str(later)[:500]
        session.save(update_fields=["error_message"])
        scan_import_session.apply_async(
            args=[session_id], kwargs={"tries": tries + 1}, countdown=nuvio_jobs.hop(later.seconds + 5)
        )
        logger.info("scan_import_session: session %s put off (%s)", session_id, later)
        return
    except Exception as e:
        logger.exception("scan_import_session: session %s failed", session_id)
        session.status = ImportSession.Status.FAILED
        session.error_message = str(e)[:500]
        session.save(update_fields=["status", "error_message"])
        raise
    finally:
        path = session.source_metadata.get("path")
        if path:
            try:
                os.remove(path)
            except OSError:
                pass
    logger.info("scan_import_session: session %s ready, %d candidates", session_id, session.total_items)


@shared_task
def commit_import_session(session_id):
    """Import Review's commit step - writes only status=PENDING,
    selected=True candidates into canonical Spool state (see
    import_pipeline.commit_session's own docstring for the idempotency
    guarantee that makes a retry of this task safe). Logs a DataLog row
    on completion so the import shows up in Settings → Logs the same
    way a direct CSV commit always has."""
    session = ImportSession.objects.select_related("profile").get(id=session_id)
    try:
        import_pipeline.commit_session(session)
    except Exception as e:
        logger.exception("commit_import_session: session %s failed", session_id)
        # The FAILED save is logged (Logs + the user's notification) by
        # transfer_tracking.sync_import_session via ImportSession's post_save.
        session.status = ImportSession.Status.FAILED
        session.error_message = str(e)[:500]
        session.save(update_fields=["status", "error_message"])
        raise
    # The DataLog row and the user's notification for this import were
    # updated by the COMPLETED save itself (transfer_tracking.py).
    logger.info(
        "commit_import_session: session %s, %d imported, %d skipped, %d failed",
        session_id, session.imported_items, session.skipped_items, session.failed_items,
    )


@shared_task
def expire_import_sessions():
    """Nightly beat job (see bootstrap_periodic_tasks.py) - marks any
    SCANNING/READY/PAUSED ImportSession past its own expires_at as
    EXPIRED and discards its staging data (ImportCandidate rows + a file
    import's own temp file - see import_pipeline.discard_session), so a
    review nobody ever came back to doesn't accumulate forever. PAUSED is
    included so a WeTrakr pull stuck paused by a bug (rather than
    resuming normally via resume_paused_wetrakr_imports) still eventually
    gets cleaned up - _scan_wetrakr_session extends expires_at by a fresh
    grace window on every real pause, so a pull that's still actively
    progressing day to day never hits this, only one that's truly stuck.
    Never touches an IMPORTING/COMPLETED/CANCELLED/FAILED session
    (already finished, one way or another) or any canonical Title/
    Episode/WatchEvent data - only this session's own staging rows. Same
    idempotent-per-row pattern as prune_old_logs: safe to run on a
    session more than once, safe to re-run after a crash mid-way."""
    stale = ImportSession.objects.filter(
        status__in=(ImportSession.Status.SCANNING, ImportSession.Status.READY, ImportSession.Status.PAUSED),
        expires_at__lt=timezone.now(),
    )
    count = 0
    for session in stale:
        session.status = ImportSession.Status.EXPIRED
        session.completed_at = timezone.now()
        session.save(update_fields=["status", "completed_at"])
        import_pipeline.discard_session(session)
        count += 1
    logger.info("expire_import_sessions: expired %d stale session(s)", count)
    return count


@shared_task
def resume_paused_wetrakr_imports():
    """Runs at 00:05 UTC (see scheduling.ensure_wetrakr_resume_task) -
    just after WeTrakr's daily quota resets at UTC midnight. Finds every
    ImportSession a WeTrakr pull left PAUSED and re-dispatches
    scan_import_session for each; _scan_wetrakr_session itself detects
    the resume (its cursor/accumulated items are already in
    source_metadata) and picks up exactly where it left off. Dispatched
    directly via .delay() rather than views._dispatch_sync_task_safely's
    bounded-wait-thread helper - that one exists specifically to bound a
    request/response cycle's wait on a broker call, which doesn't apply
    here (this already runs inside a Celery worker). Same unbounded-
    sweep shape as queue_due_mdblist_refreshes, minus that one's [:200]
    cap - a single self-hosted instance isn't going to have hundreds of
    paused WeTrakr sessions at once. Paused sessions stay paused (no
    failure) while the server has no WeTrakr key."""
    if not instance_config.key_is_set("wetrakr"):
        return 0
    paused = ImportSession.objects.filter(
        source=ImportSession.Source.WETRAKR, status=ImportSession.Status.PAUSED,
    )
    count = 0
    for session in paused:
        account = ExternalAccount.objects.filter(
            profile_id=session.profile_id, provider=ExternalAccount.Provider.WETRAKR
        ).first()
        # A connection switched to "not syncing" (or gone) has no business
        # carrying on with a pull.
        if account is None or not sync_direction.allows_pull(account):
            continue
        scan_import_session.delay(session.id)
        count += 1
    logger.info("resume_paused_wetrakr_imports: resumed %d paused session(s)", count)
    return count


@shared_task
def sync_title_release(title_id, skip_tvmaze=False):
    """Per-title release sync, fanned out by sync_release_schedules
    (below) instead of being called in a loop there - each call does one
    blocking TMDB request (see release_sync.sync_title_releases), so
    fanning out lets Celery's own worker concurrency
    (CELERY_WORKER_CONCURRENCY) process a household's titles in
    parallel instead of serializing every one of them inside a single
    task. Silently no-ops if the title's gone by the time this runs
    (e.g. a rare merge/dedupe race) rather than erroring the task.

    skip_tvmaze: see sync_release_schedules' own bulk /updates/shows
    check below - decided once, up front, per title, rather than each
    fanned-out task independently re-checking (and re-requesting) the
    same bulk endpoint.

    Also re-validates completion (completion.resync_completed_profiles)
    for this exact title - see that function's own docstring for why:
    sync_show_completion only runs on a fresh watch action, so a show
    marked COMPLETED earlier stays marked that way even once TMDB
    reports more episodes later, with nothing to catch that until this
    same nightly pass. titles_needing_release_sync already includes
    every title with any WatchProgress row (COMPLETED included), so
    this doesn't widen what gets touched on a given run, just what
    happens once it's here."""
    try:
        title = Title.objects.get(pk=title_id)
    except Title.DoesNotExist:
        return 0
    # 0.215.0: the release schedule is TMDB's own answer, never a saved
    # copy's (tmdb_copies.py); a 404 for the title itself is noted.
    with tmdb.real_answers(), tmdb.track_not_found() as gone:
        touched = release_sync.sync_title_releases(title, skip_tvmaze=skip_tvmaze)
    if gone:
        from . import tmdb_copies

        ref = tmdb_copies.tmdb_ref(title)
        if ref:
            tmdb_copies.note_base_paths(gone, {ref: title})
    completion.resync_completed_profiles(title)
    return touched


@shared_task
def other_source_refresh(key):
    """0.215.2 (other_sources.py): the first fetch of another episode list,
    queued when the show's page is opened and nothing is saved yet."""
    from . import other_sources

    source = other_sources.by_key(key)
    return other_sources.refresh(source) if source else "unknown"


@shared_task
def capture_tmdb_copy(title_id):
    """0.215.0 (tmdb_copies.py): a title page was viewed and its copy is
    missing or due - saved from what the page loaded, asking TMDB only for
    what isn't cached."""
    from . import tmdb_copies

    title = Title.objects.filter(pk=title_id).first()
    if title is None or title.tmdb_removed_on or not tmdb_copies.enabled():
        return "skipped"
    return tmdb_copies.build(title, network=True)


@shared_task
def tmdb_copies_nightly():
    """0.215.0 (tmdb_copies.py): notices titles TMDB removed, looks at
    removed ones again, refreshes and adds copies, deletes unneeded ones.
    One run at a time."""
    from django.core.cache import cache

    from . import tmdb_copies

    if not cache.add(tmdb_copies.NIGHTLY_LOCK, 1, 6 * 3600):
        return "already running"
    try:
        # 0.215.2: other episode lists first; they need neither TMDB nor the copy switch.
        from . import other_sources

        try:
            other_sources.nightly()
        except Exception:
            logger.exception("Refreshing the other episode lists failed")
        stats = tmdb_copies.nightly()
    finally:
        cache.delete(tmdb_copies.NIGHTLY_LOCK)
    return stats


@shared_task
def fill_title_after_click(title_id, season=None):
    """0.211.0: a click saves at once, answering from TMDB's cache only (views._cache_only_click);
    what wasn't cached is fetched here afterwards - the title's details and the season, plus the
    names and runtimes of episodes saved without them."""
    from .models import Episode

    title = Title.objects.filter(pk=title_id).first()
    tmdb_id = title and (title.external_ids or {}).get("tmdb")
    if not tmdb_id:
        return 0
    kind = "movie" if title.media_type == "movie" else "tv"
    tmdb.get_full_details(kind, tmdb_id)
    if kind != "tv" or season is None:
        return 1
    data = tmdb.get_season_details(tmdb_id, season) or {}
    filled = 0
    for ep in data.get("episodes") or []:
        changes = {}
        row = Episode.objects.filter(title=title, season=season, episode=ep.get("episode_number")).first()
        if row is None:
            continue
        if not row.name and ep.get("name"):
            changes["name"] = ep["name"]
        if not row.runtime_minutes and ep.get("runtime"):
            changes["runtime_minutes"] = ep["runtime"]
        if changes:
            Episode.objects.filter(pk=row.pk).update(**changes)
            filled += 1
    return filled


def _log_system_datalog(action, item_count, imported_titles=None, detail=""):
    """Shared tail of every nightly beat job below that logs its own run
    to DataLog (see _system_profile's own docstring for the "no acting
    profile" attribution) - same shape reclassify_anime_titles already
    uses, factored out once a second/third/fourth/fifth task needed the
    exact same few lines. A no-op (not an error) when there's no owner
    profile yet to attach the row to."""
    profile = _system_profile()
    if profile is None:
        return
    DataLog.objects.create(
        profile=profile,
        action=action,
        status=DataLog.Status.SUCCESS,
        item_count=item_count,
        detail=detail,
        imported_titles=(imported_titles or [])[:IMPORTED_TITLES_LOG_CAP],
    )


@shared_task
def sync_release_schedules():
    """Nightly beat job (see bootstrap_periodic_tasks.py) - queues a
    sync_title_release task for every title anyone in the household is
    watching, has planned/completed, or has on a watchlist, so a renewed
    show or a now-dated movie shows up on Calendar without the user
    re-visiting its detail page. Only dispatches here rather than syncing
    in a loop - a large library making N blocking TMDB calls serially in
    one task could run long enough to threaten the 30-minute gap before
    generate_release_notifications. Instance-wide, not per-account - no
    SyncLog row (that model is Trakt/Simkl-account-shaped), logged to
    DataLog instead (see _log_system_datalog) so Settings > Logs shows
    what got queued, not just the usual task logger.

    Also makes ONE tvmaze.get_updates(since="day") call up front - the
    cheap bulk "what changed today" check (see tvmaze.py's own module
    docstring) - and uses it to decide, per title, whether this run's
    TVmaze episode-time fetch can be skipped (see
    release_sync._sync_tv_release's skip_tvmaze param): a title whose
    cached TVmaze show either isn't in today's updates at all, or is
    there with the same timestamp already cached, has nothing new to
    fetch. Doing this once here rather than letting every fanned-out
    sync_title_release task independently call the same bulk endpoint
    keeps this to one extra request regardless of library size. A
    TVmaze outage/empty response just means nothing gets skipped this
    run (tvmaze.get_updates already swallows its own failures into {}),
    never that the TMDB-based sync below is blocked by it."""
    titles = list(selectors.titles_needing_release_sync().select_related("tvmaze_cache"))
    updates = tvmaze.get_updates(since="day")
    for title in titles:
        skip = False
        cache = getattr(title, "tvmaze_cache", None)
        if cache is not None and cache.tvmaze_id is not None:
            current_ts = updates.get(str(cache.tvmaze_id))
            if current_ts is None or current_ts == cache.last_update_timestamp:
                skip = True
            else:
                cache.last_update_timestamp = current_ts
                cache.save(update_fields=["last_update_timestamp"])
        sync_title_release.delay(title.id, skip_tvmaze=skip)
    logger.info("sync_release_schedules: queued %d title(s) for release sync", len(titles))
    _log_system_datalog(DataLog.Action.RELEASE_SYNC, len(titles), [t.name for t in titles])
    return len(titles)


@shared_task
def generate_release_notifications():
    """Nightly beat job (see bootstrap_periodic_tasks.py), scheduled right
    after sync_release_schedules so a freshly-synced release is already
    in ReleaseSchedule by the time this scans it - see
    tracker/notifications.py for the actual eligibility/dedupe logic."""
    labels = []
    created = notifications.generate_release_notifications(labels_out=labels)
    created += notifications.generate_digital_release_notifications(labels_out=labels)
    logger.info("generate_release_notifications: %d notification(s) created", created)
    _log_system_datalog(DataLog.Action.RELEASE_NOTIFICATIONS, created, labels)
    # Q4: the nightly pass also awards badges whose counts moved without a new watch
    # (release sync and backfills change title data, not the history).
    from . import badges

    badges.refresh_all()
    return created


@shared_task
def generate_watchlist_stale_notifications():
    """Nightly beat job (see bootstrap_periodic_tasks.py) - see
    tracker/notifications.py for the actual age/cooldown logic."""
    labels = []
    created = notifications.generate_watchlist_stale_notifications(labels_out=labels)
    logger.info("generate_watchlist_stale_notifications: %d notification(s) created", created)
    _log_system_datalog(DataLog.Action.WATCHLIST_STALE, created, labels)
    return created


@shared_task
def apply_anilist_air_times():
    """Nightly beat job, after the release sync: exact air times from AniList
    for anime rows that only have a date - see anilist_times.py."""
    from . import anilist_times

    stats = anilist_times.run()
    logger.info("apply_anilist_air_times: %(timed)d of %(rows)d row(s) timed, %(requests)d request(s)", stats)
    _log_system_datalog(
        DataLog.Action.RELEASE_SYNC, stats["timed"],
        detail=f"AniList air times: {stats['timed']} of {stats['rows']} anime releases, {stats['requests']} request(s)",
    )
    return stats["timed"]


@shared_task
def check_streaming_availability():
    """Nightly beat job: "X is now on Netflix" - see streaming_alerts.py for
    which titles, how often and who hears about it."""
    from . import streaming_alerts

    labels = []
    created, stats = streaming_alerts.run(labels_out=labels)
    logger.info(
        "check_streaming_availability: %d notification(s), %d title(s), %d title + %d catalog request(s), %d failed",
        created, stats["titles"], stats["title_requests"], stats["catalog_requests"], stats["failed"],
    )
    _log_system_datalog(
        DataLog.Action.STREAMING_CHECK, created, labels,
        detail=f"{stats['titles']} titles checked, {stats['title_requests'] + stats['catalog_requests']} TMDB lookups",
    )
    return created


@shared_task
def generate_wrapped_recaps(now=None):
    """Hourly beat job (0.219.0; daily before): on the 1st at 09:00 in each
    profile's own time zone, the month that just ended (and in January the
    year) is made and announced - "Your December is ready". Safe to run any
    number of times: a period with a recap is never made twice, and one
    missed because the worker was down is made on the next run. Periods
    that came due before 0.219.0 was installed get nothing, except December
    2026 and 2026, which are made again once (see wrapped.service)."""
    from .models import Profile
    from .wrapped import service

    now = now or timezone.now()
    since_update = service.update_time()
    made = 0
    for profile in Profile.objects.filter(wrapped_recaps_enabled=True):
        try:
            made += service.make_due_recaps(profile, now, since_update)
        except Exception:
            logger.exception("generate_wrapped_recaps: profile %s failed", profile.id)
    pruned = service.prune_expired()
    logger.info("generate_wrapped_recaps: %d recap(s) made, %d expired removed", made, pruned)
    return made


@shared_task
def check_for_new_version():
    """Nightly beat job (see bootstrap_periodic_tasks.py) - see
    tracker/update_check.py for the actual fetch/compare logic. Only
    owner profiles get notified (Profile.is_owner / user.is_superuser) -
    a household member has no way to actually perform an upgrade, so
    telling them about one is just noise they can't act on. Notification
    dedupes on its own message text (which embeds the version), so
    re-running this every night while the same newer version remains
    unactioned doesn't spam a fresh row each time."""
    latest = update_check.refresh_latest_version()
    if latest is None:
        _log_system_datalog(DataLog.Action.UPDATE_CHECK, 0, detail=f"Already on the latest (v{version.APP_VERSION}).")
        return 0
    message = f"Spool v{latest} is available (you're on v{version.APP_VERSION})."
    created = 0
    for profile in Profile.objects.filter(user__is_superuser=True):
        _, made = notifications.notify(
            profile, Notification.Kind.SYSTEM_UPDATE, lookup={"message": message}
        )
        created += made
    logger.info("check_for_new_version: v%s available, %d notification(s) created", latest, created)
    _log_system_datalog(DataLog.Action.UPDATE_CHECK, created, detail=f"v{latest} available.")
    return created


@shared_task
def send_push_notification(notification_id):
    """Dispatched by apps.py's post_save signal on Notification - the
    one place that actually calls tracker/push.py's send(), so a bad or
    revoked Apprise URL just logs a warning here and moves on rather
    than retrying forever or raising into Celery/Sentry - this is
    best-effort delivery, not a guaranteed-delivery queue; the in-app
    bell row is still there either way. Re-checks push_notifications_enabled/
    push_notification_urls here too, not just at dispatch time - a
    profile could have turned push off, or the Notification/profile
    could be gone entirely, in the window between the signal firing and
    this actually running."""
    try:
        note = Notification.objects.select_related("profile").get(id=notification_id)
    except Notification.DoesNotExist:
        return
    profile = note.profile
    # Two independent channels behind the same Push tick-box: Apprise
    # (Discord/Telegram/...) and the browsers/apps the profile subscribed.
    # One failing never skips the other.
    if notifications.push_wanted(profile, note.kind):
        ok = push.send(profile, title=note.get_kind_display(), message=note.message, url=note.link or None)
        if not ok:
            logger.warning("send_push_notification: delivery failed for notification %s", notification_id)
    if notifications.web_push_wanted(profile, note.kind):
        try:
            web_push.send_to_profile(
                profile, note.get_kind_display(), note.message, url=note.link or None, tag=f"n{note.id}"
            )
        except Exception:
            logger.warning("send_push_notification: web push failed for notification %s", notification_id, exc_info=True)


@shared_task
def reclassify_anime_titles():
    """Nightly beat job (see bootstrap_periodic_tasks.py) - wraps the
    reclassify_anime_titles management command (see its own docstring)
    so a TV title materialized before its anime status was known gets
    promoted to MediaType.ANIME on its own, instead of staying
    misclassified until an admin re-runs the command by hand. Logged to
    DataLog via _log_system_datalog so the result shows up in Settings >
    Logs the same way every other maintenance action does, not just
    Celery's own worker log."""
    result = {}
    call_command("reclassify_anime_titles", stdout=StringIO(), result_sink=result)
    reclassified = result["reclassified"]
    logger.info("reclassify_anime_titles: %d/%d titles reclassified", len(reclassified), result["total"])
    _log_system_datalog(DataLog.Action.RECLASSIFY_ANIME, len(reclassified), reclassified)
    return result


def _run_backfill_command(data_log_id, command_name):
    """Shared body for run_backfill_posters/genres/completion below - each
    just wraps its own already-existing management command (see
    tracker/management/commands/), dispatched from Settings' Maintenance
    tab (views.run_maintenance_task) instead of run from a shell, because
    each one makes one TMDB call per title with a deliberate throttle and
    can run past a normal request's timeout for a real library. The
    DataLog row is created by the view *before* dispatch (so "started" is
    visible in the Logs tab immediately) - this only ever updates it."""
    log = DataLog.objects.get(pk=data_log_id)
    buf = StringIO()
    try:
        call_command(command_name, stdout=buf)
    except Exception as e:
        log.status = DataLog.Status.FAILED
        log.error_message = str(e)[:500]
        log.save(update_fields=["status", "error_message"])
        raise
    output = buf.getvalue().strip()
    log.status = DataLog.Status.SUCCESS
    log.detail = output.splitlines()[-1][:255] if output else ""
    log.save(update_fields=["status", "detail"])


@shared_task
def run_backfill_posters(data_log_id):
    _run_backfill_command(data_log_id, "backfill_posters")


@shared_task
def run_backfill_genres(data_log_id):
    _run_backfill_command(data_log_id, "backfill_genres")


@shared_task
def run_backfill_completion(data_log_id):
    _run_backfill_command(data_log_id, "backfill_completion")


@shared_task
def fill_imdb_ids(profile_id, data_log_id):
    """Looks up the missing IMDb ids of one profile's titles on TMDB (SPL-55),
    off the request: one request per title, each title once."""
    from .exports import imdb_ids
    from .models import DataLog, Profile

    log = DataLog.objects.filter(id=data_log_id).first()
    profile = Profile.objects.filter(id=profile_id).first()
    if log is None or profile is None:
        return
    try:
        counts = imdb_ids.fill(profile)
    except Exception as exc:
        DataLog.objects.filter(id=log.id).update(
            status=DataLog.Status.FAILED, error_message=f"{exc.__class__.__name__}: {exc}"[:500], finished_at=timezone.now()
        )
        raise
    detail = f"{counts['found']} found, {counts['none']} with none on TMDB"
    if counts["failed"]:
        detail += f", {counts['failed']} could not be checked"
    DataLog.objects.filter(id=log.id).update(
        status=DataLog.Status.FAILED if counts["stopped"] else DataLog.Status.SUCCESS,
        detail=detail[:255],
        error_message="TMDB did not answer; try again later." if counts["stopped"] else "",
        finished_at=timezone.now(),
    )


@shared_task
def build_export(job_id):
    """Builds one large export (an ExportJob) and tells the person where it
    is, with what it holds and what it leaves out."""
    from . import exports, notifications
    from .models import DataLog, ExportJob, Notification

    job = ExportJob.objects.select_related("profile").filter(id=job_id).first()
    if job is None or job.status != ExportJob.Status.QUEUED:
        return
    job.status = ExportJob.Status.RUNNING
    job.save(update_fields=["status"])
    label = exports.FORMAT_LABELS[job.fmt]
    try:
        name, result_summary, result = exports.build_to_file(job.profile, job.fmt)
    except Exception as exc:
        job.status, job.error, job.finished_at = ExportJob.Status.FAILED, exc.__class__.__name__, timezone.now()
        job.save(update_fields=["status", "error", "finished_at"])
        DataLog.objects.filter(id=job.data_log_id).update(
            status=DataLog.Status.FAILED, error_message=f"{exc.__class__.__name__}: {exc}"[:500], finished_at=timezone.now()
        )
        text = f"Your {label} export could not be built."
        link = None
        raise
    else:
        # Cancelled while it was being built (views.cancel_export_job): drop
        # the file and leave the job as the person left it.
        if ExportJob.objects.filter(id=job.id, status=ExportJob.Status.FAILED).exists():
            import os

            try:
                os.remove(os.path.join(exports.EXPORT_DIR, name))
            except OSError:
                pass
            return
        done, counted = result_summary["done"], result_summary["counted"]
        job.status, job.file_name, job.finished_at = ExportJob.Status.READY, name, timezone.now()
        job.summary = {"done": done, "counted": counted, "left_out": exports.left_out_text(result_summary)}
        job.save(update_fields=["status", "file_name", "finished_at", "summary"])
        DataLog.objects.filter(id=job.data_log_id).update(
            status=DataLog.Status.SUCCESS,
            item_count=sum(result.exported.get(k, 0) for k in ("history", "rewatches", "movie_ratings", "show_ratings", "season_ratings", "watchlist", "lists")),
            detail=f"{label} ZIP ({done} of {counted} kinds of data)"[:255],
            finished_at=timezone.now(),
        )
        text = f"Your {label} export is ready: {done} of {counted} kinds of data. {job.summary['left_out']}"
        link = reverse("export_job_download", args=[job.id])
    finally:
        exports.prune_expired()
        note = Notification.objects.filter(id=job.notification_id).first() if job.notification_id else None
        if note is not None:
            update = {"message": text[:255], "read": not note.in_app, "created_at": timezone.now()}
            if link:
                update["link"] = link
            Notification.objects.filter(id=note.id).update(**update)
            notifications.dispatch_push(Notification.objects.get(id=note.id))


@shared_task
def rebuild_badges(profile_id):
    """Recount one profile's badges off the request path: queued by
    badges.ensure_fresh_in_background when a full page finds them out of date.
    Rechecks first - another run, or the badges page itself, may have got there
    before this one started."""
    from . import badges

    try:
        profile = Profile.objects.filter(pk=profile_id).first()
        if profile is not None:
            badges.ensure_fresh(profile)
    finally:
        badges.release_rebuild_slot(profile_id)


@shared_task
def run_due_backups():
    """Hourly beat job (see bootstrap_periodic_tasks.py) - queues a
    run_scheduled_backup for every enabled BackupDestination whose next
    daily/weekly/monthly backup is due (backup_destinations.is_due)."""
    from .backup_destinations import is_due
    from .models import BackupDestination

    queued = 0
    now = timezone.now()
    for destination in BackupDestination.objects.filter(enabled=True):
        # A Google Drive/Dropbox destination whose OAuth app was removed from
        # this server skips quietly (no failed log, no notification) until a
        # key is set again. "Back up now" still reports the problem.
        if not instance_config.key_is_set(destination.kind):
            continue
        if is_due(destination, now):
            run_scheduled_backup.delay(destination.id)
            queued += 1
    return queued


@shared_task
def run_scheduled_backup(destination_id, notify=False):
    """One backup to one destination - from run_due_backups, or (notify=
    True) Settings' "Back up now"/first backup, which also gets a
    notification that turns into the result. Shows as running in Logs
    and on the import/export page while it works (transfer_tracking.py)."""
    from . import backup_destinations, transfer_tracking
    from .models import BackupDestination

    destination = BackupDestination.objects.select_related("profile").filter(id=destination_id).first()
    if destination is None:
        return False
    previous_error = destination.last_error
    log, note = transfer_tracking.start_backup(destination, notify=notify)
    try:
        ok, message = backup_destinations.run_backup(destination)
    except Exception as exc:
        ok, message = False, f"Unexpected error: {exc.__class__.__name__}"
        destination.last_error = message
        destination.save(update_fields=["last_error"])
        logger.exception("run_scheduled_backup: destination %s crashed", destination_id)
    transfer_tracking.finish_backup(destination, log, ok, message, note=note, previous_error=previous_error)
    logger.info("run_scheduled_backup: destination %s (%s) -> %s", destination_id, destination.kind, "ok" if ok else message)
    return ok


@shared_task
def prune_old_logs():
    """Nightly beat job (see bootstrap_periodic_tasks.py) - deletes
    SyncLog/DataLog rows older than InstanceConfig.log_retention_days.
    A no-op when that's unset (the default - "keep forever"). Deliberately
    never touches AdminAuditLogEntry - see that field's own comment on
    InstanceConfig for why. Uses started_at/created_at (when the row was
    written), not any completion time, so a long-stuck RUNNING row still
    ages out eventually instead of being retained forever by an
    unreachable finished_at."""
    retention_days = InstanceConfig.load().log_retention_days
    if not retention_days:
        return 0
    cutoff = timezone.now() - timedelta(days=retention_days)
    deleted_sync = SyncLog.objects.filter(started_at__lt=cutoff).delete()[0]
    # Runs after the delete above, so this row itself is never at risk of
    # being swept up by the same pass.
    deleted_data = DataLog.objects.filter(created_at__lt=cutoff).delete()[0]
    total = deleted_sync + deleted_data
    logger.info("prune_old_logs: removed %d log entries older than %d days", total, retention_days)
    _log_system_datalog(
        DataLog.Action.LOG_RETENTION, total,
        detail=f"{deleted_sync} sync + {deleted_data} data log row(s) older than {retention_days}d removed.",
    )
    return total


def _system_profile():
    """Attaches a DataLog row raised from a background task with no
    requesting user (quota-pause/failure rows, the nightly anime
    reclassification summary, ...) to the instance owner - the same "no
    specific user" convention _settings_page_context's own
    other_owner_exists check relies on elsewhere in this app."""
    return Profile.objects.filter(user__is_superuser=True).order_by("pk").first()


def _roll_mdblist_quota(cfg):
    """Rolls InstanceConfig's self-tracked daily counter over to today/0 the
    first time it's checked past UTC midnight - no separate reset job
    needed. Mutates cfg in place; caller saves."""
    today = timezone.now().date()
    if cfg.mdblist_quota_date != today:
        cfg.mdblist_quota_date = today
        cfg.mdblist_quota_count = 0


def _mdblist_quota_ok(cfg):
    """Whether there's still budget for one more request, after rolling the
    counter over. Also treats MDBList's own last-seen X-RateLimit-Remaining
    as a backstop - if that ever reported 0, pause regardless of our own
    count."""
    if cfg.mdblist_rate_limit_remaining == 0:
        return False
    return cfg.mdblist_quota_count < django_settings.MDBLIST_QUOTA_PAUSE_AT


def _log_mdblist_quota_pause(cfg, profile):
    today = timezone.now().date()
    if cfg.mdblist_quota_pause_logged_date == today:
        return
    cfg.mdblist_quota_pause_logged_date = today
    if profile is not None:
        DataLog.objects.create(
            profile=profile,
            action=DataLog.Action.MDBLIST_REFRESH,
            provider="mdblist",
            status=DataLog.Status.FAILED,
            detail=f"Paused for the day - {cfg.mdblist_quota_count}/{django_settings.MDBLIST_QUOTA_PAUSE_AT} requests used.",
        )
    logger.info("fetch_mdblist_ratings: quota paused for the day (%d requests used)", cfg.mdblist_quota_count)


def _classify_next_refresh(release_date_str, vote_count, ratings):
    """Tiered refresh schedule (see the plan/README) - a title's next
    next_refresh_at depends on its release recency and popularity, not a
    flat TTL, so a long-since-settled older title isn't refetched nearly
    as often as an upcoming or newly-released one. Checked in this order
    (not the table's row order) so a title that's both newly released and
    low-vote-count gets the tighter "newly released" cadence, not the
    looser "obscure" one."""
    now = timezone.now()
    if not ratings:
        return now + timedelta(days=django_settings.MDBLIST_REFRESH_NOT_FOUND_DAYS)

    release_date = None
    if release_date_str:
        try:
            release_date = date.fromisoformat(release_date_str)
        except ValueError:
            release_date = None

    if release_date is not None:
        if release_date > now.date():
            return now + timedelta(days=django_settings.MDBLIST_REFRESH_UPCOMING_DAYS)
        if (now.date() - release_date).days <= django_settings.MDBLIST_NEWLY_RELEASED_DAYS:
            return now + timedelta(days=django_settings.MDBLIST_REFRESH_NEW_DAYS)

    if vote_count is not None and vote_count < django_settings.MDBLIST_OBSCURE_VOTE_THRESHOLD:
        return now + timedelta(days=django_settings.MDBLIST_REFRESH_OBSCURE_DAYS)

    return now + timedelta(days=django_settings.MDBLIST_REFRESH_OLDER_DAYS)


@shared_task
def fetch_mdblist_ratings(title_id, force=False):
    """Populates/refreshes TitleRatingsCache for one title - queued lazily
    by views._mdblist_ratings_context the first time a title is actually
    viewed, or by queue_due_mdblist_refreshes once its next_refresh_at has
    passed. Never called synchronously from a request - see that view's
    own comment for why. force=True (the admin "Refresh now" action) skips
    the quota gate but still spends/records a real request."""
    try:
        title = Title.objects.get(pk=title_id)
    except Title.DoesNotExist:
        return

    tmdb_id = title.external_ids.get("tmdb")
    if not tmdb_id:
        return

    if not instance_config.key_is_set("mdblist"):
        # No MDBList key: skip quietly - no FAILED DataLog, no quota spent.
        # Leaves a short-retry row (like the quota pause below) so the title
        # page's self-poll stops and the hourly sweep tries again later.
        TitleRatingsCache.objects.get_or_create(
            title=title, defaults={"next_refresh_at": timezone.now() + timedelta(hours=6)}
        )
        return

    cfg = InstanceConfig.load()
    _roll_mdblist_quota(cfg)
    if not force and not _mdblist_quota_ok(cfg):
        _log_mdblist_quota_pause(cfg, _system_profile())
        cfg.save(update_fields=["mdblist_quota_date", "mdblist_quota_count", "mdblist_quota_pause_logged_date"])
        # Still leaves a (fetch_attempted=False) row behind if this title
        # has never been cached at all - views.title_rating_pills_partial
        # self-polls while no row exists yet, and quota being paused for
        # the rest of the day shouldn't turn that into an infinite poll.
        # A short retry (not the full tier) picks it back up once quota
        # allows again, same as the rate_limited/error branch below.
        TitleRatingsCache.objects.get_or_create(
            title=title, defaults={"next_refresh_at": timezone.now() + timedelta(hours=1)}
        )
        return
    cfg.save(update_fields=["mdblist_quota_date", "mdblist_quota_count"])

    tmdb_media_type = tmdb.media_type_for(title)
    details = tmdb.get_full_details(tmdb_media_type, tmdb_id) or {}
    release_date_str = details.get("release_date") or details.get("first_air_date")
    vote_count = details.get("vote_count")

    result = mdblist.fetch_ratings(tmdb_media_type, tmdb_id)

    cfg.mdblist_quota_count += 1
    if result["remaining"] is not None:
        cfg.mdblist_rate_limit_remaining = result["remaining"]
    cfg.save(update_fields=["mdblist_quota_count", "mdblist_rate_limit_remaining"])

    now = timezone.now()
    if result["status"] in ("ok", "not_found"):
        TitleRatingsCache.objects.update_or_create(
            title=title,
            defaults={
                "ratings": result["ratings"],
                "fetch_attempted": True,
                "last_fetched_at": now,
                "next_refresh_at": _classify_next_refresh(release_date_str, vote_count, result["ratings"]),
            },
        )
        return

    # rate_limited/error - record the attempt and retry soon, but don't
    # clobber an existing good payload with an empty one.
    profile = _system_profile()
    if profile is not None:
        DataLog.objects.create(
            profile=profile,
            action=DataLog.Action.MDBLIST_REFRESH,
            provider="mdblist",
            status=DataLog.Status.FAILED,
            detail=f"{result['status']} fetching ratings for {title}"[:255],
        )
    cache, _ = TitleRatingsCache.objects.get_or_create(title=title)
    cache.fetch_attempted = True
    cache.next_refresh_at = now + timedelta(hours=6)
    cache.save(update_fields=["fetch_attempted", "next_refresh_at"])


@shared_task
def fetch_preview_mdblist_ratings(tmdb_kind, tmdb_id):
    """fetch_mdblist_ratings for a title with no local row yet (an untracked
    preview page): populates PreviewRatingsCache for this TMDB kind + id,
    spending the same daily MDBList quota. Queued by
    views._preview_mdblist_context, which re-queues it once next_refresh_at
    has passed. Skips quietly (no quota spent) while no MDBList key is set."""
    if not instance_config.key_is_set("mdblist"):
        PreviewRatingsCache.objects.get_or_create(
            tmdb_kind=tmdb_kind, tmdb_id=tmdb_id, defaults={"next_refresh_at": timezone.now() + timedelta(hours=6)}
        )
        return
    cfg = InstanceConfig.load()
    _roll_mdblist_quota(cfg)
    if not _mdblist_quota_ok(cfg):
        _log_mdblist_quota_pause(cfg, _system_profile())
        cfg.save(update_fields=["mdblist_quota_date", "mdblist_quota_count", "mdblist_quota_pause_logged_date"])
        PreviewRatingsCache.objects.get_or_create(
            tmdb_kind=tmdb_kind, tmdb_id=tmdb_id, defaults={"next_refresh_at": timezone.now() + timedelta(hours=1)}
        )
        return
    cfg.save(update_fields=["mdblist_quota_date", "mdblist_quota_count"])

    details = tmdb.get_full_details(tmdb_kind, tmdb_id) or {}
    release_date_str = details.get("release_date") or details.get("first_air_date")
    result = mdblist.fetch_ratings(tmdb_kind, tmdb_id)

    cfg.mdblist_quota_count += 1
    if result["remaining"] is not None:
        cfg.mdblist_rate_limit_remaining = result["remaining"]
    cfg.save(update_fields=["mdblist_quota_count", "mdblist_rate_limit_remaining"])

    now = timezone.now()
    if result["status"] in ("ok", "not_found"):
        PreviewRatingsCache.objects.update_or_create(
            tmdb_kind=tmdb_kind,
            tmdb_id=tmdb_id,
            defaults={
                "ratings": result["ratings"],
                "fetch_attempted": True,
                "last_fetched_at": now,
                "next_refresh_at": _classify_next_refresh(release_date_str, details.get("vote_count"), result["ratings"]),
            },
        )
        return
    # rate_limited/error: record the attempt, retry soon, keep any good payload
    cache, _ = PreviewRatingsCache.objects.get_or_create(tmdb_kind=tmdb_kind, tmdb_id=tmdb_id)
    cache.fetch_attempted = True
    cache.next_refresh_at = now + timedelta(hours=6)
    cache.save(update_fields=["fetch_attempted", "next_refresh_at"])


@shared_task
def queue_due_mdblist_refreshes():
    """Hourly beat job (see scheduling.ensure_mdblist_refresh_task) - only
    ever queues titles whose own next_refresh_at has actually passed,
    never a scan-everything-on-a-timer sweep. Capped per run so one sweep
    can't itself blow the daily quota; whatever's left over gets picked up
    on the next hourly run. Queues nothing while no MDBList key is set."""
    if not instance_config.key_is_set("mdblist"):
        return 0
    due_ids = TitleRatingsCache.objects.filter(next_refresh_at__lte=timezone.now()).values_list(
        "title_id", flat=True
    )[:200]
    count = 0
    for title_id in due_ids:
        fetch_mdblist_ratings.delay(title_id)
        count += 1
    return count


@shared_task
def fetch_fanart_images(title_id, force=False):
    """Populates/refreshes TitleFanartCache for one title - queued lazily
    by views._fanart_context the first time its detail page is actually
    viewed, or by queue_due_fanart_refreshes once its next_refresh_at has
    passed. Never called synchronously from a request, same reasoning as
    fetch_mdblist_ratings above - this makes a real network call (and, for
    a TV/anime title with no tvdb_id resolved yet, two). force=True (the
    admin "Refresh now" action, if ever added) re-fetches regardless of
    next_refresh_at. No quota gate - Fanart.tv has no documented day-scale
    quota, just the 429 backoff already handled inside fanart.py itself."""
    try:
        title = Title.objects.get(pk=title_id)
    except Title.DoesNotExist:
        return

    tmdb_id = title.external_ids.get("tmdb")
    if not tmdb_id:
        return

    api_key = instance_config.get_fanart_api_key()
    if not api_key:
        # No key configured - still leaves a fetch_attempted=False row
        # behind so this doesn't get re-dispatched on every single view
        # of this title; a key added later needs queue_due_fanart_refreshes'
        # own sweep (or another view, once this row's cheap "try again
        # soon" window below has passed) to pick it up.
        TitleFanartCache.objects.update_or_create(
            title=title, defaults={"next_refresh_at": timezone.now() + timedelta(hours=6)}
        )
        return

    tmdb_media_type = tmdb.media_type_for(title)
    if tmdb_media_type == "movie":
        images = fanart.extract_movie_images(fanart.get_movie_images(api_key, tmdb_id))
    else:
        tvdb_id = tmdb.get_tv_external_ids(tmdb_id)["tvdb_id"]
        images = (
            fanart.extract_show_images(fanart.get_show_images(api_key, tvdb_id))
            if tvdb_id
            else {"clearlogo_url": None, "clearart_url": None, "backdrop_url": None, "season_banners": {}}
        )

    TitleFanartCache.objects.update_or_create(
        title=title,
        defaults={
            "clearlogo_url": images.get("clearlogo_url") or "",
            "clearart_url": images.get("clearart_url") or "",
            "backdrop_url": images.get("backdrop_url") or "",
            "season_banners": images.get("season_banners") or {},
            "fetch_attempted": True,
            "last_fetched_at": timezone.now(),
            "next_refresh_at": timezone.now() + timedelta(days=django_settings.FANART_REFRESH_DAYS),
        },
    )


@shared_task
def fetch_preview_fanart_images(tmdb_kind, tmdb_id):
    """fetch_fanart_images for a title with no local row yet (an untracked
    preview page): populates PreviewFanartCache for this TMDB kind + id.
    Queued by views._preview_fanart_context, which also re-queues it once
    next_refresh_at has passed. Never called inline from a request."""
    next_refresh = timezone.now() + timedelta(hours=6)
    api_key = instance_config.get_fanart_api_key()
    if not api_key:
        # No key: leave a fetch_attempted=False row so views don't re-queue
        # on every load; they retry once this short window has passed.
        PreviewFanartCache.objects.update_or_create(
            tmdb_kind=tmdb_kind, tmdb_id=tmdb_id, defaults={"next_refresh_at": next_refresh}
        )
        return

    if tmdb_kind == "movie":
        images = fanart.extract_movie_images(fanart.get_movie_images(api_key, tmdb_id))
    else:
        tvdb_id = tmdb.get_tv_external_ids(tmdb_id)["tvdb_id"]
        images = (
            fanart.extract_show_images(fanart.get_show_images(api_key, tvdb_id))
            if tvdb_id
            else {"clearlogo_url": None, "clearart_url": None, "backdrop_url": None, "season_banners": {}}
        )
    PreviewFanartCache.objects.update_or_create(
        tmdb_kind=tmdb_kind,
        tmdb_id=tmdb_id,
        defaults={
            "clearlogo_url": images.get("clearlogo_url") or "",
            "clearart_url": images.get("clearart_url") or "",
            "backdrop_url": images.get("backdrop_url") or "",
            "season_banners": images.get("season_banners") or {},
            "fetch_attempted": True,
            "last_fetched_at": timezone.now(),
            "next_refresh_at": timezone.now() + timedelta(days=django_settings.FANART_REFRESH_DAYS),
        },
    )


@shared_task
def queue_due_fanart_refreshes():
    """Daily beat job (see scheduling.ensure_fanart_refresh_task) - only
    ever queues titles whose own next_refresh_at has actually passed,
    same shape as queue_due_mdblist_refreshes above, just on a daily
    rather than hourly cadence since Fanart's own FANART_REFRESH_DAYS
    default (30 days) is measured in weeks, not days."""
    due_ids = TitleFanartCache.objects.filter(next_refresh_at__lte=timezone.now()).values_list(
        "title_id", flat=True
    )[:200]
    count = 0
    for title_id in due_ids:
        fetch_fanart_images.delay(title_id)
        count += 1
    return count


# --------------------------------------------------------------------
# WeTrakr quota bookkeeping
#
# Two independent self-tracked daily counters, same lazy-rollover-on-read
# idiom as _roll_mdblist_quota above - rolled to today/0 the first time
# either is checked past UTC midnight, no dedicated reset job:
#   - ExternalAccount.wetrakr_quota_count: this one connected user's own
#     requests today, checked against their free-plan ceiling.
#   - InstanceConfig.wetrakr_app_quota_count: every connected account's
#     requests today, combined, checked against the whole app's shared
#     ceiling (WeTrakr enforces both independently - see
#     tracker/integrations/wetrakr.py's own module docstring).
# Unlike MDBList, there's no X-RateLimit-Remaining-style header to use as
# a backstop (WeTrakr's API has none) - these proactive checks are the
# only line of defense before a live 429, so _scan_wetrakr_session and
# sync_wetrakr_history both call them before every request, not just on
# a failure.
# --------------------------------------------------------------------


def _roll_wetrakr_account_quota(account):
    """Mutates account in place; caller saves."""
    today = timezone.now().date()
    if account.wetrakr_quota_date != today:
        account.wetrakr_quota_date = today
        account.wetrakr_quota_count = 0


def _roll_wetrakr_app_quota(cfg):
    """Mutates cfg in place; caller saves."""
    today = timezone.now().date()
    if cfg.wetrakr_app_quota_date != today:
        cfg.wetrakr_app_quota_date = today
        cfg.wetrakr_app_quota_count = 0


def _wetrakr_account_budget_ok(account):
    """VIP/patron accounts are never proactively paused here - WeTrakr
    doesn't publish their real daily ceiling, so guessing one and pausing
    against it risks cutting off headroom the account actually has. Only
    a free-plan account (whose 1000/day WeTrakr does publish) gets
    self-paced, and with a safety margin (WETRAKR_FREE_QUOTA_PAUSE_AT)
    below that, not the exact number."""
    if (account.wetrakr_sync_state or {}).get("quota_low_on") == timezone.now().date().isoformat():
        return False
    if account.wetrakr_plan in ("vip", "patron"):
        return True
    return account.wetrakr_quota_count < django_settings.WETRAKR_FREE_QUOTA_PAUSE_AT


def _wetrakr_app_budget_ok(cfg):
    return cfg.wetrakr_app_quota_count < django_settings.WETRAKR_APP_QUOTA_PAUSE_AT


def _record_wetrakr_request(account, cfg):
    """Call once per actual outbound WeTrakr HTTP request (after rolling
    both counters over) - increments and saves both the per-account and
    the app-wide counter together, since every WeTrakr request this app
    makes spends from both budgets at once. Passed as wetrakr.py's
    on_request callback (see that module's _request docstring) so a
    CONCURRENCY_LIMIT retry - a second real request for what looks like
    one call from here - gets counted too, not just the first attempt."""
    account.wetrakr_quota_count += 1
    account.save(update_fields=["wetrakr_quota_date", "wetrakr_quota_count"])
    cfg.wetrakr_app_quota_count += 1
    cfg.save(update_fields=["wetrakr_app_quota_date", "wetrakr_app_quota_count"])


# A per-minute window this close to empty waits for its reset (capped) before
# the next request, instead of running into a 429 (SPL-64).
_WETRAKR_MINUTE_LOW = 2
_WETRAKR_MINUTE_WAIT_CAP = 30


def _note_wetrakr_limits(account, cfg, resp):
    """Reads the limits WeTrakr sends back with every answer (see
    wetrakr.limits_from_headers) and slows down before they run out: the
    account's own day (X-Quota-Remaining, X-App-User-Quota-Remaining) at or
    under WETRAKR_QUOTA_HEADROOM pauses this account's WeTrakr syncs until the
    next UTC day, whatever its plan; the app key's day (X-App-Quota-Remaining)
    pauses every account, like a live APP_QUOTA_EXCEEDED; an almost empty
    per-minute window (RateLimit-Remaining) waits for RateLimit-Reset."""
    headers = getattr(resp, "headers", None)
    if not isinstance(headers, Mapping):
        return
    limits = wetrakr.limits_from_headers(headers)
    if not limits:
        return
    headroom = django_settings.WETRAKR_QUOTA_HEADROOM
    own = [limits[k] for k in ("user_remaining", "app_user_remaining") if k in limits]
    if own and min(own) <= headroom:
        state = dict(account.wetrakr_sync_state or {})
        today = timezone.now().date().isoformat()
        if state.get("quota_low_on") != today:
            state["quota_low_on"] = today
            account.wetrakr_sync_state = state
            account.save(update_fields=["wetrakr_sync_state"])
    if limits.get("app_remaining") is not None and limits["app_remaining"] <= headroom:
        _saturate_wetrakr_app_quota(cfg)
    if limits.get("minute_remaining") is not None and limits["minute_remaining"] <= _WETRAKR_MINUTE_LOW:
        wait = min(max(limits.get("minute_reset", 1), 0), _WETRAKR_MINUTE_WAIT_CAP)
        if wait:
            logger.info("WeTrakr: per-minute window nearly used, waiting %ss", wait)
            time.sleep(wait)


def _saturate_wetrakr_app_quota(cfg):
    """Called when a live APP_QUOTA_EXCEEDED 429 comes back - pins the
    app-wide counter at its pause threshold immediately, so every other
    connected account's next proactive _wetrakr_app_budget_ok check also
    stops, rather than each one individually re-discovering the same
    shared exhaustion one 429 at a time."""
    _roll_wetrakr_app_quota(cfg)
    cfg.wetrakr_app_quota_count = max(cfg.wetrakr_app_quota_count, django_settings.WETRAKR_APP_QUOTA_PAUSE_AT)
    cfg.save(update_fields=["wetrakr_app_quota_date", "wetrakr_app_quota_count"])


def _ensure_wetrakr_budget(account, cfg):
    """Rolls both counters over if needed, then raises WeTrakrQuotaError
    if either is already exhausted - called right before every real
    WeTrakr request (plan check, each history page) so the proactive
    stop happens before spending the request, not just after discovering
    the account was already over via a live 429."""
    _roll_wetrakr_account_quota(account)
    _roll_wetrakr_app_quota(cfg)
    if not _wetrakr_account_budget_ok(account):
        account.save(update_fields=["wetrakr_quota_date", "wetrakr_quota_count"])
        raise wetrakr.WeTrakrQuotaError("QUOTA_EXCEEDED", "WeTrakr account daily quota reached")
    if not _wetrakr_app_budget_ok(cfg):
        cfg.save(update_fields=["wetrakr_app_quota_date", "wetrakr_app_quota_count"])
        raise wetrakr.WeTrakrQuotaError("APP_QUOTA_EXCEEDED", "WeTrakr app-wide daily quota reached")


def _fetch_wetrakr_page_quota_checked(account, client_id, client_secret, cursor, start_at=None):
    """The one place that actually calls wetrakr.fetch_history_page -
    both _scan_wetrakr_session's resumable loop and sync_wetrakr_history's
    in-memory loop call this per page, so a pre-request budget check and
    accurate post-request accounting (every real request counted,
    including an internal CONCURRENCY_LIMIT retry - see wetrakr.py's
    _request docstring) happen in exactly one place rather than being
    reimplemented - and potentially drifting out of sync - per caller.
    Wrapped in _call_with_refresh for the same 401-triggers-a-refresh
    handling every other WeTrakr/Trakt/Simkl fetch already gets."""
    cfg = InstanceConfig.load()
    _ensure_wetrakr_budget(account, cfg)

    def fetch():
        return wetrakr.fetch_history_page(
            account.get_access_token(), client_id, cursor=cursor, start_at=start_at,
            on_request=lambda: _record_wetrakr_request(account, cfg),
            on_response=lambda resp: _note_wetrakr_limits(account, cfg, resp),
        )

    return _call_with_refresh(account, wetrakr, client_id, client_secret, fetch)


def _wetrakr_call(account, client_id, client_secret, fn, *args, **kwargs):
    """Any other WeTrakr read, budget-checked, counted and limit-aware like
    _fetch_wetrakr_page_quota_checked."""
    cfg = InstanceConfig.load()
    _ensure_wetrakr_budget(account, cfg)

    def call():
        return fn(
            account.get_access_token(), client_id, *args,
            on_request=lambda: _record_wetrakr_request(account, cfg),
            on_response=lambda resp: _note_wetrakr_limits(account, cfg, resp),
            **kwargs,
        )

    return _call_with_refresh(account, wetrakr, client_id, client_secret, call)


def _wetrakr_must_stop(exc):
    """A WeTrakr error the lighter sync must not turn into a full read: a
    used-up limit (the sync pauses and carries on later) or a sign-in
    problem."""
    if isinstance(exc, wetrakr.WeTrakrQuotaError):
        return True
    response = getattr(exc, "response", None)
    return isinstance(exc, requests.HTTPError) and response is not None and response.status_code in (401, 403)


def _wetrakr_parse(value):
    from django.utils.dateparse import parse_datetime

    if not value:
        return None
    try:
        parsed = parse_datetime(str(value))
    except ValueError:
        return None
    if parsed is not None and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, dt_timezone.utc)
    return parsed


def _wetrakr_iso(moment):
    return moment.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _wetrakr_known_titles(entries):
    """{("movie"|"show", wetrakr id): Title} for the journal entries' titles
    Spool already has (a movie also by its TMDB id; an episode entry names
    only its show's WeTrakr id)."""
    from .models import Title, external_ids_q

    known = {}
    for entry in entries:
        if entry.get("type") == "movie":
            key, tmdb_id = ("movie", entry.get("id")), (entry.get("ids") or {}).get("tmdb")
        elif entry.get("type") == "episode":
            key, tmdb_id = ("show", entry.get("media_id")), None
        else:
            continue
        if key[1] is None or key in known:
            continue
        title = Title.objects.filter(external_ids_q({"wetrakr": str(key[1])})).first()
        if title is None and tmdb_id:
            title = Title.objects.filter(external_ids_q({"tmdb": str(tmdb_id), "tmdb_kind": "movie"})).first()
        if title is not None:
            known[key] = title
    return known


def _check_wetrakr_plan(account, client_id, force=False):
    """Refreshes account.wetrakr_plan from GET /plan-usage. Cached for
    about a day (routine sync just lets the cache ride), but force=True
    (used at the start of every new Import Review scan) always re-checks
    regardless of cache age - the whole point of checking plan at all is
    knowing the real budget before a potentially-large first pull, so a
    stale "free" reading from before the user upgraded (or vice versa)
    would be exactly the wrong moment to trust a day-old cache."""
    if not force and account.wetrakr_plan_checked_at:
        if timezone.now() - account.wetrakr_plan_checked_at < timedelta(days=1):
            return account.wetrakr_plan
    cfg = InstanceConfig.load()
    _ensure_wetrakr_budget(account, cfg)
    usage = wetrakr.get_plan_usage(
        account.get_access_token(), client_id, on_request=lambda: _record_wetrakr_request(account, cfg),
        on_response=lambda resp: _note_wetrakr_limits(account, cfg, resp),
    )
    account.wetrakr_plan = usage.get("plan") or ""
    account.wetrakr_plan_checked_at = timezone.now()
    account.save(update_fields=["wetrakr_plan", "wetrakr_plan_checked_at"])
    return account.wetrakr_plan


@shared_task
def warm_auth_artwork():
    """Q25: fill TMDB's first trending page into the cache when the sign-in
    page and the 404 found it empty (views._queue_auth_artwork_warm), so the
    next visit has artwork. The pages themselves only ever read the cache."""
    from .integrations import tmdb

    for media_type in ("movie", "tv"):
        try:
            tmdb.discover(media_type, "trending", page=1, page_size=1)
        except Exception:
            logger.warning("Sign-in artwork warm-up failed for %s", media_type, exc_info=True)


# --- Content warnings (DoesTheDogDie) -------------------------------------
# Only ever queued because a person clicked (see tracker/content_warnings.py);
# never from beat, imports or syncs. The cleanup sends nothing.


@shared_task
def fetch_content_warnings(kind, tmdb_id, renew=False, waited_after_429=False):
    from . import content_warnings

    try:
        content_warnings.run_lookup(kind, tmdb_id, renew=renew)
    except content_warnings.Wait as wait:
        if wait.from_429 and waited_after_429:
            content_warnings.give_up_after_429(kind, tmdb_id, renew)
            return
        # Over the per-minute limit: wait in the queue, don't fail.
        fetch_content_warnings.apply_async(
            args=[kind, tmdb_id, renew, waited_after_429 or wait.from_429], countdown=wait.seconds
        )


@shared_task
def fetch_content_warning_topics(renew=False, waited_after_429=False):
    from . import content_warnings

    try:
        content_warnings.run_topics(renew=renew)
    except content_warnings.Wait as wait:
        if wait.from_429 and waited_after_429:
            row = content_warnings.ContentWarningTopicList.objects.filter(pk=content_warnings.TOPIC_LIST_PK)
            if renew:
                row.update(renewing_since=None)
            else:
                row.filter(status="pending").update(status="error", error_code="rate_limit_exceeded", pending_since=None)
            return
        fetch_content_warning_topics.apply_async(args=[renew, waited_after_429 or wait.from_429], countdown=wait.seconds)


@shared_task
def cleanup_content_warnings():
    from . import content_warnings

    return content_warnings.cleanup()


@shared_task
def fill_title_details():
    """0.214.0 (title_details.py): one batch of title details, then the
    next batch a few seconds later until nothing is left. One chain at a
    time (a cache lock); started after an update, after an import and every
    night. A restart just loses the queued next batch - the nightly run (or
    the next start) carries on where the titles say it stopped."""
    from django.core.cache import cache

    from . import title_details

    if not cache.add(title_details.LOCK_KEY, 1, title_details.LOCK_SECONDS):
        return "already running"
    more = False
    try:
        title_details.flag_time_unknown()
        try:
            checked, found, ids = title_details.run_batch()
        except title_details.TmdbUnavailable:
            logger.warning("fill_title_details: TMDB gave nothing for a whole batch; trying again later")
            return "tmdb unavailable"
        title_details.recount_quietly(ids)
        more = checked > 0 and title_details.pending().exists()
        return f"{found}/{checked} titles"
    finally:
        cache.delete(title_details.LOCK_KEY)
        if more:
            fill_title_details.apply_async(countdown=5)

