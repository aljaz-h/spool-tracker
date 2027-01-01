"""0.221.0: one Nuvio sign-in per run. The parts of one scheduled run share
the access token the first part got; every part still checks the sign-in
and the go-ahead under the row lock. Against the fake Nuvio only."""
from unittest import mock

from django.utils import timezone

from . import nuvio_push, tasks
from .integrations import nuvio
from .models import NuvioConnection, WatchList, WatchListItem
from .tests_nuvio_0220 import NuvioBase


class OneSignInPerRunTests(NuvioBase):
    def setUp(self):
        super().setUp()
        NuvioConnection.objects.filter(pk=self.connection.pk).update(
            sync_direction="both", push_confirmed_at=timezone.now(),
            send_watchlist=True, watchlist_confirmed_at=timezone.now(),
        )
        watchlist = WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        WatchListItem.objects.create(watchlist=watchlist, title=self.show)
        self.watch(self.movie)
        self.fake.add_watched(1, "tmdb:1399", "series", 1_700_000_000_000, season=1, episode=1)

    def refreshes(self, run):
        real = nuvio.refresh_access_token
        with self.fake.patched(), mock.patch.object(nuvio, "refresh_access_token", side_effect=real) as refresh:
            run()
        return refresh.call_count

    def test_a_scheduled_run_signs_in_once_for_all_its_parts(self):
        self.assertEqual(self.refreshes(lambda: tasks.sync_nuvio_history(self.profile.id)), 1)
        # Every part ran: read, history sent, Watchlist sent.
        self.assertTrue(self.fake.writes("sync_push_watched_items"))
        self.assertTrue(self.fake.writes("sync_push_library_items"))

    def test_two_runs_sign_in_twice(self):
        def two():
            tasks.sync_nuvio_history(self.profile.id)
            tasks.sync_nuvio_history(self.profile.id)

        self.assertEqual(self.refreshes(two), 2)

    def test_an_old_token_is_not_reused(self):
        connection = NuvioConnection.objects.get(pk=self.connection.pk)
        clock = [1000.0]
        with mock.patch("tracker.nuvio_push.time.monotonic", side_effect=lambda: clock[0]):
            def run():
                nuvio_push.open_session(connection)
                clock[0] += nuvio_push.SESSION_REUSE_SECONDS + 1
                nuvio_push.open_session(connection)

            self.assertEqual(self.refreshes(run), 2)

    def test_a_refresh_by_another_job_meanwhile_means_signing_in_again(self):
        connection = NuvioConnection.objects.get(pk=self.connection.pk)

        def run():
            nuvio_push.open_session(connection)
            nuvio_push.open_session(NuvioConnection.objects.get(pk=connection.pk))  # another job
            nuvio_push.open_session(connection)

        self.assertEqual(self.refreshes(run), 3)

    def test_a_new_sign_in_between_parts_still_stops_the_send(self):
        connection = NuvioConnection.objects.get(pk=self.connection.pk)
        with self.fake.patched():
            nuvio_push.open_session(connection)
            NuvioConnection.objects.filter(pk=connection.pk).update(nuvio_profile_id=2)
            with self.assertRaises(nuvio_push.NuvioConnectionChanged):
                nuvio_push.open_session(connection, sending="history")

    def test_a_withdrawn_go_ahead_between_parts_still_stops_the_send(self):
        connection = NuvioConnection.objects.get(pk=self.connection.pk)
        with self.fake.patched():
            nuvio_push.open_session(connection)
            NuvioConnection.objects.filter(pk=connection.pk).update(send_watchlist=False)
            with self.assertRaises(nuvio_push.NuvioConnectionChanged):
                nuvio_push.open_session(connection, sending="watchlist")
