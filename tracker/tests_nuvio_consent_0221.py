"""0.221.0: a send to Nuvio only goes ahead for the Nuvio account and
profile the person reviewed, with the go-ahead they gave - never with an
old one after a new sign-in. Against the fake Nuvio only."""
from unittest import mock

from django.urls import reverse
from django.utils import timezone

from . import nuvio_push
from .models import NuvioConnection, SyncLog, WatchList, WatchListItem
from .tests_nuvio_0220 import NuvioBase


class ChangedMidRunTests(NuvioBase):
    """The connection a run loaded is checked again under the row lock,
    before the token is used."""

    def test_a_new_sign_in_during_a_send_sends_nothing(self):
        self.watch(self.movie)
        loaded = NuvioConnection.objects.get(pk=self.connection.pk)
        # Meanwhile the person signs in to another Nuvio account.
        NuvioConnection.objects.filter(pk=self.connection.pk).update(email="someone-else@x.com")
        with self.fake.patched(), self.assertRaises(nuvio_push.NuvioConnectionChanged):
            nuvio_push.send(loaded)
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])

    def test_another_profile_during_a_send_sends_nothing(self):
        self.watch(self.movie)
        loaded = NuvioConnection.objects.get(pk=self.connection.pk)
        NuvioConnection.objects.filter(pk=self.connection.pk).update(nuvio_profile_id=2)
        with self.fake.patched(), self.assertRaises(nuvio_push.NuvioConnectionChanged):
            nuvio_push.send(loaded)
        self.assertEqual(self.fake.watched(2), {})

    def test_a_withdrawn_go_ahead_during_a_send_sends_nothing(self):
        NuvioConnection.objects.filter(pk=self.connection.pk).update(push_confirmed_at=timezone.now())
        self.watch(self.movie)
        loaded = NuvioConnection.objects.get(pk=self.connection.pk)
        NuvioConnection.objects.filter(pk=self.connection.pk).update(push_confirmed_at=None)
        with self.fake.patched(), self.assertRaises(nuvio_push.NuvioConnectionChanged):
            nuvio_push.send(loaded)
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])

    def test_the_watchlist_switched_off_during_a_send_sends_nothing(self):
        from . import nuvio_watchlist

        NuvioConnection.objects.filter(pk=self.connection.pk).update(send_watchlist=True, watchlist_confirmed_at=timezone.now())
        watchlist = WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        WatchListItem.objects.create(watchlist=watchlist, title=self.movie)
        loaded = NuvioConnection.objects.get(pk=self.connection.pk)
        NuvioConnection.objects.filter(pk=self.connection.pk).update(send_watchlist=False)
        with self.fake.patched(), self.assertRaises(nuvio_push.NuvioConnectionChanged):
            nuvio_watchlist.send(loaded)
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])

    def test_the_failed_send_says_why_in_logs(self):
        from . import tasks

        self.watch(self.movie)
        real_open = nuvio_push.open_session

        def sign_in_meanwhile(connection, sending=None):
            NuvioConnection.objects.filter(pk=connection.pk).update(email="someone-else@x.com")
            return real_open(connection, sending=sending)

        with self.fake.patched(), mock.patch("tracker.nuvio_push.open_session", side_effect=sign_in_meanwhile):
            with self.assertRaises(nuvio_push.NuvioConnectionChanged):
                tasks.send_nuvio_history(self.profile.id)
        log = SyncLog.objects.get(direction="push")
        self.assertEqual(log.status, SyncLog.Status.FAILED)
        self.assertIn("sign-in or its send settings changed", log.error_message)
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])

    def test_an_unchanged_connection_still_sends(self):
        self.watch(self.movie)
        with self.fake.patched():
            sent, _labels = nuvio_push.send(NuvioConnection.objects.get(pk=self.connection.pk))
        self.assertEqual(sent, 1)


class StalePreviewTests(NuvioBase):
    """A confirm form from a preview of another sign-in is refused."""

    def test_a_send_preview_for_another_sign_in_is_refused(self):
        self.watch(self.movie)
        old = self.seen()
        NuvioConnection.objects.filter(pk=self.connection.pk).update(email="someone-else@x.com")
        with mock.patch("tracker.views._dispatch_sync_task_safely") as dispatch:
            resp = self.client.post(reverse("nuvio_send_preview"), {"seen": old})
        self.assertRedirects(resp, reverse("nuvio_send_preview"), fetch_redirect_response=False)
        dispatch.assert_not_called()
        self.connection.refresh_from_db()
        self.assertIsNone(self.connection.push_confirmed_at)

    def test_no_preview_and_no_go_ahead_is_refused(self):
        with mock.patch("tracker.views._dispatch_sync_task_safely") as dispatch:
            resp = self.client.post(reverse("nuvio_send_preview"))
        self.assertRedirects(resp, reverse("nuvio_send_preview"), fetch_redirect_response=False)
        dispatch.assert_not_called()

    def test_send_now_keeps_working_after_a_go_ahead(self):
        NuvioConnection.objects.filter(pk=self.connection.pk).update(push_confirmed_at=timezone.now())
        with mock.patch("tracker.views._dispatch_sync_task_safely") as dispatch:
            self.client.post(reverse("nuvio_send_preview"))
        self.assertEqual(dispatch.call_args.args[1], [self.profile.id, self.seen()])

    def test_the_preview_page_carries_its_sign_in(self):
        self.watch(self.movie)  # something to send, so the confirm form shows
        with self.fake.patched():
            resp = self.client.get(reverse("nuvio_send_preview"))
        self.assertContains(resp, f'name="seen" value="{self.seen()}"')

    def test_a_watchlist_preview_for_another_sign_in_is_refused(self):
        NuvioConnection.objects.filter(pk=self.connection.pk).update(send_watchlist=True)
        old = self.seen()
        NuvioConnection.objects.filter(pk=self.connection.pk).update(nuvio_profile_id=2)
        with mock.patch("tracker.views._dispatch_sync_task_safely") as dispatch:
            resp = self.client.post(reverse("nuvio_watchlist_preview"), {"seen": old})
        self.assertRedirects(resp, reverse("nuvio_watchlist_preview"), fetch_redirect_response=False)
        dispatch.assert_not_called()
        self.connection.refresh_from_db()
        self.assertIsNone(self.connection.watchlist_confirmed_at)


class StaleTaskTests(NuvioBase):
    """A send queued for one sign-in does nothing once it's another."""

    def test_a_queued_history_send_for_another_sign_in_sends_nothing(self):
        from . import tasks

        self.watch(self.movie)
        old = self.seen()
        NuvioConnection.objects.filter(pk=self.connection.pk).update(email="someone-else@x.com")
        with self.fake.patched():
            self.assertEqual(tasks.send_nuvio_history(self.profile.id, old), 0)
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])

    def test_a_queued_watchlist_send_for_another_sign_in_sends_nothing(self):
        from . import tasks

        NuvioConnection.objects.filter(pk=self.connection.pk).update(send_watchlist=True, watchlist_confirmed_at=timezone.now())
        watchlist = WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        WatchListItem.objects.create(watchlist=watchlist, title=self.movie)
        old = self.seen()
        NuvioConnection.objects.filter(pk=self.connection.pk).update(nuvio_profile_id=2)
        with self.fake.patched():
            self.assertEqual(tasks.send_nuvio_watchlist(self.profile.id, old), 0)
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])
