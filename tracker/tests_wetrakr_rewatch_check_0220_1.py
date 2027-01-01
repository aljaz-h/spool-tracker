"""0.220.1: unconfirmed WeTrakr rewatches are settled from WeTrakr's own
history (compact pages), not sent again blind. Every call goes to the fake
WeTrakr, never the real one."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import tasks, wetrakr_push
from .fake_wetrakr import FakeWeTrakr
from .models import Episode, ExternalAccount, MediaType, Profile, PushRecord, SyncLog, Title, WatchEvent


@override_settings(WETRAKR_CLIENT_ID="fake-client-id", WETRAKR_CLIENT_SECRET="", WETRAKR_REDIRECT_URI="")
class RewatchCheckBase(TestCase):
    def setUp(self):
        self.fake = FakeWeTrakr()
        self.user = User.objects.create_user("rw", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Rue")
        self.client.force_login(self.user)
        access, refresh = self.fake.sign_in()
        self.account = ExternalAccount.objects.create(
            profile=self.profile, provider="wetrakr", redirect_uri="", sync_direction="push",
            push_confirmed_at=timezone.now(), push_options=["rewatches"], push_options_confirmed=["rewatches"],
            wetrakr_plan="free",
        )
        self.account.set_access_token(access)
        self.account.set_refresh_token(refresh)
        self.account.save()
        self.movie = Title.objects.create(media_type=MediaType.MOVIE, name="Fathom", year=2020,
                                          external_ids={"tmdb": "99"})
        self.show = Title.objects.create(media_type=MediaType.TV, name="Silo", year=2023,
                                         external_ids={"tmdb": "125988", "wetrakr": "700"})
        self.when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        self.history = {"movies": [], "episodes": []}  # what WeTrakr holds, as compact rows
        self.tracking = []  # bodies POSTed to /sync/tracking
        self.fake.routes[("GET", "/plan-usage")] = lambda fake, user, q, b: (200, {"plan": "free"})
        self.fake.routes[("GET", "/sync/tracking/watched/history/{target}")] = self._history
        self.fake.routes[("POST", "/sync/tracking")] = self._track

    # ---- the fake's history and writes -----------------------------------

    def _history(self, fake, user, query, body):
        if query.get("compact") != "true" or "page" in query:
            return 400, {"error": "CURSOR_REQUIRED"}
        rows = sorted(self.history[query["target"]], key=lambda r: r["watched_at"], reverse=True)
        limit = min(int(query.get("limit", 100)), 5000)
        start = int((query.get("after") or "c0")[1:])
        headers = {"X-Pagination-Next": f"c{start + limit}"} if start + limit < len(rows) else {}
        return 200, rows[start:start + limit], headers

    def _track(self, fake, user, query, body):
        # As the real WeTrakr answers: added.plays names only play_id.
        self.tracking.append(body)
        return 200, {"added": {"movies": 1, "plays": [{"play_id": "p-new"}]}}

    def movie_row(self, when, tmdb="99", wetrakr_id=5):
        return {"type": "movie", "id": wetrakr_id, "ids": {"tmdb": int(tmdb)}, "play_id": f"p{len(self.history['movies'])}",
                "watched_at": wetrakr_push._iso(when)}

    def episode_row(self, when, season, number):
        return {"type": "episode", "id": 9000 + number, "ids": {}, "play_id": f"e{len(self.history['episodes'])}",
                "watched_at": wetrakr_push._iso(when), "show_id": 700, "show_ids": {"tmdb": 125988},
                "season_id": 80, "season_number": season, "number": number}

    # ---- Spool's side ----------------------------------------------------

    def rewatch(self, when, title=None, episode=None, status=PushRecord.Status.UNCERTAIN, old=True):
        event = WatchEvent.objects.create(profile=self.profile, title=title or self.movie, episode=episode,
                                          watched_at=when, is_rewatch=True)
        record = PushRecord.objects.create(profile=self.profile, provider="wetrakr", watch_event=event, status=status,
                                           detail="WeTrakr's answer did not name this play")
        if old:  # written a while ago (a play just written may not show yet)
            PushRecord.objects.filter(pk=record.pk).update(updated_at=timezone.now() - timedelta(days=1))
        return event

    def first_watch(self, when, title=None, episode=None):
        event = WatchEvent.objects.create(profile=self.profile, title=title or self.movie, episode=episode, watched_at=when)
        PushRecord.objects.create(profile=self.profile, provider="wetrakr", watch_event=event, status=PushRecord.Status.SENT)
        return event

    def status_of(self, event):
        return PushRecord.objects.get(provider="wetrakr", watch_event=event).status

    def check(self):
        with self.fake.patched():
            return tasks.check_wetrakr_rewatches(self.profile.id)

    def send(self):
        with self.fake.patched(), mock.patch.object(tasks.check_wetrakr_rewatches, "apply_async") as queued:
            tasks.push_wetrakr_history(self.profile.id)
        return queued


class SettledFromTheHistoryTests(RewatchCheckBase):
    def test_found_is_sent_missing_goes_again_next_run(self):
        self.first_watch(self.when - timedelta(days=100))
        self.history["movies"].append(self.movie_row(self.when - timedelta(days=100)))
        found = self.rewatch(self.when)
        missing = self.rewatch(self.when + timedelta(hours=1))
        self.history["movies"].append(self.movie_row(self.when))
        self.check()
        self.assertEqual(self.status_of(found), PushRecord.Status.SENT)
        self.assertEqual(self.status_of(missing), PushRecord.Status.ERROR)  # pending again
        log = SyncLog.objects.get(provider="wetrakr")
        self.assertEqual(log.status, SyncLog.Status.SUCCESS)
        self.assertEqual(log.error_message, "Checked 2 unconfirmed rewatches: 1 found on WeTrakr, 1 not there, sent next time")
        # The next run sends only the missing one.
        self.send()
        sent = [m["tracked_at"] for body in self.tracking for m in body.get("movies", [])]
        self.assertEqual(sent, [wetrakr_push._iso(missing.watched_at)])

    def test_episodes_match_on_season_episode_and_second(self):
        s1e1 = Episode.objects.create(title=self.show, season=1, episode=1)
        s1e2 = Episode.objects.create(title=self.show, season=1, episode=2)
        self.history["episodes"] += [self.episode_row(self.when - timedelta(days=9), 1, 1),
                                     self.episode_row(self.when, 1, 1),
                                     self.episode_row(self.when - timedelta(days=9), 1, 2)]
        right = self.rewatch(self.when, self.show, s1e1)
        wrong_episode = self.rewatch(self.when, self.show, s1e2)  # S1E2 is there, not at this time
        self.check()
        self.assertEqual(self.status_of(right), PushRecord.Status.SENT)
        self.assertEqual(self.status_of(wrong_episode), PushRecord.Status.ERROR)

    def test_a_play_at_that_second_confirms_every_watch_there(self):
        # Never sent again when WeTrakr has a play at that moment: sending
        # would put two plays at one second.
        self.history["movies"].append(self.movie_row(self.when))
        a = self.rewatch(self.when)
        b = self.rewatch(self.when)
        self.check()
        self.assertEqual([self.status_of(a), self.status_of(b)], [PushRecord.Status.SENT, PushRecord.Status.SENT])

    def test_an_echo_of_a_wetrakr_watch_at_the_same_second_is_not_sent_again(self):
        self.history["movies"].append(self.movie_row(self.when))
        WatchEvent.objects.create(profile=self.profile, title=self.movie, watched_at=self.when, source="wetrakr")
        rewatch = self.rewatch(self.when)
        self.check()
        self.assertEqual(self.status_of(rewatch), PushRecord.Status.SENT)
        self.send()
        self.assertEqual(self.tracking, [])

    def test_a_just_written_record_is_never_called_not_there(self):
        self.history["movies"].append(self.movie_row(self.when - timedelta(days=9)))
        fresh = self.rewatch(self.when, old=False)
        self.check()
        self.assertEqual(self.status_of(fresh), PushRecord.Status.UNCERTAIN)

    def test_a_watch_older_than_the_oldest_play_read_stays_unconfirmed(self):
        self.history["movies"].append(self.movie_row(self.when))
        older = self.rewatch(self.when - timedelta(days=9))
        self.check()
        self.assertEqual(self.status_of(older), PushRecord.Status.UNCERTAIN)

    def test_ids_that_match_nothing_stay_unconfirmed(self):
        self.history["movies"].append(self.movie_row(self.when - timedelta(days=3), tmdb="12345", wetrakr_id=77))
        rewatch = self.rewatch(self.when)
        self.check()
        self.assertEqual(self.status_of(rewatch), PushRecord.Status.UNCERTAIN)  # never guessed

    def test_a_play_a_second_off_stays_unconfirmed(self):
        self.history["movies"].append(self.movie_row(self.when + timedelta(seconds=1)))
        rewatch = self.rewatch(self.when)
        self.check()
        self.assertEqual(self.status_of(rewatch), PushRecord.Status.UNCERTAIN)

    def test_a_wetrakr_id_alone_matches_too(self):
        s1e1 = Episode.objects.create(title=self.show, season=1, episode=1)
        row = self.episode_row(self.when, 1, 1)
        row["show_ids"] = {}
        self.history["episodes"].append(row)
        rewatch = self.rewatch(self.when, self.show, s1e1)
        self.check()
        self.assertEqual(self.status_of(rewatch), PushRecord.Status.SENT)

    def test_pages_of_5000_walked_with_after(self):
        base = self.when - timedelta(days=400)
        self.history["movies"] += [self.movie_row(base + timedelta(minutes=n)) for n in range(5001)]
        rewatch = self.rewatch(base)  # the oldest: on the second page
        self.check()
        self.assertEqual(self.status_of(rewatch), PushRecord.Status.SENT)
        pages = [c for c in self.fake.calls if c == ("GET", "/sync/tracking/watched/history/movies")]
        self.assertEqual(len(pages), 2)
        self.assertNotIn(("GET", "/sync/tracking/watched/history/episodes"), self.fake.calls)  # none to check


class NothingChangesWhenUnsureTests(RewatchCheckBase):
    def test_a_full_last_page_without_a_next_one_calls_nothing_not_there(self):
        base = self.when - timedelta(days=400)
        self.history["movies"] += [self.movie_row(base + timedelta(minutes=n)) for n in range(5000)]
        found = self.rewatch(base + timedelta(minutes=10))
        missing = self.rewatch(base + timedelta(minutes=20, seconds=30))
        self.check()  # exactly 5,000 rows and no next page: maybe cut short
        self.assertEqual(self.status_of(found), PushRecord.Status.SENT)
        self.assertEqual(self.status_of(missing), PushRecord.Status.UNCERTAIN)

    def test_one_unreadable_row_among_good_ones_still_settles_the_rest(self):
        self.history["movies"] += [self.movie_row(self.when - timedelta(days=9)), self.movie_row(self.when)]
        bad = self.movie_row(self.when + timedelta(hours=5))
        del bad["id"], bad["ids"]
        self.history["movies"].append(bad)
        found = self.rewatch(self.when)
        missing = self.rewatch(self.when + timedelta(hours=1))
        near_bad = self.rewatch(self.when + timedelta(hours=5, seconds=1))
        with self.assertLogs("tracker.wetrakr_push", level="WARNING"):
            self.check()
        self.assertEqual(self.status_of(found), PushRecord.Status.SENT)
        self.assertEqual(self.status_of(missing), PushRecord.Status.ERROR)
        self.assertEqual(self.status_of(near_bad), PushRecord.Status.UNCERTAIN)  # might be that row


    def test_an_answer_in_an_unknown_shape_changes_nothing_and_names_fields_only(self):
        rewatch = self.rewatch(self.when)
        self.fake.routes[("GET", "/sync/tracking/watched/history/{target}")] = (
            lambda fake, user, q, b: (200, [{"play_id": "p1", "secret_value": "do-not-log"}])
        )
        with self.assertLogs("tracker.wetrakr_push", level="WARNING") as logs:
            self.check()
        self.assertEqual(self.status_of(rewatch), PushRecord.Status.UNCERTAIN)
        log = SyncLog.objects.get(provider="wetrakr")
        self.assertEqual(log.status, SyncLog.Status.FAILED)
        self.assertIn("play_id, secret_value", log.error_message)
        self.assertNotIn("do-not-log", log.error_message + " ".join(logs.output))

    def test_a_daily_limit_on_page_two_changes_nothing(self):
        base = self.when - timedelta(days=400)
        self.history["movies"] += [self.movie_row(base + timedelta(minutes=n)) for n in range(5001)]
        first = self.rewatch(self.when - timedelta(days=400) + timedelta(minutes=5000))  # on page 1
        real = tasks._ensure_wetrakr_budget
        calls = []

        def budget(account, cfg):
            calls.append(1)
            if len(calls) == 2:
                from .integrations import wetrakr

                raise wetrakr.WeTrakrQuotaError("QUOTA_EXCEEDED", "WeTrakr account daily quota reached")
            return real(account, cfg)

        with mock.patch("tracker.tasks._ensure_wetrakr_budget", side_effect=budget):
            self.check()
        self.assertEqual(self.status_of(first), PushRecord.Status.UNCERTAIN)
        self.assertEqual(SyncLog.objects.get(provider="wetrakr").status, SyncLog.Status.PAUSED)

    def test_each_page_is_counted_against_the_daily_limit(self):
        self.rewatch(self.when)
        before = ExternalAccount.objects.get(pk=self.account.pk).wetrakr_quota_count
        self.check()
        self.assertEqual(ExternalAccount.objects.get(pk=self.account.pk).wetrakr_quota_count, before + 1)

    def test_a_used_up_daily_limit_reads_nothing(self):
        self.rewatch(self.when)
        ExternalAccount.objects.filter(pk=self.account.pk).update(
            wetrakr_quota_count=10_000, wetrakr_quota_date=timezone.now().date()
        )
        self.check()
        self.assertNotIn(("GET", "/sync/tracking/watched/history/movies"), self.fake.calls)


class TheUnconfirmedFrom0220Tests(RewatchCheckBase):
    """0.220.0 left every rewatch unconfirmed (added.plays names only
    play_id). They are checked, not sent again first."""

    def test_a_send_with_nothing_new_sends_none_of_them_and_queues_the_check(self):
        old = [self.rewatch(self.when + timedelta(minutes=n)) for n in range(5)]
        queued = self.send()
        self.assertEqual(self.tracking, [])  # none sent again
        queued.assert_called_once()
        self.assertEqual(queued.call_args.kwargs["args"], [self.profile.id])
        self.assertEqual(queued.call_args.kwargs["countdown"], tasks.REWATCH_CHECK_DELAY)
        self.history["movies"] += [self.movie_row(e.watched_at) for e in old]
        self.check()
        self.assertEqual({self.status_of(e) for e in old}, {PushRecord.Status.SENT})

    def test_a_send_that_leaves_new_ones_queues_the_check_and_logs_field_names_only(self):
        WatchEvent.objects.create(profile=self.profile, title=self.movie, watched_at=self.when, is_rewatch=True)
        with self.assertLogs("tracker.wetrakr_push", level="INFO") as logs:
            queued = self.send()
        self.assertEqual(PushRecord.objects.get(provider="wetrakr").status, PushRecord.Status.UNCERTAIN)
        queued.assert_called_once()
        self.assertIn("WeTrakr added.plays entry fields: play_id", " ".join(logs.output))
        self.assertNotIn("p-new", " ".join(logs.output))
        note = SyncLog.objects.get(provider="wetrakr", direction="push").error_message
        self.assertIn("Spool checks WeTrakr's history for them shortly", note)

    def test_no_check_when_nothing_is_unconfirmed(self):
        self.first_watch(self.when)
        self.assertFalse(self.send().called)
        with self.fake.patched():
            tasks.check_wetrakr_rewatches(self.profile.id)
        self.assertNotIn(("GET", "/sync/tracking/watched/history/movies"), self.fake.calls)


class CheckAgainTests(RewatchCheckBase):
    def test_the_card_offers_check_again_not_retry_anyway(self):
        self.rewatch(self.when)
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, "Check again")
        self.assertNotContains(resp, "Retry anyway")
        self.assertNotContains(resp, "counted twice")

    def test_check_again_runs_the_check(self):
        rewatch = self.rewatch(self.when)
        self.history["movies"].append(self.movie_row(self.when))
        run_now = lambda task, args, **kw: task(*args)
        with self.fake.patched(), mock.patch("tracker.views._dispatch_sync_task_safely", side_effect=run_now):
            self.client.post(reverse("push_check_uncertain", args=["wetrakr"]))
        self.assertEqual(self.status_of(rewatch), PushRecord.Status.SENT)
        self.assertEqual(self.tracking, [])  # nothing sent from there

    def test_the_old_retry_address_is_gone(self):
        from django.urls import NoReverseMatch

        with self.assertRaises(NoReverseMatch):
            reverse("push_retry_uncertain", args=["wetrakr"])
