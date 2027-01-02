"""SPL-64: a lighter WeTrakr sync. Asks GET /sync/last_activities first and
stops when nothing moved, reads the journal for what changed, reads the first
big import in compact pages (5,000 plays a request), and slows down on the
limits WeTrakr sends back. Every call goes to the fake WeTrakr
(tracker/fake_wetrakr.py), never the real one."""
from datetime import datetime
from datetime import timezone as dt_timezone
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from . import crypto, tasks
from .fake_wetrakr import FakeWeTrakr, _iso
from .integrations import wetrakr
from .models import (
    ExternalAccount,
    ImportSession,
    InstanceConfig,
    Profile,
    SyncLog,
    Title,
    WatchEvent,
)

START = 1_790_000_000.0  # a fixed moment for seeded watch dates


def tmdb_details(kind, tmdb_id, *args, **kwargs):
    """Stand-in for TMDB: names every title by its id."""
    return {"name": f"TMDB {kind} {tmdb_id}", "year": "2011", "genres": [], "poster_url": ""}


@override_settings(WETRAKR_CLIENT_ID="fake-client-id", WETRAKR_CLIENT_SECRET="")
class WeTrakrSyncBase(TestCase):
    def setUp(self):
        self.fake = FakeWeTrakr()
        # The fake's clock starts at Spool's own, so dates Spool sends match.
        self.now = [timezone.now().timestamp()]
        self.fake.clock = lambda: self.now[0]
        for target in ("tracker.integrations.tmdb.get_full_details", "tracker.integrations.tmdb.find_match",
                       "tracker.integrations.tmdb.find_by_imdb_id"):
            patcher = mock.patch(target, return_value=None)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Spool's clock follows the fake's, so "later" means later for both.
        clock = mock.patch("django.utils.timezone.now",
                           side_effect=lambda: datetime.fromtimestamp(self.now[0], tz=dt_timezone.utc))
        clock.start()
        self.addCleanup(clock.stop)
        sleeper = mock.patch("tracker.tasks.time.sleep")
        self.task_sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        self.profile, self.account = self.person("wren", "tester")

    def person(self, username, fake_user):
        user = User.objects.create_user(username, password="pw-for-tests-only")
        profile = Profile.objects.create(user=user, display_name=username.title())
        access, refresh = self.fake.sign_in(fake_user)
        account = ExternalAccount.objects.create(
            profile=profile, provider=ExternalAccount.Provider.WETRAKR,
            encrypted_access_token=crypto.encrypt(access), encrypted_refresh_token=crypto.encrypt(refresh),
            wetrakr_plan="free", wetrakr_plan_checked_at=timezone.now(),
        )
        return profile, account

    def later(self, seconds=60):
        self.now[0] += seconds

    def sync(self, profile=None):
        """One routine sync; returns the requests it made."""
        before = len(self.fake.calls)
        with self.fake.patched():
            tasks.sync_wetrakr_history((profile or self.profile).id)
        return self.fake.calls[before:]

    def plays(self, profile=None):
        return sorted(
            (e.title.name, e.episode.season if e.episode else None, e.episode.episode if e.episode else None,
             e.watched_at.isoformat())
            for e in WatchEvent.objects.filter(profile=profile or self.profile).select_related("title", "episode")
        )


class AskFirstTests(WeTrakrSyncBase):
    def test_first_sync_after_the_update_is_the_old_read_and_a_quiet_day_then_costs_one_request(self):
        self.fake.add_movie_play(movie_id=11, title="Arrival", release_date="2016-11-11",
                                 watched_at="2026-10-01T20:00:00.000Z")
        self.later()
        first = self.sync()
        # Exactly what earlier versions did: both history targets, no new calls.
        self.assertEqual([path for _, path in first],
                         ["/sync/tracking/watched/history/movies", "/sync/tracking/watched/history/episodes"])
        self.assertEqual(self.plays(), [("Arrival", None, None, "2026-10-01T20:00:00+00:00")])
        self.account.refresh_from_db()
        self.assertIn("journal_mark", self.account.wetrakr_sync_state)

        self.later()
        self.sync()  # stores what last_activities says
        self.later(3600)
        quiet = self.sync()
        self.assertEqual(quiet, [("GET", "/sync/last_activities")])
        self.assertEqual(len(self.plays()), 1)
        self.assertEqual(SyncLog.objects.filter(profile=self.profile).first().status, SyncLog.Status.SUCCESS)

    def test_new_plays_of_known_titles_come_from_the_journal_alone(self):
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-01T20:00:00.000Z")
        self.fake.add_episode_play(show_id=7, show_title="Dark", season=1, number=1,
                                   watched_at="2026-10-02T20:00:00.000Z")
        self.later()
        self.sync()
        self.later()
        self.sync()

        self.later(600)
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-05T20:00:00.000Z")
        self.fake.add_episode_play(show_id=7, show_title="Dark", season=1, number=2, episode_title="Lies",
                                   watched_at="2026-10-05T21:00:00.000Z")
        self.later(60)
        calls = self.sync()
        self.assertEqual([path for _, path in calls], ["/sync/last_activities", "/sync/journal"])
        self.assertEqual(self.plays(), [
            ("Arrival", None, None, "2026-10-01T20:00:00+00:00"),
            ("Arrival", None, None, "2026-10-05T20:00:00+00:00"),
            ("Dark", 1, 1, "2026-10-02T20:00:00+00:00"),
            ("Dark", 1, 2, "2026-10-05T21:00:00+00:00"),
        ])

    def test_a_title_spool_does_not_have_yet_is_read_the_old_way_for_that_target_only(self):
        self.later()
        self.sync()
        self.later()
        self.sync()
        self.later(600)
        self.fake.add_episode_play(show_id=9, show_title="Severance", season=1, number=1,
                                   watched_at="2026-10-06T20:00:00.000Z")
        self.later(60)
        calls = [path for _, path in self.sync()]
        self.assertEqual(calls, ["/sync/last_activities", "/sync/journal", "/sync/tracking/watched/history/episodes"])
        self.assertEqual(self.plays(), [("Severance", 1, 1, "2026-10-06T20:00:00+00:00")])

    def test_a_change_the_journal_does_not_show_yet_is_read_on_the_next_run(self):
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-01T20:00:00.000Z")
        self.later()
        self.sync()
        self.later()
        self.sync()
        self.later(600)
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-07T20:00:00.000Z")
        self.later(1)  # inside the 5 s hold-back
        self.sync()
        self.assertEqual(len(self.plays()), 1)
        self.later(60)
        calls = [path for _, path in self.sync()]
        self.assertIn("/sync/journal", calls)
        self.assertEqual(len(self.plays()), 2)

    def test_a_play_deleted_in_spool_does_not_come_back(self):
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-01T20:00:00.000Z")
        self.later()
        self.sync()  # the old read
        WatchEvent.objects.filter(profile=self.profile).delete()
        self.later(5)
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-02T20:00:00.000Z")
        self.later(60)
        self.sync()  # journal overlaps the old read
        self.assertEqual(self.plays(), [("Arrival", None, None, "2026-10-02T20:00:00+00:00")])

        WatchEvent.objects.filter(profile=self.profile).delete()
        self.later(2)
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-03T20:00:00.000Z")
        self.later(60)
        self.sync()  # journal overlaps the last applied entry
        self.assertEqual(self.plays(), [("Arrival", None, None, "2026-10-03T20:00:00+00:00")])

    def test_a_new_title_inside_the_hold_back_is_not_lost(self):
        self.later()
        self.sync()
        self.later()
        self.sync()
        self.later(600)
        self.fake.add_episode_play(show_id=9, show_title="Severance", season=1, number=1,
                                   watched_at="2026-10-06T20:00:00.000Z")
        self.later(1)  # inside the 5 s hold-back
        self.sync()
        self.assertEqual(self.plays(), [])
        self.later(60)
        self.sync()
        self.assertEqual(self.plays(), [("Severance", 1, 1, "2026-10-06T20:00:00+00:00")])

    def _a_new_play_then_sync_with(self, journal=None, activities=None):
        """A known title, one quiet run, a new play, then a sync whose
        journal (or last_activities) answer is replaced; returns its paths."""
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-01T20:00:00.000Z")
        self.later()
        self.sync()
        self.later()
        self.sync()
        self.later(600)
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-05T20:00:00.000Z")
        self.later(60)
        patches = []
        if journal is not None:
            patches.append(mock.patch("tracker.integrations.wetrakr.fetch_journal_page", side_effect=journal))
        if activities is not None:
            patches.append(mock.patch("tracker.integrations.wetrakr.get_last_activities", side_effect=activities))
        for p in patches:
            p.start()
        try:
            return [path for _, path in self.sync()]
        finally:
            for p in patches:
                p.stop()

    def test_a_journal_error_reads_the_old_way(self):
        import requests

        def fail(*a, **k):
            response = requests.Response()
            response.status_code = 500
            raise requests.HTTPError("500", response=response)

        calls = self._a_new_play_then_sync_with(journal=fail)
        self.assertIn("/sync/tracking/watched/history/movies", calls)
        self.assertEqual(len(self.plays()), 2)
        self.assertEqual(SyncLog.objects.filter(profile=self.profile).first().status, SyncLog.Status.SUCCESS)

    def test_a_journal_in_an_unexpected_shape_reads_the_old_way(self):
        from requests import Response

        real_fetch = wetrakr.fetch_journal_page

        def shaped(*a, **k):
            response = Response()
            response.status_code = 200
            response._content = b'{"journal": "nope"}'
            with mock.patch("tracker.integrations.wetrakr._request", return_value=response):
                return real_fetch(*a, **k)

        calls = self._a_new_play_then_sync_with(journal=shaped)
        self.assertIn("/sync/tracking/watched/history/movies", calls)
        self.assertEqual(len(self.plays()), 2)

    def test_an_empty_journal_while_plays_changed_reads_the_old_way(self):
        calls = self._a_new_play_then_sync_with(journal=lambda *a, **k: ([], None, False))
        self.assertIn("/sync/tracking/watched/history/movies", calls)
        self.assertEqual(len(self.plays()), 2)

    def test_last_activities_in_an_unexpected_shape_reads_the_old_way(self):
        calls = self._a_new_play_then_sync_with(activities=lambda *a, **k: ["not", "an", "object"])
        self.assertIn("/sync/tracking/watched/history/movies", calls)
        self.assertEqual(len(self.plays()), 2)

    def test_an_expired_journal_mark_reads_the_old_way_once(self):
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-01T20:00:00.000Z")
        self.later()
        self.sync()
        self.later()
        self.sync()
        self.later(31 * 86400)
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-11-10T20:00:00.000Z")
        self.later(60)
        calls = [path for _, path in self.sync()]
        self.assertEqual(calls, ["/sync/last_activities", "/sync/journal", "/sync/tracking/watched/history/movies"])
        self.assertEqual(len(self.plays()), 2)
        self.later(60)
        self.assertEqual([path for _, path in self.sync()], ["/sync/last_activities"])

    def test_the_result_is_the_same_as_the_old_read(self):
        """Two people with the same WeTrakr history: one syncs the new way,
        the other is forced down the old read every time."""
        other_profile, other_account = self.person("ash", "twin")
        steps = [
            [("movie", {"movie_id": 11, "title": "Arrival", "watched_at": "2026-10-01T20:00:00.000Z"})],
            [("movie", {"movie_id": 11, "title": "Arrival", "watched_at": "2026-10-03T20:00:00.000Z"}),
             ("episode", {"show_id": 7, "show_title": "Dark", "season": 1, "number": 1,
                              "watched_at": "2026-10-03T21:00:00.000Z"})],
            [],
            [("episode", {"show_id": 7, "show_title": "Dark", "season": 1, "number": 2,
                              "watched_at": "2026-10-04T21:00:00.000Z"}),
             ("movie", {"movie_id": 12, "title": "Heat", "watched_at": "2026-10-04T22:00:00.000Z"})],
        ]
        for step in steps:
            for kind, kwargs in step:
                for fake_user in ("tester", "twin"):
                    adder = self.fake.add_movie_play if kind == "movie" else self.fake.add_episode_play
                    adder(user=fake_user, **kwargs)
            self.later(60)
            self.sync()
            ExternalAccount.objects.filter(pk=other_account.pk).update(wetrakr_sync_state={})
            self.sync(other_profile)
            self.later(600)
        self.assertEqual(self.plays(), self.plays(other_profile))
        self.assertEqual(len(self.plays()), 5)


class FirstImportTests(WeTrakrSyncBase):
    def scan(self):
        session = ImportSession.objects.create(profile=self.profile, source=ImportSession.Source.WETRAKR)
        with self.fake.patched():
            tasks.scan_import_session(session.id)
        session.refresh_from_db()
        return session

    def history_calls(self):
        return [c for c in self.fake.calls if c[1].startswith("/sync/tracking/watched/history")]

    def test_a_first_import_reads_compact_pages_and_names_titles_without_extra_requests(self):
        Title.objects.create(media_type="movie", name="Arrival", year=2016, external_ids={"wetrakr": "11"})
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-01T20:00:00.000Z")
        self.fake.add_movie_play(movie_id=12, title="Heat", tmdb=949, watched_at="2026-10-02T20:00:00.000Z")
        self.fake.add_episode_play(show_id=7, show_title="Dark", tmdb=70523, season=1, number=1,
                                   watched_at="2026-10-03T20:00:00.000Z")
        with mock.patch("tracker.integrations.tmdb.get_full_details", side_effect=tmdb_details):
            session = self.scan()
        self.assertEqual(session.status, ImportSession.Status.READY)
        self.assertEqual(len(self.history_calls()), 2)  # one compact page per target
        names = sorted(session.candidates.values_list("title_name", "season", "episode"))
        self.assertEqual(names, [("Arrival", None, None), ("TMDB movie 949", None, None), ("TMDB tv 70523", 1, 1)])

    def test_compact_pages_hold_up_to_5000_plays(self):
        for n in range(3):
            self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at=f"2026-10-0{n + 1}T20:00:00.000Z")
        Title.objects.create(media_type="movie", name="Arrival", year=2016, external_ids={"wetrakr": "11"})
        with mock.patch("tracker.integrations.wetrakr.requests.request",
                        side_effect=lambda method, url, **kw: self.fake.response(method, url, **kw)) as request:
            session = ImportSession.objects.create(profile=self.profile, source=ImportSession.Source.WETRAKR)
            tasks.scan_import_session(session.id)
        params = [c.kwargs.get("params") or {} for c in request.call_args_list if "history" in c.args[1]]
        self.assertTrue(all(p.get("compact") == "true" and p.get("limit") == 5000 for p in params))
        self.assertTrue(all("page" not in p for p in params))

    def test_a_title_nobody_can_name_is_read_in_full_by_its_own_moment(self):
        self.fake.add_movie_play(movie_id=31, title="Obscure Film", release_date="1999-02-02",
                                 watched_at="2026-10-01T20:00:00.000Z")
        session = self.scan()
        self.assertEqual(list(session.candidates.values_list("title_name", "year")), [("Obscure Film", 1999)])
        lookup = [c for c in self.history_calls()]
        self.assertEqual(len(lookup), 3)  # compact movies, the one lookup, compact episodes

    def test_many_nameless_titles_switch_that_target_back_to_normal_pages(self):
        for n in range(wetrakr.COMPACT_LOOKUP_LIMIT + 1):
            self.fake.add_movie_play(movie_id=100 + n, title=f"Film {n}", watched_at=_iso(START + n * 60))
        session = self.scan()
        self.assertEqual(session.candidates.count(), wetrakr.COMPACT_LOOKUP_LIMIT + 1)
        self.assertEqual(session.candidates.filter(title_name__startswith="Film ").count(),
                         wetrakr.COMPACT_LOOKUP_LIMIT + 1)

    def test_too_many_nameless_titles_on_a_later_page_read_the_target_again_without_errors(self):
        Title.objects.create(media_type="movie", name="Arrival", year=2016, external_ids={"wetrakr": "11"})
        for n in range(3):  # page 1: named
            self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at=_iso(START + 9000 + n))
        for n in range(3):  # page 2: nobody can name these
            self.fake.add_movie_play(movie_id=200 + n, title=f"Film {n}", watched_at=_iso(START + n))
        with mock.patch.object(wetrakr, "COMPACT_PAGE_SIZE", 3), mock.patch.object(wetrakr, "COMPACT_LOOKUP_LIMIT", 1):
            session = self.scan()
        self.assertEqual(session.status, ImportSession.Status.READY)
        self.assertEqual(session.candidates.count(), 6)
        self.assertFalse(session.candidates.filter(status="failed").exists())

    @override_settings(WETRAKR_QUOTA_HEADROOM=-1)  # test WeTrakr's own 429, not the early pause
    def test_a_paused_first_import_carries_on_where_it_stopped(self):
        Title.objects.create(media_type="movie", name="Arrival", year=2016, external_ids={"wetrakr": "11"})
        for n in range(5):
            self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at=f"2026-10-0{n + 1}T20:00:00.000Z")
        self.fake.add_episode_play(show_id=7, show_title="Dark", tmdb=70523, season=1, number=1,
                                   watched_at="2026-10-09T20:00:00.000Z")
        self.fake.plans["tester"] = "vip"
        self.fake.user_quota = 3  # plan check + 2 pages, then QUOTA_EXCEEDED
        with mock.patch.object(wetrakr, "COMPACT_PAGE_SIZE", 2), \
                mock.patch("tracker.integrations.tmdb.get_full_details", side_effect=tmdb_details):
            session = self.scan()
            self.assertEqual(session.status, ImportSession.Status.PAUSED)
            self.assertTrue(session.source_metadata["wetrakr_cursor"].startswith("compact:movies:"))
            self.assertEqual(len(session.source_metadata["wetrakr_raw_items"]), 4)

            self.fake.used_today.clear()  # the next UTC day
            self.fake.user_quota = 1000
            before = len(self.fake.calls)
            with self.fake.patched():
                tasks.scan_import_session(session.id)
        session.refresh_from_db()
        self.assertEqual(session.status, ImportSession.Status.READY)
        self.assertEqual(session.candidates.count(), 6)
        # Carried on from the cursor: one more movie page, then episodes, no plan check again.
        self.assertEqual([p for _, p in self.fake.calls[before:]],
                         ["/sync/tracking/watched/history/movies", "/sync/tracking/watched/history/episodes"])


class LimitTests(WeTrakrSyncBase):
    def test_a_low_daily_quota_header_pauses_until_the_next_day_on_any_plan(self):
        self.account.wetrakr_plan = "vip"
        self.account.save()
        self.fake.user_quota = 1000
        self.fake.used_today["tester"] = 960  # 40 left, under the 50 headroom
        self.sync()
        self.account.refresh_from_db()
        self.assertEqual(self.account.wetrakr_sync_state.get("quota_low_on"), timezone.now().date().isoformat())
        calls = self.sync()
        self.assertEqual(calls, [])
        self.assertEqual(SyncLog.objects.filter(profile=self.profile).first().status, SyncLog.Status.PAUSED)

    def test_a_low_app_quota_header_pauses_every_account(self):
        self.fake.app_used_today = self.fake.app_quota - 10
        self.sync()
        cfg = InstanceConfig.load()
        self.assertGreaterEqual(cfg.wetrakr_app_quota_count, 900)
        _, other = self.person("ash", "twin")
        self.assertEqual(self.sync(other.profile), [])

    def test_an_almost_empty_minute_waits_for_its_reset(self):
        self.fake.minute_limits["read"] = 3
        self.sync()  # two history reads leave one in the window
        self.task_sleep.assert_called()
        self.assertLessEqual(self.task_sleep.call_args.args[0], 60)

    def test_a_full_minute_answers_429_and_is_retried_after_retry_after(self):
        self.fake.minute_limits["read"] = 1
        self.task_sleep.side_effect = lambda seconds: None

        def wait(seconds):
            self.later(61)

        with mock.patch("tracker.integrations.wetrakr.time.sleep", side_effect=wait) as wetrakr_sleep:
            self.sync()
        wetrakr_sleep.assert_called()
        self.assertEqual(SyncLog.objects.filter(profile=self.profile).first().status, SyncLog.Status.SUCCESS)

    @override_settings(WETRAKR_QUOTA_HEADROOM=-1)  # test WeTrakr's own 429, not the early pause
    def test_the_daily_limit_answer_pauses_and_the_next_run_reads_the_same_changes(self):
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-01T20:00:00.000Z")
        self.later()
        self.sync()
        self.later()
        self.sync()
        self.later(600)
        self.fake.add_movie_play(movie_id=11, title="Arrival", watched_at="2026-10-08T20:00:00.000Z")
        self.later(60)
        self.account.wetrakr_plan = "vip"
        self.account.save()
        self.fake.user_quota = self.fake.used_today["tester"] + 1  # last_activities, then QUOTA_EXCEEDED
        self.sync()
        self.assertEqual(len(self.plays()), 1)
        self.assertEqual(SyncLog.objects.filter(profile=self.profile).first().status, SyncLog.Status.PAUSED)
        self.fake.user_quota = 1000
        self.later(60)
        self.sync()
        self.assertEqual(len(self.plays()), 2)

    def test_limit_headers_parse(self):
        limits = wetrakr.limits_from_headers({"X-Quota-Remaining": "12", "RateLimit-Reset": "30", "X-Quota-Limit": "x"})
        self.assertEqual(limits, {"user_remaining": 12, "minute_reset": 30})


class FakeServerTests(TestCase):
    def test_compact_and_cursor_rules_follow_the_docs(self):
        fake = FakeWeTrakr()
        access, _ = fake.sign_in()
        headers = {"Authorization": f"Bearer {access}", "wetrakr-api-key": fake.client_id}
        url = "https://x/sync/tracking/watched/history/movies"
        self.assertEqual(fake.handle("GET", url, {"compact": "true", "page": 1}, headers=headers)[1]["error"],
                         "CURSOR_REQUIRED")
        self.assertEqual(fake.handle("GET", url, {"after": "c1"}, headers=headers)[1]["error"],
                         "CURSOR_NEEDS_COMPACT")
        expired = fake.handle("GET", "https://x/sync/journal", {"from_date": "2020-01-01T00:00:00Z"}, headers=headers)
        self.assertEqual((expired[0], expired[1]["error"]), (400, "JOURNAL_EXPIRED"))

    def test_every_answer_carries_the_minute_window(self):
        fake = FakeWeTrakr()
        access, _ = fake.sign_in()
        headers = {"Authorization": f"Bearer {access}", "wetrakr-api-key": fake.client_id}
        _, _, extra = fake.handle("GET", "https://x/sync/last_activities", headers=headers)
        self.assertEqual(extra["RateLimit-Remaining"], "199")
        self.assertIn("X-Quota-Remaining", extra)

