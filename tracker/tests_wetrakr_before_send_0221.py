"""0.221.0: rewatches never sent before are looked up in WeTrakr's history
before they go, with the same one-to-one pairing as the check of unconfirmed
ones (the same second, within the hour, the same day). Already there: marked
and not sent. Against the fake WeTrakr only."""
from datetime import timedelta
from unittest import mock

from django.urls import reverse
from django.utils import timezone

from . import tasks, wetrakr_push
from .models import PushRecord, SyncLog, Title, MediaType, WatchEvent, Episode
from .tests_wetrakr_rewatch_check_0220_1 import RewatchCheckBase

HISTORY = ("GET", "/sync/tracking/watched/history/movies")
EP_HISTORY = ("GET", "/sync/tracking/watched/history/episodes")


class BeforeSendBase(RewatchCheckBase):
    def setUp(self):
        super().setUp()
        self.fake.routes[("POST", "/sync/tracking")] = self._track_like_wetrakr

    def _track_like_wetrakr(self, fake, user, query, body):
        # A first watch (allow_rewatch=false) of a title WeTrakr has: existing.
        if not body.get("allow_rewatch"):
            return 200, {"added": {"movies": 0}, "existing": {"movies": len(body.get("movies", []))}}
        self.tracking.append(body)
        n = len(body.get("movies", [])) + sum(len(e.get("episodes", [])) for s in body.get("shows", [])
                                                 for e in s.get("seasons", []))
        return 200, {"added": {"movies": n, "plays": [{"play_id": f"p{i}"} for i in range(n)]}}

    def new_rewatch(self, when, title=None, episode=None):
        return WatchEvent.objects.create(profile=self.profile, title=title or self.movie, episode=episode,
                                         watched_at=when, is_rewatch=True)

    def rewatches_sent(self):
        return [m["tracked_at"] for body in self.tracking for m in body.get("movies", [])]


class LoganNeverSentTests(BeforeSendBase):
    def test_three_watches_never_sent_and_three_imported_at_other_times_stay_three(self):
        logan = Title.objects.create(media_type=MediaType.MOVIE, name="Logan", year=2017, external_ids={"tmdb": "263115"})
        days = [self.when - timedelta(days=300), self.when - timedelta(days=120), self.when - timedelta(days=10)]
        WatchEvent.objects.create(profile=self.profile, title=logan, watched_at=days[0])
        again = [self.new_rewatch(days[1], logan), self.new_rewatch(days[2], logan)]
        self.history["movies"] += [self.movie_row(d + timedelta(hours=3) if d.hour < 20 else d - timedelta(hours=3),
                                                  tmdb="263115", wetrakr_id=42) for d in days]
        self.send()
        self.assertEqual(self.tracking, [])  # no rewatch written
        self.assertEqual({self.status_of(e) for e in again}, {PushRecord.Status.ALREADY})
        note = SyncLog.objects.get(provider="wetrakr", direction="push").error_message
        self.assertIn("2 rewatches already on WeTrakr, not sent again", note)
        self.send()
        self.assertEqual(self.tracking, [])
        self.assertEqual(len(self.history["movies"]) + len(self.rewatches_sent()), 3)


class NewWatchesStillGoTests(BeforeSendBase):
    def test_a_new_rewatch_that_is_not_there_goes_by_itself(self):
        self.history["movies"].append(self.movie_row(self.when - timedelta(days=30)))
        today = timezone.now().replace(microsecond=0) - timedelta(minutes=5)
        rewatch = self.new_rewatch(today)
        self.send()
        self.assertEqual(self.rewatches_sent(), [wetrakr_push._iso(today)])
        self.assertEqual(self.status_of(rewatch), PushRecord.Status.SENT)

    def test_one_play_covers_one_watch_only(self):
        self.history["movies"].append(self.movie_row(self.when))
        a = self.new_rewatch(self.when + timedelta(minutes=10))
        b = self.new_rewatch(self.when + timedelta(minutes=20))
        self.send()
        statuses = sorted([self.status_of(a), self.status_of(b)])
        self.assertEqual(statuses, [PushRecord.Status.ALREADY, PushRecord.Status.SENT])
        self.assertEqual(len(self.rewatches_sent()), 1)

    def test_a_watch_already_sent_takes_its_own_play_first(self):
        self.first_watch(self.when)  # sent before: the play at that time is its own
        self.history["movies"].append(self.movie_row(self.when))
        rewatch = self.new_rewatch(self.when + timedelta(hours=2))  # same day
        self.send()
        self.assertEqual(self.status_of(rewatch), PushRecord.Status.SENT)
        self.assertEqual(len(self.rewatches_sent()), 1)

    def test_an_unconfirmed_one_competes_for_the_play_and_the_closest_wins(self):
        # Renamed and kept (was "does_not_take_the_play"): the new watch is
        # closer to the play (10 minutes against 30), so it is the one there.
        self.rewatch(self.when)
        self.history["movies"].append(self.movie_row(self.when + timedelta(minutes=30)))
        pending = self.new_rewatch(self.when + timedelta(minutes=40))
        self.send()
        self.assertEqual(self.status_of(pending), PushRecord.Status.ALREADY)
        self.assertEqual(self.tracking, [])

    def test_an_unconfirmed_ones_own_play_is_not_taken_by_a_new_rewatch(self):
        # The unconfirmed watch's play is at its very second; a rewatch five
        # hours later the same day is another watch and goes.
        self.first_watch(self.when - timedelta(days=30))
        self.history["movies"].append(self.movie_row(self.when - timedelta(days=30)))
        self.rewatch(self.when)
        self.history["movies"].append(self.movie_row(self.when))
        later = self.new_rewatch(self.when + timedelta(hours=5))
        self.send()
        self.assertEqual(self.status_of(later), PushRecord.Status.SENT)
        self.assertEqual(self.rewatches_sent(), [wetrakr_push._iso(later.watched_at)])


class CantTellTests(BeforeSendBase):
    """Not paired, and WeTrakr's history can't show it isn't there: not
    sent, listed as unclear - unless it is a new watch."""

    def test_no_play_of_a_movie_spool_sent_means_unclear(self):
        self.first_watch(self.when - timedelta(days=30))  # sent, yet no play of it shows
        self.history["movies"].append(self.movie_row(self.when, tmdb="12345", wetrakr_id=77))  # another movie
        old = self.new_rewatch(self.when - timedelta(days=3))
        self.send()
        self.assertEqual(self.tracking, [])
        self.assertEqual((self.status_of(old), self.detail_of(old)),
                         (PushRecord.Status.UNCERTAIN, wetrakr_push.NOT_SENT_DETAIL))
        self.assertIn("1 rewatch not sent: WeTrakr's history can't tell whether it is there",
                      SyncLog.objects.get(provider="wetrakr", direction="push").error_message)
        page = self.client.get(reverse("push_rewatch_review", args=["wetrakr"]))
        self.assertContains(page, "1 unclear")
        self.send()
        self.assertEqual(self.tracking, [])  # never by itself

    def test_the_same_but_watched_after_the_last_send_goes(self):
        self.first_watch(self.when - timedelta(days=30))
        self.history["movies"].append(self.movie_row(self.when, tmdb="12345", wetrakr_id=77))
        self.account.last_pushed_at = self.when - timedelta(days=1)
        self.account.save()
        new = self.new_rewatch(self.when)
        self.send()
        self.assertEqual(self.status_of(new), PushRecord.Status.SENT)

    def test_older_than_every_play_read_means_unclear(self):
        self.history["movies"].append(self.movie_row(self.when))
        old = self.new_rewatch(self.when - timedelta(days=90))
        self.send()
        self.assertEqual(self.tracking, [])
        self.assertEqual(self.detail_of(old), wetrakr_push.NOT_SENT_DETAIL)

    def test_a_refused_sign_in_fails_the_run_and_sends_nothing(self):
        import requests

        rewatch = self.new_rewatch(self.when)
        resp = requests.Response()
        resp.status_code = 403
        with mock.patch("tracker.integrations.wetrakr.compact_rows", side_effect=requests.HTTPError(response=resp)):
            with self.assertRaises(requests.HTTPError):
                self.send()
        self.assertEqual(self.tracking, [])
        self.assertFalse(PushRecord.objects.filter(watch_event=rewatch).exists())
        self.assertEqual(SyncLog.objects.get(provider="wetrakr").status, SyncLog.Status.FAILED)

    def test_checked_ones_are_not_checked_again_after_every_send(self):
        missing = self.rewatch(self.when)
        PushRecord.objects.filter(watch_event=missing).update(detail=wetrakr_push.MISSING_DETAIL)
        self.assertFalse(self.send().called)
        self.rewatch(self.when + timedelta(days=2))  # one no check has seen
        self.assertTrue(self.send().called)


class ReadOnceTests(BeforeSendBase):
    def test_the_history_is_read_once_a_run(self):
        show_s1e1 = Episode.objects.create(title=self.show, season=1, episode=1)
        show_s1e2 = Episode.objects.create(title=self.show, season=1, episode=2)
        for n in range(3):
            self.new_rewatch(self.when + timedelta(days=n))
        self.new_rewatch(self.when, self.show, show_s1e1)
        self.new_rewatch(self.when, self.show, show_s1e2)
        self.send()
        self.assertEqual(self.fake.calls.count(HISTORY), 1)
        self.assertEqual(self.fake.calls.count(EP_HISTORY), 1)

    def test_no_history_read_without_rewatches_to_send(self):
        WatchEvent.objects.create(profile=self.profile, title=self.movie, watched_at=self.when)
        self.send()
        self.assertNotIn(HISTORY, self.fake.calls)
        self.assertNotIn(EP_HISTORY, self.fake.calls)

    def test_no_history_read_with_rewatches_switched_off(self):
        self.account.push_options = []
        self.account.save()
        self.new_rewatch(self.when)
        self.send()
        self.assertNotIn(HISTORY, self.fake.calls)


class WhenUnsureTheyWaitTests(BeforeSendBase):
    def test_an_unreadable_history_holds_the_rewatches_for_the_next_run(self):
        rewatch = self.new_rewatch(self.when)
        real = self.fake.routes[("GET", "/sync/tracking/watched/history/{target}")]
        self.fake.routes[("GET", "/sync/tracking/watched/history/{target}")] = lambda f, u, q, b: (500, {"error": "X"})
        self.send()
        self.assertEqual(self.tracking, [])
        self.assertFalse(PushRecord.objects.filter(watch_event=rewatch).exists())  # still pending
        self.assertIn("could not be read in full", SyncLog.objects.get(provider="wetrakr").error_message)
        self.fake.routes[("GET", "/sync/tracking/watched/history/{target}")] = real
        self.send()
        self.assertEqual(self.rewatches_sent(), [wetrakr_push._iso(rewatch.watched_at)])

    def test_a_full_last_page_holds_the_ones_not_found(self):
        base = self.when - timedelta(days=400)
        self.history["movies"] += [self.movie_row(base + timedelta(minutes=n)) for n in range(5000)]
        found = self.new_rewatch(base + timedelta(minutes=10))
        unsure = self.new_rewatch(self.when + timedelta(days=1))
        self.send()
        self.assertEqual(self.status_of(found), PushRecord.Status.ALREADY)
        self.assertFalse(PushRecord.objects.filter(watch_event=unsure).exists())
        self.assertEqual(self.tracking, [])

    def test_a_daily_limit_during_the_read_pauses_and_sends_no_rewatch(self):
        rewatch = self.new_rewatch(self.when)
        from .integrations import wetrakr

        with mock.patch("tracker.integrations.wetrakr.compact_rows",
                        side_effect=wetrakr.WeTrakrQuotaError("QUOTA_EXCEEDED", "WeTrakr account daily quota reached")):
            self.send()
        self.assertEqual(self.tracking, [])
        self.assertFalse(PushRecord.objects.filter(watch_event=rewatch).exists())
        self.assertEqual(SyncLog.objects.get(provider="wetrakr").status, SyncLog.Status.PAUSED)




class ReviewPageAfterTheGoAheadTests(RewatchCheckBase):
    """0.221.0: the page says what is going with the next send, and a long
    list has its send button above the titles too."""

    def setUp(self):
        # The same page state as the 0.220.1 review tests: one already
        # there, one missing, one unclear.
        super().setUp()
        self.first_watch(self.when - timedelta(days=100))
        self.history["movies"].append(self.movie_row(self.when - timedelta(days=100)))
        self.rewatch(self.when)
        self.history["movies"].append(self.movie_row(self.when + timedelta(minutes=20)))
        self.missing = self.rewatch(self.when + timedelta(days=1))
        other = Title.objects.create(media_type=MediaType.MOVIE, name="Unheard", year=2011, external_ids={"tmdb": "31"})
        self.rewatch(self.when, other)
        self.check()

    def review(self):
        return self.client.get(reverse("push_rewatch_review", args=["wetrakr"]))

    def test_released_ones_are_mentioned(self):
        key = self.review().context["review"]["missing_key"]
        with mock.patch("tracker.views._dispatch_sync_task_safely"):
            self.client.post(reverse("push_rewatch_send", args=["wetrakr"]), {"key": key})
        page = self.review()
        self.assertContains(page, "1 going with the next send, after your go-ahead")
        self.assertNotContains(page, "Send the")

    def test_a_long_list_has_the_button_above_it_too(self):
        for n in range(11):
            event = self.rewatch(self.when + timedelta(days=2 + n))
            PushRecord.objects.filter(watch_event=event).update(detail=wetrakr_push.MISSING_DETAIL)
        page = self.review()
        self.assertContains(page, "Send the 12 missing", count=2)
        short = PushRecord.objects.filter(detail=wetrakr_push.MISSING_DETAIL).exclude(watch_event=self.missing)
        short.update(detail=wetrakr_push.UNCLEAR_DETAIL)
        self.assertContains(self.review(), "Send the 1 missing", count=1)
