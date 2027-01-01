"""SPL-56/57/58 (0.220.0): sending to Nuvio, tested against a fake Nuvio
(tracker/fake_nuvio.py) - never the real one."""
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

import requests
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from .fake_nuvio import FakeNuvio
from .models import (
    Episode,
    MediaType,
    NuvioConnection,
    Profile,
    PushRecord,
    SyncLog,
    Title,
    WatchEvent,
    WatchProgress,
)


def ms(moment):
    return int(moment.timestamp() * 1000)


class NuvioBase(TestCase):
    def setUp(self):
        self.fake = FakeNuvio(profiles=(1, 2))
        self.user = User.objects.create_user("nuviosend", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Ana")
        self.connection = NuvioConnection.objects.create(profile=self.profile, email="a@x.com", nuvio_profile_id=1)
        self.connection.set_refresh_token(self.fake.issue_refresh_token())
        self.connection.save()
        self.movie = Title.objects.create(media_type=MediaType.MOVIE, name="Glass Harbour", year=2019,
                                          external_ids={"tmdb": 550, "imdb": "tt0137523"})
        self.show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024,
                                         external_ids={"tmdb": 1399})
        self.loose = Title.objects.create(media_type=MediaType.MOVIE, name="Home Video", year=2001, external_ids={})
        self.when = datetime(2026, 3, 1, 20, 15, 30, 123456, tzinfo=dt_timezone.utc)
        self._ep = 0
        self.client.force_login(self.user)

    def seen(self):
        from . import nuvio_push

        self.connection.refresh_from_db()
        return nuvio_push.identity(self.connection)

    def episode(self, season=1, number=None):
        self._ep += 1
        return Episode.objects.create(title=self.show, season=season, episode=number or self._ep, runtime_minutes=40)

    def watch(self, title, episode=None, when=None, **kw):
        return WatchEvent.objects.create(profile=self.profile, title=title, episode=episode,
                                         watched_at=when or self.when, **kw)


class SendHistoryPreviewTests(NuvioBase):
    def test_the_preview_counts_what_is_missing_and_sends_nothing(self):
        self.watch(self.movie)
        e1, e2 = self.episode(), self.episode()
        self.watch(self.show, e1)
        self.watch(self.show, e2)
        self.watch(self.loose)
        self.fake.add_watched(1, "tmdb:1399", "series", ms(self.when), season=1, episode=1)  # already there
        with self.fake.patched():
            resp = self.client.get(reverse("nuvio_send_preview"))
        self.assertEqual(resp.status_code, 200)
        preview = resp.context["preview"]
        self.assertEqual((preview["movies"], preview["episodes"], preview["to_send"]), (1, 1, 2))
        self.assertEqual(preview["already"], 1)
        self.assertEqual(preview["unmatched"], [(self.loose.id, "Home Video")])
        self.assertContains(resp, "2 items are missing in Nuvio")
        self.assertContains(resp, "Home Video")
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])
        self.assertFalse(PushRecord.objects.exists())

    def test_unfinished_shows_are_warned_about(self):
        self.watch(self.show, self.episode())
        with self.fake.patched():
            resp = self.client.get(reverse("nuvio_send_preview"))
        self.assertEqual(resp.context["preview"]["unfinished"], 1)
        self.assertContains(resp, "Continue Watching")
        WatchProgress.objects.create(profile=self.profile, title=self.show, status=WatchProgress.Status.COMPLETED)
        with self.fake.patched():
            resp = self.client.get(reverse("nuvio_send_preview"))
        self.assertEqual(resp.context["preview"]["unfinished"], 0)

    def test_the_settings_card_offers_it(self):
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, "Send my history to Nuvio")
        self.assertContains(resp, reverse("nuvio_send_preview"))

    def test_a_nuvio_error_says_so_and_sends_nothing(self):
        self.fake.fail_next["sync_pull_watched_items"] = 500
        self.watch(self.movie)
        with self.fake.patched():
            resp = self.client.get(reverse("nuvio_send_preview"))
        self.assertRedirects(resp, reverse("settings") + "?tab=connected_apps", fetch_redirect_response=False)
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class SendHistoryTests(NuvioBase):
    def send(self):
        from . import tasks

        with self.fake.patched():
            return tasks.send_nuvio_history(self.profile.id)

    def test_sends_only_missing_items_with_their_real_dates(self):
        e1 = self.episode()
        earlier = self.when - timedelta(days=30)
        self.watch(self.movie, when=earlier)
        self.watch(self.movie)  # a rewatch: the latest date is sent, once
        self.watch(self.show, e1)
        self.assertEqual(self.send(), 2)
        watched = self.fake.watched(1)
        self.assertEqual(watched[("tt0137523", None, None)]["watched_at"], ms(self.when))
        self.assertEqual(watched[("tt0137523", None, None)]["content_type"], "movie")
        self.assertEqual(watched[("tmdb:1399", 1, 1)]["content_type"], "series")
        push = self.fake.writes("sync_push_watched_items")[0]
        self.assertEqual(push["p_profile_id"], 1)
        self.assertTrue(push["p_origin_client_id"].startswith("spool-"))
        self.assertEqual(SyncLog.objects.get(direction="push").status, SyncLog.Status.SUCCESS)

    def test_sending_twice_adds_nothing_twice(self):
        self.watch(self.movie)
        self.watch(self.show, self.episode())
        self.assertEqual(self.send(), 2)
        self.assertEqual(self.send(), 0)
        self.assertEqual(len(self.fake.writes("sync_push_watched_items")), 1)
        self.assertEqual(len(self.fake.watched(1)), 2)

    def test_never_deletes_or_changes_what_nuvio_has(self):
        self.watch(self.movie)
        older = ms(self.when - timedelta(days=400))
        self.fake.add_watched(1, "tmdb:550", "movie", older)  # same film, its TMDB id
        self.fake.add_watched(1, "tt9999999", "movie", older)  # only in Nuvio
        self.assertEqual(self.send(), 0)
        self.assertEqual(self.fake.watched(1)[("tmdb:550", None, None)]["watched_at"], older)
        self.assertIn(("tt9999999", None, None), self.fake.watched(1))
        self.assertEqual(self.fake.refused, [])
        self.assertFalse(any("delete" in name for name, _p in self.fake.calls))

    def test_watches_that_came_from_nuvio_are_never_sent_back(self):
        self.watch(self.movie, source=WatchEvent.Source.NUVIO)  # removed in Nuvio since
        self.assertEqual(self.send(), 0)
        self.assertEqual(self.fake.watched(1), {})

    def test_the_next_sync_makes_no_duplicates_in_spool(self):
        from . import tasks

        self.watch(self.movie)
        self.watch(self.show, self.episode())
        self.send()
        # Title matching (a TMDB lookup) is covered by the Nuvio import tests;
        # here the pulled ids resolve to the same titles.
        same_title = lambda media_type, content_id, *a: self.movie if media_type == MediaType.MOVIE else self.show
        with self.fake.patched(), mock.patch("tracker.integrations.nuvio._get_or_create_title", side_effect=same_title):
            tasks.sync_nuvio_history(self.profile.id)
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile).count(), 2)
        self.assertFalse(WatchEvent.objects.filter(source=WatchEvent.Source.NUVIO).exists())  # still Spool's own

    def test_a_failed_send_is_logged_and_sends_the_rest_next_time(self):
        self.watch(self.movie)
        self.fake.fail_next["sync_push_watched_items"] = 503
        with self.assertRaises(requests.HTTPError):
            self.send()
        self.assertEqual(SyncLog.objects.get(direction="push").status, SyncLog.Status.FAILED)
        self.assertFalse(PushRecord.objects.exists())
        self.assertEqual(self.send(), 1)

    def test_the_refresh_token_is_kept_after_each_use(self):
        self.watch(self.movie)
        before = self.connection.get_refresh_token()
        self.send()
        self.connection.refresh_from_db()
        self.assertNotEqual(self.connection.get_refresh_token(), before)
        self.assertIn(self.connection.get_refresh_token(), self.fake.refresh_tokens)

    def test_the_post_starts_the_send(self):
        self.watch(self.movie)
        with mock.patch("tracker.views._dispatch_sync_task_safely") as dispatch:
            resp = self.client.post(reverse("nuvio_send_preview"), {"seen": self.seen()})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(dispatch.call_args.args[1], [self.profile.id, self.seen()])

    def test_spool_refuses_to_call_any_other_nuvio_write(self):
        from .integrations import nuvio

        with self.assertRaises(ValueError):
            nuvio._rpc("sync_delete_watched_items", "token", {})


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class KeepNuvioUpToDateTests(NuvioBase):
    """SPL-57: "Send from Spool" and "Both ways" on the Nuvio card."""

    def sync(self):
        from . import tasks

        # Pulled ids resolve to the titles made here (title matching itself is
        # covered by the Nuvio import tests).
        def same(media_type, content_id, *a):
            return self.movie if media_type == MediaType.MOVIE else self.show

        with self.fake.patched(), mock.patch("tracker.integrations.nuvio._get_or_create_title", side_effect=same):
            return tasks.sync_nuvio_history(self.profile.id)

    def choose(self, direction):
        return self.client.post(reverse("save_sync_direction", args=["nuvio"]), {"sync_direction": direction})

    def test_the_card_offers_send_and_both_ways(self):
        from . import sync_direction

        values = [v for v, _l, _h in sync_direction.choices_for("nuvio")]
        self.assertEqual(values, ["pull", "push", "both", "off"])

    def test_people_who_do_not_turn_it_on_notice_no_change(self):
        self.assertEqual(self.connection.sync_direction, "pull")  # existing connections
        self.watch(self.movie)
        self.sync()
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])
        self.assertFalse(SyncLog.objects.filter(direction="push").exists())
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertNotContains(resp, "Sending to Nuvio")

    def test_choosing_it_asks_for_a_review_and_sends_nothing_until_then(self):
        self.watch(self.movie)
        resp = self.choose("both")
        self.assertRedirects(resp, reverse("nuvio_send_preview"), fetch_redirect_response=False)
        self.sync()  # the scheduled run before the review: reads only
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, "Nothing is sent until you have reviewed it.")

    def test_confirming_turns_on_the_scheduled_send(self):
        self.choose("push")
        with self.fake.patched():
            resp = self.client.get(reverse("nuvio_send_preview"))
        self.assertTrue(resp.context["needs_confirm"])
        self.assertContains(resp, "Start sending to Nuvio")  # nothing missing yet, still confirmable
        with mock.patch("tracker.views._dispatch_sync_task_safely"):
            self.client.post(reverse("nuvio_send_preview"), {"seen": resp.context["seen"]})
        self.connection.refresh_from_db()
        self.assertIsNotNone(self.connection.push_confirmed_at)
        # A new watch in Spool reaches Nuvio on the next scheduled run, once,
        # with its own date.
        self.watch(self.movie)
        self.sync()
        self.sync()
        self.assertEqual(len(self.fake.writes("sync_push_watched_items")), 1)
        self.assertEqual(self.fake.watched(1)[("tt0137523", None, None)]["watched_at"], ms(self.when))
        self.connection.refresh_from_db()
        self.assertIsNotNone(self.connection.last_pushed_at)

    def test_send_only_does_not_read_from_nuvio(self):
        self.connection.sync_direction = "push"
        self.connection.push_confirmed_at = self.when
        self.connection.save()
        self.fake.add_watched(1, "tt0137523", "movie", ms(self.when))
        self.sync()
        self.assertFalse(WatchEvent.objects.exists())
        self.assertFalse(SyncLog.objects.filter(direction="pull").exists())

    def test_both_ways_never_sends_back_what_came_from_nuvio(self):
        self.connection.sync_direction = "both"
        self.connection.push_confirmed_at = self.when
        self.connection.save()
        self.fake.add_watched(1, "tt0137523", "movie", ms(self.when))
        self.watch(self.show, self.episode())
        self.sync()
        self.assertEqual(WatchEvent.objects.filter(source=WatchEvent.Source.NUVIO).count(), 1)
        sent = [item for push in self.fake.writes("sync_push_watched_items") for item in push["p_items"]]
        self.assertEqual([i["content_id"] for i in sent], ["tmdb:1399"])
        # Removed in Nuvio afterwards: Spool still doesn't put it back.
        self.fake.remove_watched(1, "tt0137523")
        self.sync()
        self.assertNotIn(("tt0137523", None, None), self.fake.watched(1))
        # And the episode Spool sent comes back on the read without a copy.
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile).count(), 2)

    def test_removing_a_watch_in_spool_leaves_nuvio_alone(self):
        self.connection.sync_direction = "push"
        self.connection.push_confirmed_at = self.when
        self.connection.save()
        event = self.watch(self.movie)
        self.sync()
        event.delete()
        self.sync()
        self.assertIn(("tt0137523", None, None), self.fake.watched(1))
        self.assertFalse(any("delete" in name for name, _p in self.fake.calls))

    def test_a_failed_scheduled_send_is_logged_and_tried_again(self):
        self.connection.sync_direction = "push"
        self.connection.push_confirmed_at = self.when
        self.connection.save()
        self.watch(self.movie)
        self.fake.fail_next["sync_push_watched_items"] = 503
        with self.assertRaises(requests.HTTPError):
            self.sync()
        self.assertEqual(SyncLog.objects.get(direction="push").status, SyncLog.Status.FAILED)
        self.sync()
        self.assertEqual(len(self.fake.watched(1)), 1)
        self.assertEqual(SyncLog.objects.filter(direction="push", status=SyncLog.Status.SUCCESS).count(), 1)

    def test_turning_it_off_forgets_the_go_ahead(self):
        self.connection.sync_direction = "both"
        self.connection.push_confirmed_at = self.when
        self.connection.save()
        self.choose("pull")
        self.connection.refresh_from_db()
        self.assertIsNone(self.connection.push_confirmed_at)
        self.choose("both")
        self.watch(self.movie)
        self.sync()
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])

    def test_reconnecting_asks_for_a_new_review_before_sending(self):
        # Signing in again may be another account or Nuvio profile: the old
        # go-ahead must not carry over to it.
        self.connection.sync_direction = "push"
        self.connection.push_confirmed_at = self.when
        self.connection.save()
        session = {"access_token": "at", "refresh_token": "rt-other"}
        with mock.patch("tracker.integrations.nuvio.authenticate",
                        return_value=(session, [{"profile_index": 2, "name": "Other"}])), \
                mock.patch("tracker.views._dispatch_sync_task_safely"):
            resp = self.client.post(reverse("nuvio_connect_submit"), {"email": "b@x.com", "password": "pw-for-tests-only"})
        self.assertRedirects(resp, reverse("nuvio_send_preview"), fetch_redirect_response=False)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.nuvio_profile_id, 2)
        self.assertIsNone(self.connection.push_confirmed_at)
        self.watch(self.movie)
        self.sync()
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class SendWatchlistTests(NuvioBase):
    """SPL-58: "Send Watchlist" adds Watchlist titles to the Nuvio library."""

    def setUp(self):
        super().setUp()
        from .models import WatchList

        self.watchlist = WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        self.other_list = WatchList.objects.create(profile=self.profile, name="Favourites")

    def add(self, title, watchlist=None):
        from .models import WatchListItem

        return WatchListItem.objects.create(watchlist=watchlist or self.watchlist, title=title)

    def switch(self, on):
        return self.client.post(reverse("nuvio_watchlist_toggle"), {"send_watchlist": "on"} if on else {})

    def confirm(self):
        # The view dispatches on a thread; here the task runs in line.
        run_now = lambda task, args, **kw: task(*args)
        with self.fake.patched(), mock.patch("tracker.views._dispatch_sync_task_safely", side_effect=run_now):
            # 0.221.0: the form carries which sign-in the preview was for.
            return self.client.post(reverse("nuvio_watchlist_preview"), {"seen": self.seen()})

    def sync(self):
        from . import tasks

        with self.fake.patched():
            return tasks.sync_nuvio_history(self.profile.id)

    def test_off_by_default_and_nothing_is_sent(self):
        self.assertFalse(self.connection.send_watchlist)
        self.add(self.movie)
        self.sync()
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, "Send Watchlist")

    def test_switching_on_shows_a_preview_and_sends_nothing(self):
        self.add(self.movie)
        self.add(self.show)
        self.add(self.loose)
        self.add(self.show, self.other_list)
        self.fake.add_library(1, "tmdb:1399", "series", "Kestrel Point", status="watching", added_at=5)
        resp = self.switch(True)
        self.assertRedirects(resp, reverse("nuvio_watchlist_preview"), fetch_redirect_response=False)
        with self.fake.patched():
            resp = self.client.get(reverse("nuvio_watchlist_preview"))
        preview = resp.context["preview"]
        self.assertEqual((preview["to_send"], preview["movies"], preview["already"]), (1, 1, 1))
        self.assertEqual(preview["unmatched"], [(self.loose.id, "Home Video")])
        self.assertContains(resp, "1 title is missing in the Nuvio library")
        self.sync()  # scheduled run before the review
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])

    def test_confirming_adds_missing_titles_as_plan_to_watch(self):
        self.add(self.movie)
        self.switch(True)
        self.confirm()
        library = self.fake.library(1)
        item = library[("tt0137523", "movie")]
        self.assertEqual(item["status"], "plantowatch")
        self.assertEqual(item["name"], "Glass Harbour")
        push = self.fake.writes("sync_push_library_items")[0]
        self.assertTrue(push["p_origin_client_id"].startswith("spool-"))
        self.assertEqual(push["p_items"][0]["content_type"], "movie")
        self.assertIsNotNone(push["p_items"][0]["status_updated_at"])

    def test_existing_library_items_and_statuses_are_untouched(self):
        self.add(self.movie)
        self.add(self.show)
        self.fake.add_library(1, "tt0137523", "movie", "Their own name", status="completed", added_at=7)
        self.fake.add_library(1, "tmdb:1399", "series", "Kestrel Point", status="hold", added_at=8)
        self.fake.add_library(1, "tt7777777", "movie", "Only in Nuvio", added_at=9)
        before = {k: dict(v) for k, v in self.fake.library(1).items()}
        self.switch(True)
        self.confirm()
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])
        self.assertEqual(self.fake.library(1), before)

    def test_titles_are_not_added_twice_or_put_back(self):
        self.add(self.movie)
        self.switch(True)
        self.confirm()
        self.sync()
        self.assertEqual(len(self.fake.writes("sync_push_library_items")), 1)
        # Removed from the library in Nuvio: Spool doesn't add it again.
        del self.fake.library(1)[("tt0137523", "movie")]
        self.sync()
        self.assertEqual(len(self.fake.writes("sync_push_library_items")), 1)
        self.assertEqual(self.fake.refused, [])

    def test_new_watchlist_titles_go_on_the_schedule(self):
        self.switch(True)
        self.confirm()
        self.add(self.show)
        self.sync()
        self.assertIn(("tmdb:1399", "series"), self.fake.library(1))

    def test_other_lists_stay_in_spool(self):
        self.add(self.movie, self.other_list)
        self.switch(True)
        self.confirm()
        self.assertEqual(self.fake.library(1), {})

    def test_a_failed_send_is_logged_and_tried_again(self):
        self.add(self.movie)
        self.switch(True)
        self.fake.fail_next["sync_push_library_items"] = 503
        with self.assertRaises(requests.HTTPError):
            self.confirm()
        # 0.221.0: the Watchlist send is logged as "list", not "push".
        self.assertEqual(SyncLog.objects.get(direction="list").status, SyncLog.Status.FAILED)
        self.sync()
        self.assertIn(("tt0137523", "movie"), self.fake.library(1))

    def test_switching_off_stops_it_and_forgets_the_go_ahead(self):
        self.switch(True)
        self.confirm()
        self.switch(False)
        self.connection.refresh_from_db()
        self.assertFalse(self.connection.send_watchlist)
        self.assertIsNone(self.connection.watchlist_confirmed_at)
        self.add(self.movie)
        self.sync()
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])

    def test_off_direction_sends_nothing(self):
        self.switch(True)
        self.confirm()
        self.connection.refresh_from_db()
        self.connection.sync_direction = "off"
        self.connection.save()
        self.add(self.movie)
        self.sync()
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])

    def test_spool_never_calls_a_library_delete(self):
        from .integrations import nuvio

        with self.assertRaises(ValueError):
            nuvio._rpc("sync_delete_library_items", "token", {})


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class SentMemoryPerNuvioProfileTests(NuvioBase):
    """What was sent belongs to the Nuvio account and profile it went to."""

    def send(self):
        from . import tasks

        with self.fake.patched():
            return tasks.send_nuvio_history(self.profile.id)

    def reconnect(self, nuvio_profile, email="a@x.com"):
        session = {"access_token": "at", "refresh_token": self.fake.issue_refresh_token()}
        with mock.patch("tracker.integrations.nuvio.authenticate",
                        return_value=(session, [{"profile_index": nuvio_profile, "name": "P"}])), \
                mock.patch("tracker.views._dispatch_sync_task_safely"):
            self.client.post(reverse("nuvio_connect_submit"), {"email": email, "password": "pw-for-tests-only"})
        self.connection.refresh_from_db()

    def test_switching_to_another_nuvio_profile_sends_there_too(self):
        self.watch(self.movie)
        self.assertEqual(self.send(), 1)
        self.reconnect(2)
        self.assertEqual(self.connection.nuvio_profile_id, 2)
        self.assertEqual(self.send(), 1)
        self.assertIn(("tt0137523", None, None), self.fake.watched(2))

    def test_signing_in_again_to_the_same_profile_keeps_it(self):
        self.watch(self.movie)
        self.send()
        self.fake.remove_watched(1, "tt0137523")
        self.reconnect(1)
        self.assertEqual(self.send(), 0)  # removed in Nuvio: not put back
        self.assertTrue(PushRecord.objects.filter(provider="nuvio").exists())

    def test_disconnecting_forgets_it(self):
        from .models import PushedItem

        self.watch(self.movie)
        self.send()
        PushedItem.objects.create(profile=self.profile, provider="nuvio", kind="watchlist", key="title:1",
                                  value="plantowatch", status="sent")
        self.client.post(reverse("disconnect_provider", args=["nuvio"]))
        self.assertFalse(PushRecord.objects.filter(provider="nuvio").exists())
        self.assertFalse(PushedItem.objects.filter(provider="nuvio").exists())
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile).count(), 1)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class SendWatchlistReviewFixTests(NuvioBase):
    def setUp(self):
        super().setUp()
        from .models import WatchList

        self.watchlist = WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        self.connection.send_watchlist = True
        self.connection.watchlist_confirmed_at = self.when
        self.connection.save()

    def add(self, title):
        from .models import WatchListItem

        WatchListItem.objects.create(watchlist=self.watchlist, title=title)

    def send(self):
        from . import tasks

        with self.fake.patched():
            return tasks.send_nuvio_watchlist(self.profile.id)

    def test_a_title_already_there_and_removed_later_is_not_added_back(self):
        self.add(self.movie)
        self.fake.add_library(1, "tt0137523", "movie", "Glass Harbour", status="completed")
        self.assertEqual(self.send(), 0)
        del self.fake.library(1)[("tt0137523", "movie")]
        self.assertEqual(self.send(), 0)
        self.assertEqual(self.fake.library(1), {})

    def test_the_same_tmdb_id_as_a_movie_does_not_hide_a_show(self):
        self.add(self.show)  # tmdb:1399, a show
        self.fake.add_library(1, "tmdb:1399", "movie", "A film with the same number")
        self.assertEqual(self.send(), 1)
        self.assertIn(("tmdb:1399", "series"), self.fake.library(1))


class SendTextFixesTests(NuvioBase):
    """0.220.0 text fixes from testing: the preview's two numbers, the card's
    "Last sent", "just now", the account label, "Send new watches" and the
    Log's words for a send."""

    def page(self):
        return self.client.get(reverse("settings") + "?tab=connected_apps").content.decode()

    def only_send(self, connection):
        connection.sync_direction = "push"
        connection.push_confirmed_at = datetime(2026, 3, 2, tzinfo=dt_timezone.utc)
        connection.save()

    def test_the_preview_has_two_numbers(self):
        self.watch(self.movie)
        for _ in range(3):
            self.watch(self.show, self.episode())
        with self.fake.patched():
            html = self.client.get(reverse("nuvio_send_preview")).content.decode()
        self.assertIn("grid-cols-2", html)
        self.assertIn("movie</div>", html)
        self.assertIn("episodes from 1 show</div>", html)
        self.assertNotIn(">show</div>", html)

    def test_only_sending_shows_last_sent_never_never_synced(self):
        self.only_send(self.connection)
        html = self.page()
        self.assertIn("Nothing sent yet", html)
        self.assertNotIn("Never synced", html)
        from django.utils import timezone

        self.connection.last_pushed_at = timezone.now()
        self.connection.save()
        html = self.page()
        self.assertIn("Last sent just now", html)
        self.assertNotIn("Never synced", html)
        self.assertNotIn("0 minutes ago", html)
        self.connection.last_pushed_at = timezone.now() - timedelta(hours=2)
        self.connection.save()
        self.assertIn("Last sent 2 hours ago", self.page())

    def test_both_ways_after_only_a_send_says_last_sent(self):
        from django.utils import timezone

        self.connection.sync_direction = "both"
        self.connection.last_pushed_at = timezone.now()
        self.connection.save()
        html = self.page()
        self.assertIn("Last sent just now", html)
        self.assertNotIn("Never synced", html)

    def test_a_sync_under_a_minute_ago_is_just_now(self):
        from django.utils import timezone

        self.connection.last_synced_at = timezone.now()
        self.connection.save()
        html = self.page()
        self.assertIn("Synced just now", html)
        self.assertNotIn("0 minutes ago", html)

    def test_the_account_is_email_and_profile(self):
        self.connection.email = "tester@example.com"
        self.connection.nuvio_profile_name = "Profile 1"
        self.connection.save()
        self.assertIn("tester@example.com, Profile 1", self.page())
        self.connection.nuvio_profile_name = ""
        self.connection.save()
        self.assertIn("tester@example.com, Profile 1", self.page())  # no name: the profile's number

    def test_send_new_watches_when_it_only_sends(self):
        self.assertIn("Check for new activity", self.page())
        self.only_send(self.connection)
        html = self.page()
        self.assertIn("Send new watches", html)
        self.assertNotIn("Check for new activity", html)

    def test_send_new_watches_for_wetrakr_too(self):
        from .models import ExternalAccount

        self.connection.delete()
        account = ExternalAccount.objects.create(profile=self.profile, provider="wetrakr", sync_direction="pull")
        account.set_access_token("at-test")
        account.save()
        self.assertIn("Check for new activity", self.page())
        self.only_send(account)
        html = self.page()
        self.assertIn("Send new watches", html)
        self.assertNotIn("Check for new activity", html)
        self.assertIn("Nothing sent yet", html)

    def test_the_log_says_what_a_send_did(self):
        from . import selectors

        SyncLog.objects.create(profile=self.profile, provider="nuvio", direction="push", status="success", item_count=0)
        SyncLog.objects.create(profile=self.profile, provider="nuvio", direction="push", status="success", item_count=3)
        SyncLog.objects.create(profile=self.profile, provider="nuvio", direction="push", status="success", item_count=1)
        SyncLog.objects.create(profile=self.profile, provider="nuvio", direction="pull", status="success", item_count=0)
        SyncLog.objects.create(profile=self.profile, provider="nuvio", direction="pull", status="success", item_count=4)
        details = sorted(e["detail"] for e in selectors._log_entries(profile_id=self.profile.id) if e["provider"] == "nuvio")
        self.assertEqual(details, ["", "Nothing new to import", "Nothing new to send", "Sent 1 item", "Sent 3 items"])
