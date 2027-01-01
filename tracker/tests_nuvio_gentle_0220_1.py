"""0.220.1: Nuvio's empty answers to writes, and being gentle with Nuvio
(a break after a 429, one job per account, pauses, kept preview reads).
Against the fake Nuvio only."""
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from . import nuvio_jobs, nuvio_push, nuvio_watchlist, tasks
from .integrations import nuvio
from .models import NuvioConnection, PushedItem, PushRecord, SyncLog, WatchEvent, WatchList, WatchListItem
from .tests_nuvio_0220 import NuvioBase

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "nuvio-gentle-0220-1"}}


class EmptyAnswerTests(NuvioBase):
    """Nuvio's write functions answer 2xx with an empty body."""

    def test_the_fake_answers_writes_with_an_empty_body(self):
        with self.fake.patched():
            token = nuvio_push.open_session(self.connection)
            import requests

            resp = requests.post(f"{nuvio._base()}/rest/v1/rpc/sync_push_library_items", headers=nuvio._auth_headers(token),
                                 json={"p_profile_id": 1, "p_items": [], "p_origin_client_id": "spool-x"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"")

    def test_an_empty_answer_to_a_history_send_is_a_success(self):
        self.watch(self.movie)
        with self.fake.patched():
            self.assertEqual(tasks.send_nuvio_history(self.profile.id), 1)
        self.assertEqual(SyncLog.objects.get(direction="push").status, SyncLog.Status.SUCCESS)
        self.assertEqual(PushRecord.objects.get(provider="nuvio").status, PushRecord.Status.SENT)

    def test_an_empty_answer_to_a_watchlist_send_is_a_success(self):
        NuvioConnection.objects.filter(pk=self.connection.pk).update(send_watchlist=True, watchlist_confirmed_at=timezone.now())
        watchlist = WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        WatchListItem.objects.create(watchlist=watchlist, title=self.movie)
        with self.fake.patched():
            self.assertEqual(tasks.send_nuvio_watchlist(self.profile.id), 1)
        log = SyncLog.objects.get(direction="list")  # 0.221.0: the Watchlist part's own kind
        self.assertEqual(log.status, SyncLog.Status.SUCCESS)
        self.assertNotIn("Expecting value", log.error_message)
        self.assertIn(("tt0137523", "movie"), self.fake.library(1))

    def test_a_read_with_an_empty_body_stays_an_error(self):
        real = self.fake._answer

        def empty_read(url, **kw):
            status, data = real(url, **kw)
            return (status, None) if url.endswith("sync_pull_watched_items") else (status, data)

        with self.fake.patched(), mock.patch.object(self.fake, "_answer", side_effect=empty_read):
            token = nuvio_push.open_session(self.connection)
            with self.assertRaises(nuvio.NuvioEmptyAnswer):
                nuvio.fetch_watched_items(token, 1)


class SentBeforeTheAnswerCouldBeReadTests(NuvioBase):
    """What 0.220.0 sent while failing on the empty answer is in Nuvio:
    the next run finds it there, remembers it as sent, sends nothing twice."""

    def test_watchlist_titles_already_in_the_library_are_marked_sent(self):
        NuvioConnection.objects.filter(pk=self.connection.pk).update(send_watchlist=True, watchlist_confirmed_at=timezone.now())
        watchlist = WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        WatchListItem.objects.create(watchlist=watchlist, title=self.movie)
        WatchListItem.objects.create(watchlist=watchlist, title=self.show)
        # Arrived in Nuvio, though 0.220.0 logged the send as failed.
        self.fake.add_library(1, "tt0137523", "movie", "Glass Harbour", status="plantowatch", added_at=5)
        self.fake.add_library(1, "tmdb:1399", "series", "Kestrel Point", status="plantowatch", added_at=6)
        with self.fake.patched():
            self.assertEqual(tasks.send_nuvio_watchlist(self.profile.id), 0)
            tasks.send_nuvio_watchlist(self.profile.id)
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])
        self.assertEqual(
            set(PushedItem.objects.filter(provider="nuvio").values_list("status", flat=True)), {PushRecord.Status.SENT}
        )
        self.assertEqual(PushedItem.objects.filter(provider="nuvio").count(), 2)

    def test_history_already_in_nuvio_is_marked_sent(self):
        self.watch(self.movie)
        self.fake.add_watched(1, "tt0137523", "movie", 1000, title="Glass Harbour")
        with self.fake.patched():
            self.assertEqual(tasks.send_nuvio_history(self.profile.id), 0)
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])
        record = PushRecord.objects.get(provider="nuvio")
        self.assertEqual((record.status, record.detail), (PushRecord.Status.SENT, "already in Nuvio"))


@override_settings(CACHES=LOCMEM)
class BreakTests(NuvioBase):
    """A 429: stop, a break of at least 15 minutes (or Retry-After), carry
    on once afterwards from the same place. No loop."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def two_watches(self):
        self.watch(self.movie)
        self.watch(self.show, self.episode())

    def test_a_429_on_the_watchlist_after_the_history_read_pauses_only_the_watchlist(self):
        # As seen with 0.220.0 on a real server: the scheduled run read the
        # history, then sync_pull_library (the Watchlist part) got a 429,
        # which went to Sentry as an unhandled HTTPError.
        NuvioConnection.objects.filter(pk=self.connection.pk).update(
            sync_direction="pull", send_watchlist=True, watchlist_confirmed_at=timezone.now())
        watchlist = WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        WatchListItem.objects.create(watchlist=watchlist, title=self.show)
        self.fake.add_watched(1, "tt0137523", "movie", 1_700_000_000_000)
        self.fake.limit_next["sync_pull_library"] = None
        with self.fake.patched(), mock.patch.object(tasks.sync_nuvio_history, "apply_async") as later, \
                self.assertNoLogs(level="ERROR"):
            self.assertEqual(tasks.sync_nuvio_history(self.profile.id), 0)  # no exception
        # The history stays saved.
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile, source="nuvio").count(), 1)
        self.assertEqual(SyncLog.objects.get(direction="pull").status, SyncLog.Status.SUCCESS)
        # The Watchlist send is paused, and carries on once, later.
        push = SyncLog.objects.get(direction="list")  # 0.221.0: the Watchlist part's own kind
        self.assertEqual(push.status, SyncLog.Status.PAUSED)
        self.assertEqual(push.error_message, nuvio.BREAK_MESSAGE)
        self.assertTrue(nuvio_jobs.break_until(self.connection))
        later.assert_called_once()
        self.assertGreaterEqual(later.call_args.kwargs["countdown"], nuvio.MIN_BREAK_SECONDS)
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])

    def send_with_a_429_on_the_second_batch(self, retry_after=None):
        real_push = nuvio.push_watched_items
        calls = []

        def push(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                self.fake.limit_next["sync_push_watched_items"] = retry_after
            return real_push(*args, **kwargs)

        with self.fake.patched(), mock.patch.object(nuvio_push, "BATCH", 1), \
                mock.patch("tracker.integrations.nuvio.push_watched_items", side_effect=push), \
                mock.patch.object(tasks.send_nuvio_history, "apply_async") as later:
            result = tasks.send_nuvio_history(self.profile.id, self.seen())
        return result, later

    def test_a_429_stops_logs_a_break_and_carries_on_once_later(self):
        self.two_watches()
        result, later = self.send_with_a_429_on_the_second_batch()
        self.assertEqual(result, 0)
        log = SyncLog.objects.get(direction="push")
        self.assertEqual(log.status, SyncLog.Status.PAUSED)  # not a red failure
        self.assertEqual(log.error_message, "Nuvio asked for a break, Spool carries on later.")
        self.assertEqual(PushRecord.objects.filter(provider="nuvio").count(), 1)  # the first batch went
        later.assert_called_once()
        self.assertEqual(later.call_args.kwargs["args"], [self.profile.id, self.seen()])
        self.assertGreaterEqual(later.call_args.kwargs["countdown"], 15 * 60)
        self.assertTrue(nuvio_jobs.break_until(self.connection))

    def test_after_the_break_it_sends_only_the_rest(self):
        self.two_watches()
        self.send_with_a_429_on_the_second_batch()
        cache.clear()  # the break is over
        with self.fake.patched():
            tasks.send_nuvio_history(self.profile.id)
        sent = [item for write in self.fake.writes("sync_push_watched_items") for item in write["p_items"]]
        self.assertEqual(len(sent), 2)  # one each time, none twice
        self.assertEqual(len(self.fake.watched(1)), 2)
        self.assertEqual(PushRecord.objects.filter(provider="nuvio", status=PushRecord.Status.SENT).count(), 2)

    def test_a_longer_retry_after_is_kept_and_waited_out_in_hops(self):
        import time

        self.two_watches()
        _result, later = self.send_with_a_429_on_the_second_batch(retry_after=7200)
        self.assertGreater(nuvio_jobs.break_until(self.connection), time.time() + 7000)
        # Never queued further than the broker's hour: the hop only checks.
        self.assertEqual(later.call_args.kwargs["countdown"], nuvio_jobs.MAX_COUNTDOWN)
        kwargs = later.call_args.kwargs["kwargs"]
        # The hop's mark lapses just before it runs (as its time passes).
        cache.delete(f"nuvio:resume:{tasks.send_nuvio_history.name}:{self.connection.pk}:{kwargs['go_ahead']}")
        writes = len(self.fake.writes("sync_push_watched_items"))
        with self.fake.patched(), mock.patch.object(tasks.send_nuvio_history, "apply_async") as hop:
            tasks.send_nuvio_history(*later.call_args.kwargs["args"], **kwargs)
        hop.assert_called_once()  # the next hop, no request
        self.assertLessEqual(hop.call_args.kwargs["countdown"], nuvio_jobs.MAX_COUNTDOWN)
        self.assertEqual(len(self.fake.writes("sync_push_watched_items")), writes)
        self.assertEqual(len(self.fake.watched(1)), 1)

    def test_a_shorter_retry_after_still_waits_15_minutes(self):
        self.two_watches()
        _result, later = self.send_with_a_429_on_the_second_batch(retry_after=10)
        self.assertEqual(later.call_args.kwargs["countdown"], 15 * 60 + 5)

    def test_retry_after_as_a_date(self):
        from email.utils import format_datetime

        resp = mock.Mock(headers={"Retry-After": format_datetime(timezone.now() + timezone.timedelta(hours=2), usegmt=True)})
        self.assertGreater(nuvio._retry_after(resp), 7000)

    def test_a_429_on_the_sign_in_refresh_is_a_break_too(self):
        self.watch(self.movie)
        self.fake.limit_next["token"] = None
        with self.fake.patched(), mock.patch.object(tasks.send_nuvio_history, "apply_async") as later:
            tasks.send_nuvio_history(self.profile.id)
        self.assertEqual(SyncLog.objects.get(direction="push").status, SyncLog.Status.PAUSED)
        later.assert_called_once()
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])

    def test_a_break_in_the_read_stops_the_rest_of_the_sync(self):
        NuvioConnection.objects.filter(pk=self.connection.pk).update(sync_direction="both", push_confirmed_at=timezone.now())
        self.watch(self.movie)
        self.fake.limit_next["sync_pull_watched_items"] = None
        with self.fake.patched(), mock.patch.object(tasks.sync_nuvio_history, "apply_async") as later:
            tasks.sync_nuvio_history(self.profile.id)
        self.assertEqual(list(SyncLog.objects.values_list("direction", "status")), [("pull", SyncLog.Status.PAUSED)])
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])
        later.assert_called_once()

    def test_a_put_off_send_is_dropped_when_its_go_ahead_changed(self):
        NuvioConnection.objects.filter(pk=self.connection.pk).update(sync_direction="push", push_confirmed_at=timezone.now())
        self.two_watches()
        _result, later = self.send_with_a_429_on_the_second_batch()
        kwargs = later.call_args.kwargs["kwargs"]
        cache.clear()  # the break is over
        # Meanwhile sending was switched off (its go-ahead goes with it).
        NuvioConnection.objects.filter(pk=self.connection.pk).update(sync_direction="pull", push_confirmed_at=None)
        writes = len(self.fake.writes("sync_push_watched_items"))
        with self.fake.patched():
            self.assertEqual(tasks.send_nuvio_history(*later.call_args.kwargs["args"], **kwargs), 0)
        self.assertEqual(len(self.fake.writes("sync_push_watched_items")), writes)

    def test_a_put_off_send_with_an_unchanged_go_ahead_goes(self):
        self.two_watches()
        _result, later = self.send_with_a_429_on_the_second_batch()
        cache.clear()
        with self.fake.patched():
            tasks.send_nuvio_history(*later.call_args.kwargs["args"], **later.call_args.kwargs["kwargs"])
        self.assertEqual(len(self.fake.watched(1)), 2)

    def test_runs_during_the_break_ask_nothing_and_carry_on_once(self):
        nuvio_jobs.start_break(self.connection, 900)
        self.watch(self.movie)
        with self.fake.patched(), mock.patch.object(tasks.send_nuvio_history, "apply_async") as later:
            tasks.send_nuvio_history(self.profile.id)
            tasks.send_nuvio_history(self.profile.id)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(SyncLog.objects.exists())  # no line per skipped run
        later.assert_called_once()  # a send confirmed meanwhile still goes, once


@override_settings(CACHES=LOCMEM)
class OneJobPerAccountTests(NuvioBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def test_a_second_job_for_the_same_account_waits(self):
        self.watch(self.movie)
        with nuvio_jobs.job(self.connection) as free:
            self.assertTrue(free)
            with self.fake.patched(), mock.patch.object(tasks.send_nuvio_history, "apply_async") as later:
                self.assertEqual(tasks.send_nuvio_history(self.profile.id), 0)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(later.call_args.kwargs["kwargs"]["tries"], 1)
        self.assertEqual(later.call_args.kwargs["kwargs"]["go_ahead"], tasks._nuvio_go_ahead(self.connection, "history"))
        self.assertEqual(later.call_args.kwargs["countdown"], nuvio_jobs.BUSY_RETRY_SECONDS)

    def test_two_spool_profiles_on_one_nuvio_account_share_it(self):
        from django.contrib.auth.models import User

        from .models import Profile

        other = Profile.objects.create(user=User.objects.create_user("other", password="pw-for-tests-only"), display_name="B")
        second = NuvioConnection.objects.create(profile=other, email=" A@X.com ", nuvio_profile_id=2)
        with nuvio_jobs.job(self.connection) as free:
            self.assertTrue(free)
            with nuvio_jobs.job(second) as also_free:
                self.assertFalse(also_free)
        with nuvio_jobs.job(second) as free_again:
            self.assertTrue(free_again)  # released after the first

    def test_it_gives_up_after_a_few_tries(self):
        with nuvio_jobs.job(self.connection):
            with mock.patch.object(tasks.send_nuvio_history, "apply_async") as later:
                tasks.send_nuvio_history(self.profile.id, tries=nuvio_jobs.BUSY_RETRIES)
        later.assert_not_called()


@override_settings(CACHES=LOCMEM)
class GentlePreviewTests(NuvioBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def test_opening_the_preview_twice_reads_nuvio_once(self):
        self.watch(self.movie)
        with self.fake.patched():
            self.client.get(reverse("nuvio_send_preview"))
            calls = len(self.fake.calls)
            resp = self.client.get(reverse("nuvio_send_preview"))
        self.assertEqual(len(self.fake.calls), calls)
        self.assertEqual(resp.context["preview"]["to_send"], 1)

    def test_the_watchlist_preview_too(self):
        NuvioConnection.objects.filter(pk=self.connection.pk).update(send_watchlist=True)
        with self.fake.patched():
            self.client.get(reverse("nuvio_watchlist_preview"))
            calls = len(self.fake.calls)
            self.client.get(reverse("nuvio_watchlist_preview"))
        self.assertEqual(len(self.fake.calls), calls)

    def test_a_send_always_reads_afresh_and_forgets_the_kept_read(self):
        self.watch(self.movie)
        with self.fake.patched():
            self.client.get(reverse("nuvio_send_preview"))
            # Meanwhile it arrives in Nuvio another way: the send sees it.
            self.fake.add_watched(1, "tt0137523", "movie", 1000)
            self.assertEqual(nuvio_push.send(NuvioConnection.objects.get(pk=self.connection.pk))[0], 0)
            before = len(self.fake.calls)
            resp = self.client.get(reverse("nuvio_send_preview"))
        self.assertGreater(len(self.fake.calls), before)
        self.assertEqual(resp.context["preview"]["to_send"], 0)

    def test_a_kept_read_is_for_one_sign_in_only(self):
        with self.fake.patched():
            nuvio_push.preview(self.connection)
            NuvioConnection.objects.filter(pk=self.connection.pk).update(nuvio_profile_id=2)
            before = len(self.fake.calls)
            nuvio_push.preview(NuvioConnection.objects.get(pk=self.connection.pk))
        self.assertGreater(len(self.fake.calls), before)

    def test_a_429_on_the_preview_is_a_break_not_an_error(self):
        self.fake.limit_next["sync_pull_watched_items"] = None
        with self.fake.patched():
            resp = self.client.get(reverse("nuvio_send_preview"), follow=True)
        texts = [(m.level_tag, str(m)) for m in resp.context["messages"]]
        self.assertIn(("info", "Nuvio asked for a break, Spool carries on later."), texts)
        self.assertTrue(nuvio_jobs.break_until(self.connection))
        with self.fake.patched():
            before = len(self.fake.calls)
            self.client.get(reverse("nuvio_send_preview"))
        self.assertEqual(len(self.fake.calls), before)  # nothing asked during the break

    def test_the_card_says_so_during_a_break(self):
        nuvio_jobs.start_break(self.connection, 900)
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, "Nuvio asked for a break, Spool carries on later.")
        cache.clear()
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertNotContains(resp, "Nuvio asked for a break")


@override_settings(CACHES=LOCMEM)
class BusyAndScanTests(NuvioBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def test_a_preview_waits_while_a_job_uses_the_account(self):
        with nuvio_jobs.job(self.connection):
            with self.fake.patched():
                resp = self.client.get(reverse("nuvio_send_preview"), follow=True)
        self.assertEqual(self.fake.calls, [])
        self.assertIn("Nuvio is busy with another Spool job", " ".join(str(m) for m in resp.context["messages"]))

    def scan_session(self):
        from .models import ImportSession

        return ImportSession.objects.create(profile=self.profile, source="nuvio", status=ImportSession.Status.SCANNING)

    def test_a_429_during_the_import_scan_waits_and_carries_on(self):
        from .models import ImportSession

        session = self.scan_session()
        self.fake.add_watched(1, "tt0137523", "movie", 1000, title="Glass Harbour")
        self.fake.limit_next["sync_pull_watched_items"] = None
        with self.fake.patched(), mock.patch.object(tasks.scan_import_session, "apply_async") as later:
            tasks.scan_import_session(session.id)
        session.refresh_from_db()
        self.assertEqual(session.status, ImportSession.Status.SCANNING)  # not failed
        self.assertEqual(session.error_message, "Nuvio asked for a break, Spool carries on later.")
        self.assertGreaterEqual(later.call_args.kwargs["countdown"], 15 * 60)
        self.assertTrue(nuvio_jobs.break_until(self.connection))
        cache.clear()  # the break is over
        with self.fake.patched(), mock.patch("tracker.integrations.nuvio._get_or_create_title", return_value=self.movie):
            tasks.scan_import_session(session.id, **later.call_args.kwargs["kwargs"])
        session.refresh_from_db()
        self.assertEqual(session.status, ImportSession.Status.READY)

    def test_the_scan_waits_for_another_job_on_the_account(self):
        session = self.scan_session()
        with nuvio_jobs.job(self.connection), self.fake.patched(), \
                mock.patch.object(tasks.scan_import_session, "apply_async") as later:
            tasks.scan_import_session(session.id)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(later.call_args.kwargs["countdown"], nuvio_jobs.BUSY_RETRY_SECONDS + 5)

    def test_a_scan_put_off_too_often_is_given_up(self):
        from .models import ImportSession

        session = self.scan_session()
        nuvio_jobs.start_break(self.connection, 900)
        with mock.patch.object(tasks.scan_import_session, "apply_async") as later:
            tasks.scan_import_session(session.id, tries=tasks._SCAN_LATER_TRIES)
        later.assert_not_called()
        session.refresh_from_db()
        self.assertEqual(session.status, ImportSession.Status.FAILED)


class PauseBetweenBatchesTests(NuvioBase):
    @override_settings(NUVIO_PAUSE_SECONDS=0.5)
    def test_a_short_pause_between_batches(self):
        self.watch(self.movie)
        self.watch(self.show, self.episode())
        self.watch(self.show, self.episode())
        with self.fake.patched(), mock.patch.object(nuvio_push, "BATCH", 1), \
                mock.patch("tracker.integrations.nuvio.time.sleep") as sleep:
            nuvio_push.send(self.connection)
        self.assertEqual(len(self.fake.writes("sync_push_watched_items")), 3)
        self.assertEqual([c.args for c in sleep.call_args_list], [(0.5,), (0.5,)])

    @override_settings(NUVIO_PAUSE_SECONDS=0.5)
    def test_and_between_pages(self):
        for n in range(3):
            self.fake.add_watched(1, f"tt000000{n}", "movie", 1000 + n)
        with self.fake.patched(), mock.patch("tracker.integrations.nuvio.time.sleep") as sleep:
            token = nuvio_push.open_session(self.connection)
            self.assertEqual(len(nuvio.fetch_watched_items(token, 1, page_size=1)), 3)
        self.assertEqual(len(sleep.call_args_list), 3)  # before pages 2, 3 and the empty 4th

    def test_none_in_tests_by_default(self):
        with mock.patch("tracker.integrations.nuvio.time.sleep") as sleep:
            nuvio.pause()
        sleep.assert_not_called()
