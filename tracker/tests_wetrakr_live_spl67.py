"""SPL-67 step 2: Playing now - play, pause and stop from the Nuvio add-on
or the scrobble link passed on to WeTrakr as they happen. Off by default;
one viewing is one watch on both sides; short pauses send nothing; stops go
out in order; the daily limit is kept. Every call goes to the fake WeTrakr,
which logs a finished scrobble at its own clock, seconds from Spool's."""
from unittest import mock

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from . import nuvio_addon, tasks, wetrakr_live
from .integrations import scrobble
from .integrations.wetrakr import SCROBBLED_DETAIL
from .models import MediaType, NuvioConnection, PushRecord, WatchEvent
from .tests_wetrakr_progress_spl67 import ProgressBase


class LiveBase(ProgressBase):
    def setUp(self):
        super().setUp()
        self.account.sync_direction = "both"
        self.account.push_confirmed_at = timezone.now()
        self.account.wetrakr_live = True
        self.account.save()
        self.dispatched = []
        for target, value in (
            ("tracker.wetrakr_live.dispatch", self._dispatch),
            ("tracker.episode_matching.resolve_episode_season", lambda t, i, s, e: (s, e)),
        ):
            patcher = mock.patch(target, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _dispatch(self, profile_id, countdown=0):
        self.dispatched.append(countdown)
        self.flush()  # what the worker does at once; a delayed one is run by later()

    def flush(self):
        with self.fake.patched():
            return tasks.wetrakr_live_flush(self.profile.id)

    def play(self, action, progress, show=False, season=1, number=1):
        with self.captureOnCommitCallbacks(execute=True):
            if show:
                return scrobble.record_scrobble(self.profile, action, MediaType.TV, 70523, season, number, progress)
            return scrobble.record_scrobble(self.profile, action, MediaType.MOVIE, 329865, None, None, progress)

    def calls(self):
        return [action for _user, action, _query, _body in self.fake.scrobbles]

    def arrival_plays(self):
        return [p for p in self.fake.plays.get("tester", []) if p["kind"] == "movie"]

    def arrival_watches(self):
        return WatchEvent.objects.filter(profile=self.profile, title=self.arrival)


class OffByDefaultTests(LiveBase):
    def test_nothing_is_passed_on_until_switched_on(self):
        self.account.wetrakr_live = False
        self.account.save()
        self.play("start", 0)
        self.play("stop", 95)
        self.assertEqual(self.fake.scrobbles, [])
        self.assertEqual(self.dispatched, [])
        self.account.refresh_from_db()
        self.assertEqual(self.account.wetrakr_live_state, {})

    def test_the_switch_is_on_the_card_and_needs_sending(self):
        self.account.wetrakr_live = False
        self.account.sync_direction = "pull"
        self.account.save()
        self.client.post(reverse("wetrakr_live_option"), {"on": "1"})
        self.account.refresh_from_db()
        self.assertFalse(self.account.wetrakr_live)
        self.account.sync_direction = "both"
        self.account.save()
        page = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(page, "Show what I'm playing on WeTrakr")
        self.client.post(reverse("wetrakr_live_option"), {"on": "1"})
        self.account.refresh_from_db()
        self.assertTrue(self.account.wetrakr_live)


class EventsTests(LiveBase):
    def test_a_start_is_passed_on_with_spools_own_watched_point(self):
        self.play("start", 3)
        [(_user, action, query, body)] = self.fake.scrobbles
        self.assertEqual((action, query.get("min_progress")), ("start", "90"))
        self.assertEqual(body["movie"], {"ids": {"tmdb": 329865}})
        self.assertEqual(self.fake.playback_of("tester", ("movie", "tmdb329865"))["status"], "playing")

    def test_seeks_and_short_pauses_send_nothing(self):
        self.play("start", 1)
        for n in range(20):
            self.later(5)
            self.play("pause", 2 + n)
            self.later(10)
            self.play("start", 2 + n)  # resumed (or seeked) within the gap
        self.later(wetrakr_live.PAUSE_GAP + 5)
        self.flush()
        self.assertEqual(self.calls(), ["start"])

    def test_a_pause_that_lasts_is_passed_on_once(self):
        self.play("start", 1)
        self.later(600)
        self.play("pause", 30)
        self.assertEqual(self.calls(), ["start"])  # not yet
        self.assertEqual(self.dispatched[-1], wetrakr_live.PAUSE_GAP + 1)
        self.later(wetrakr_live.PAUSE_GAP + 1)
        self.flush()  # the delayed run
        self.flush()
        self.assertEqual(self.calls(), ["start", "pause"])
        self.later(60)
        self.play("start", 30)
        self.assertEqual(self.calls(), ["start", "pause", "start"])

    def test_a_stop_short_of_the_end_is_no_watch_on_either_side(self):
        self.play("start", 1)
        self.later(3000)
        self.play("stop", 85)
        self.assertEqual(self.calls(), ["start", "stop"])
        self.assertEqual(self.arrival_plays(), [])
        self.assertFalse(self.arrival_watches().exists())
        self.assertEqual(self.fake.playback_of("tester", ("movie", "tmdb329865"))["status"], "paused")

    def test_autoplay_sends_the_stop_then_the_next_start_in_order(self):
        self.play("start", 1)
        self.later(3000)
        self.play("stop", 97)
        self.play("start", 0, show=True, season=1, number=2)
        self.assertEqual(self.calls(), ["start", "stop", "start"])
        self.assertEqual(len(self.arrival_plays()), 1)

    def test_a_start_that_waited_too_long_is_dropped(self):
        with mock.patch("tracker.wetrakr_live.dispatch"):
            self.play("start", 1)
        self.later(wetrakr_live.STALE_START + 60)
        self.flush()
        self.assertEqual(self.calls(), [])

    def test_switching_it_off_drops_what_is_waiting(self):
        self.play("start", 1)
        self.later(600)
        self.play("pause", 30)
        self.client.post(reverse("wetrakr_live_option"), {"on": "0"})
        self.later(wetrakr_live.PAUSE_GAP + 1)
        self.flush()
        self.assertEqual(self.calls(), ["start"])


class OneWatchTests(LiveBase):
    """WeTrakr logs a finished scrobble at its own clock; Spool's watch and
    that play are one watch, whatever the sync does after."""

    def finish_arrival(self):
        self.play("start", 1)
        self.later(6000)
        self.play("stop", 96)

    def test_a_finished_viewing_is_one_watch_on_both_sides(self):
        self.send_on(direction="both")
        self.finish_arrival()
        [watch] = self.arrival_watches()
        self.assertTrue(PushRecord.objects.filter(watch_event=watch, detail=SCROBBLED_DETAIL).exists())
        self.assertEqual(len(self.arrival_plays()), 1)
        for _ in range(3):  # send and read, again and again
            self.later(600)
            self.sync()
        self.assertEqual(self.arrival_watches().count(), 1)
        self.assertEqual(len(self.arrival_plays()), 1)
        watch.refresh_from_db()
        self.assertEqual(watch.wetrakr_play_id, self.arrival_plays()[0]["play_id"])

    def test_also_with_rewatches_sent(self):
        self.send_on(direction="both")
        self.account.push_options = self.account.push_options_confirmed = ["progress", "rewatches"]
        self.account.save()
        self.finish_arrival()
        for _ in range(3):
            self.later(600)
            self.sync()
        self.assertEqual(self.arrival_watches().count(), 1)
        self.assertEqual(len(self.arrival_plays()), 1)

    def test_a_session_nobody_stopped_comes_in_once(self):
        self.play("start", 1)
        self.later(6000)
        self.fake.run_out_sessions("tester")  # WeTrakr's clock closes it as watched
        for _ in range(2):
            self.later(600)
            self.sync()
        self.assertEqual(self.arrival_watches().count(), 1)
        self.assertEqual(len(self.arrival_plays()), 1)

    def test_a_watch_not_passed_on_live_keeps_the_exact_match(self):
        """Only watches Spool scrobbled itself take a play hours away."""
        self.account.wetrakr_live = False
        self.account.save()
        WatchEvent.objects.create(profile=self.profile, title=self.arrival,
                                  watched_at=timezone.now() - timezone.timedelta(hours=1))
        self.fake.add_movie_play("tester", movie_id=1, title="Arrival", tmdb=329865)
        self.later(60)
        self.sync()
        self.assertEqual(self.arrival_watches().count(), 2)


class LimitTests(LiveBase):
    def test_start_and_pause_keep_a_reserve_for_the_stop(self):
        self.account.refresh_from_db()
        self.account.wetrakr_quota_date = timezone.now().date()
        self.account.wetrakr_quota_count = 850
        self.account.save()
        with override_settings(WETRAKR_FREE_QUOTA_PAUSE_AT=900):
            self.play("start", 1)
            self.later(6000)
            self.play("stop", 96)
        self.assertEqual(self.calls(), ["stop"])
        self.assertEqual(len(self.arrival_plays()), 1)  # a stop past the point logs it without a start

    def test_a_stop_the_daily_limit_refused_is_sent_later_by_the_history_send(self):
        self.send_on(direction="both")
        self.play("start", 1)
        self.later(6000)
        self.fake.used_today["tester"] = self.fake.user_quota
        self.play("stop", 96)
        [watch] = self.arrival_watches()
        self.assertFalse(PushRecord.objects.filter(watch_event=watch, detail=SCROBBLED_DETAIL).exists())
        self.fake.used_today["tester"] = 0
        self.later(86400)
        self.sync()
        self.assertEqual(len(self.arrival_plays()), 1)
        self.assertEqual(self.arrival_watches().count(), 1)


class NuvioAddonTests(LiveBase):
    def setUp(self):
        super().setUp()
        NuvioConnection.objects.create(profile=self.profile, email="a@x.com", nuvio_profile_id=1)
        self.link = nuvio_addon.find(nuvio_addon.make_link(self.profile))
        patcher = mock.patch("tracker.integrations.nuvio._get_or_create_title",
                             side_effect=lambda media_type, cid, *a, **k: self.arrival)
        patcher.start()
        self.addCleanup(patcher.stop)

    def player(self, extra):
        with self.captureOnCommitCallbacks(execute=True):
            return nuvio_addon.handle_player(self.link, "movie", "tt2543164", extra)

    def test_the_add_on_events_go_to_wetrakr_and_finish_as_one_watch(self):
        self.player("action=start&currentTime=0&duration=6000000")
        self.later(6000)
        self.assertEqual(self.player("action=stop&currentTime=5900000&duration=6000000"), "watched")
        self.assertEqual(self.calls(), ["start", "stop"])
        self.assertEqual(len(self.arrival_plays()), 1)
        self.assertTrue(PushRecord.objects.filter(watch_event__title=self.arrival, detail=SCROBBLED_DETAIL).exists())

    def test_what_the_add_on_ignores_sends_nothing(self):
        self.player("action=seek&currentTime=0&duration=6000000")
        self.player("action=start&currentTime=0&duration=0")  # no length: no percent to give
        self.assertEqual(self.calls(), [])
