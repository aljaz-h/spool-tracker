"""SPL-69: WeTrakr's community rating on title pages. Off by default, per
person; fetched in the background only for a title someone opens, kept for a
day, read with the app key only. A slow or down WeTrakr never holds up the
page. Every call goes to the fake WeTrakr's public catalog."""
from unittest import mock

import requests
from django.conf import settings
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from . import tasks, wetrakr_score
from .integrations import wetrakr
from .models import InstanceConfig, MediaType, Title, WeTrakrScore
from .tests_wetrakr_pull_spl65 import PullBase


class ScoreBase(PullBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("tracker.integrations.tmdb.get_full_details", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.account.wetrakr_show_score = True
        self.account.save()
        self.arrival_id = self.fake.add_catalog_title(
            "movie", title="Arrival", tmdb=329865, imdb="tt2543164", community=7.4, votes=120, rating=6.1)
        self.started = []
        self.run_fetch = True

    def _run_now(self, task, args, timeout=2.0):
        if task is tasks.fetch_wetrakr_score:
            self.started.append(args[0])
            if not self.run_fetch:
                return
        with self.fake.patched():
            task(*args)

    def open(self, title=None):
        return self.client.get(reverse("title_detail", args=[(title or self.arrival).pk]))

    def reads(self):
        return [path for path, _query, _headers in self.fake.catalog_calls]

    def slot(self, title=None):
        """What the waiting slot asks for: the whole scores block again."""
        return self.client.get(reverse("title_rating_pills_partial", args=[(title or self.arrival).pk]))


class OffByDefaultTests(ScoreBase):
    def test_nothing_is_shown_or_fetched_until_switched_on(self):
        self.account.wetrakr_show_score = False
        self.account.save()
        page = self.open()
        self.open()
        self.assertNotContains(page, "WeTrakr community rating")
        self.assertEqual(self.fake.catalog_calls, [])
        self.assertEqual(self.started, [])
        self.assertFalse(WeTrakrScore.objects.exists())

    def test_the_switch_is_on_the_card_in_any_direction(self):
        self.account.wetrakr_show_score = False
        self.account.save()
        page = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(page, "Show WeTrakr's community rating")
        self.client.post(reverse("wetrakr_score_option"), {"on": "1"})
        self.account.refresh_from_db()
        self.assertTrue(self.account.wetrakr_show_score)
        self.client.post(reverse("wetrakr_score_option"), {"on": "0"})
        self.account.refresh_from_db()
        self.assertFalse(self.account.wetrakr_show_score)

    @override_settings(WETRAKR_CLIENT_ID="")
    def test_hidden_when_the_server_has_no_wetrakr_key(self):
        InstanceConfig.objects.filter(pk=InstanceConfig.load().pk).update(wetrakr_client_id="")
        page = self.open()
        self.assertNotContains(page, "WeTrakr community rating")
        self.assertEqual(self.started, [])

    def test_hidden_when_the_person_is_not_connected(self):
        self.account.encrypted_access_token = ""
        self.account.save()
        page = self.open()
        self.assertNotContains(page, "WeTrakr community rating")
        self.assertEqual(self.started, [])


class ScoreTests(ScoreBase):
    def test_shows_the_community_score_votes_and_link(self):
        self.open()  # starts the fetch
        page = self.open()
        self.assertContains(page, "WeTrakr community rating")
        self.assertContains(page, "WeTrakr, 120 votes")
        self.assertContains(page, '<span class="ext-score-value">7.4</span>', html=False)
        self.assertContains(page, 'href="https://wetrakr.com"')
        # Never the plain rating, an average of several sources.
        self.assertNotContains(page, ">6.1<")
        self.assertNotIn("No scores yet", page.content.decode())

    def test_reads_carry_the_app_key_only_and_leave_the_title_alone(self):
        before = dict(self.arrival.external_ids)
        self.open()
        self.assertTrue(self.fake.catalog_calls)
        for _path, _query, headers in self.fake.catalog_calls:
            self.assertNotIn("Authorization", headers)
            self.assertEqual(headers.get("wetrakr-api-key"), "fake-client-id")
        self.arrival.refresh_from_db()
        self.assertEqual(self.arrival.external_ids, before)
        # The person's own daily requests are not spent; the app's are.
        self.account.refresh_from_db()
        self.assertEqual(self.account.wetrakr_quota_count, 0)
        self.assertEqual(InstanceConfig.load().wetrakr_app_quota_count, 1)

    def test_opening_the_page_again_makes_no_new_request(self):
        self.open()
        self.assertEqual(self.reads(), ["/media/external/tmdb/329865"])
        for _ in range(3):
            self.open()
            self.slot()
        self.assertEqual(len(self.reads()), 1)
        self.assertEqual(len(self.started), 1)
        # A day later: one read, by the WeTrakr id kept from the first.
        self.later(25 * 3600)
        self.fake.catalog[("movie", self.arrival_id)]["ratings"]["wetrakr"]["audience"] = {"rating": 7.6, "votes": 121}
        self.open()
        self.assertEqual(self.reads()[1:], [f"/movies/{self.arrival_id}"])
        self.assertContains(self.open(), "WeTrakr, 121 votes")

    def test_the_score_is_read_on_a_10_scale(self):
        self.assertEqual(wetrakr.community_score(
            {"ratings": {"wetrakr": {"audience": {"rating": 74, "votes": 9, "base": 100}}}}), (7.4, 9))
        self.assertEqual(wetrakr.community_score(
            {"ratings": {"wetrakr": {"audience": {"rating": 74, "votes": 9, "base": 100, "normalized_rating": 7.4}}}}),
            (7.4, 9))
        self.assertEqual(wetrakr.community_score({"rating": 6.1, "ratings": {"imdb": {}}}), (None, 0))
        self.assertIsNone(wetrakr.community_score({"rating": 6.1}))

    def test_hidden_without_votes(self):
        self.fake.catalog[("movie", self.arrival_id)]["ratings"]["wetrakr"]["audience"] = {"rating": 0, "votes": 0}
        self.open()
        page = self.open()
        self.assertNotContains(page, "WeTrakr community rating")
        self.assertNotContains(page, "hx-target=\"#rating-pills-")

    def test_ratings_without_a_community_score_show_nothing(self):
        del self.fake.catalog[("movie", self.arrival_id)]["ratings"]["wetrakr"]
        self.open()
        self.assertNotContains(self.open(), "WeTrakr community rating")
        self.assertEqual(self.reads(), ["/media/external/tmdb/329865"])

    def test_an_answer_without_ratings_is_read_again_by_id(self):
        media = self.fake.catalog[("movie", self.arrival_id)]
        ratings = media.pop("ratings")
        original = self.fake._catalog

        def catalog(path, query, headers):
            status, data, extra = original(path, query, headers)
            if path.startswith("/movies/"):
                data = {**data, "ratings": ratings}
            return status, data, extra

        self.fake._catalog = catalog
        self.open()
        self.assertContains(self.open(), "WeTrakr, 120 votes")
        self.assertEqual(self.reads(), ["/media/external/tmdb/329865", f"/movies/{self.arrival_id}"])

    def test_a_title_wetrakr_does_not_have_is_not_asked_for_again_soon(self):
        self.fake.catalog.clear()
        self.arrival.external_ids = {**self.arrival.external_ids, "imdb": "tt2543164"}
        self.arrival.save()
        self.open()
        self.later(2 * 86400)
        page = self.open()
        self.assertNotContains(page, "WeTrakr community rating")
        # tmdb, then the IMDb id; nothing more for a week.
        self.assertEqual(self.reads(), ["/media/external/tmdb/329865", "/media/external/imdb/tt2543164"])

    def test_the_score_stays_after_rating_the_title(self):
        self.open()
        self.client.post(reverse("title_rate", args=[self.arrival.pk]), {"rating": "8"})
        pills = self.client.get(reverse("title_rating_pills_partial", args=[self.arrival.pk]))
        self.assertContains(pills, "WeTrakr, 120 votes")
        self.assertContains(self.open(), "WeTrakr, 120 votes")

    def test_an_anime_movie_is_looked_up_as_a_movie(self):
        film = Title.objects.create(media_type=MediaType.ANIME, name="Your Name", year=2016,
                                    external_ids={"tmdb": "372058", "tmdb_kind": "movie"})
        self.fake.add_catalog_title("movie", title="Your Name", tmdb=372058, community=8.6, votes=40)
        self.open(film)
        self.assertEqual(self.fake.catalog_calls[0][1].get("type"), "movie")
        self.assertContains(self.open(film), "WeTrakr, 40 votes")

    def test_a_show_id_answered_for_a_movie_shows_nothing(self):
        show_id = self.fake.add_catalog_title("show", title="Dark", tmdb=70523, community=8.8, votes=300)
        self.arrival.external_ids = {**self.arrival.external_ids, "wetrakr": str(show_id)}
        self.arrival.save()
        self.open()
        self.assertNotContains(self.open(), "WeTrakr community rating")


class SlowOrDownTests(ScoreBase):
    def test_the_page_never_waits_for_wetrakr(self):
        self.run_fetch = False  # the worker has not got to it yet
        with mock.patch("tracker.integrations.wetrakr.requests.get", side_effect=AssertionError("no request in the page")):
            page = self.open()
            slot = self.slot()
        self.assertEqual(self.started, [self.arrival.pk])
        # The slot asks again while the fetch runs.
        self.assertContains(page, f'hx-target="#rating-pills-{self.arrival.pk}"')
        self.assertContains(slot, 'hx-trigger="every 3s"')

    def test_a_timeout_ends_the_waiting_and_is_not_retried_at_once(self):
        self.run_fetch = False
        self.open()
        with mock.patch("tracker.integrations.wetrakr.requests.get", side_effect=requests.Timeout("slow")):
            tasks.fetch_wetrakr_score(self.arrival.pk)
        slot = self.slot()
        self.assertNotContains(slot, 'hx-target="#rating-pills-')
        self.assertNotContains(slot, "WeTrakr community rating")
        self.open()
        self.assertEqual(self.started, [self.arrival.pk])  # not again for a while
        self.later(31 * 60)
        self.open()
        self.assertEqual(len(self.started), 2)

    def test_the_score_replaces_no_scores_yet_when_it_comes_in(self):
        self.run_fetch = False
        page = self.open()
        self.assertContains(page, "No scores yet")
        self._fetch()
        slot = self.slot()
        self.assertContains(slot, "WeTrakr, 120 votes")
        self.assertNotContains(slot, "No scores yet")
        self.assertContains(slot, f'id="rating-pills-{self.arrival.pk}"')

    def _fetch(self):
        with self.fake.patched():
            tasks.fetch_wetrakr_score(self.arrival.pk)

    def test_the_waiting_also_ends_after_a_short_while(self):
        self.run_fetch = False
        self.open()
        self.later(60)  # the worker never answered
        self.assertNotContains(self.slot(), 'hx-target="#rating-pills-')

    def test_down_keeps_the_last_score(self):
        self.open()
        self.later(25 * 3600)
        self.fake.catalog_down = True
        self.open()
        page = self.open()
        self.assertContains(page, "WeTrakr, 120 votes")
        self.assertTrue(WeTrakrScore.objects.get(title=self.arrival).failed)

    def test_no_request_once_the_app_budget_is_low(self):
        cfg = InstanceConfig.load()
        InstanceConfig.objects.filter(pk=cfg.pk).update(
            wetrakr_app_quota_count=settings.WETRAKR_APP_QUOTA_PAUSE_AT - wetrakr_score.APP_RESERVE,
            wetrakr_app_quota_date=self._today())
        self.open()
        self.assertEqual(self.fake.catalog_calls, [])
        self.assertNotContains(self.open(), "WeTrakr community rating")

    def test_the_app_keys_daily_limit_pauses_every_wetrakr_job(self):
        self.fake.app_quota = 0
        self.open()
        self.assertEqual(len(self.fake.catalog_calls), 1)
        self.assertGreaterEqual(InstanceConfig.load().wetrakr_app_quota_count, settings.WETRAKR_APP_QUOTA_PAUSE_AT)

    def _today(self):
        return timezone.now().date()


class OneFetchAtATimeTests(ScoreBase):
    def test_two_people_opening_the_page_start_one_fetch(self):
        self.run_fetch = False
        self.open()
        self.open()
        self.assertEqual(self.started, [self.arrival.pk])
        # Never finished: may start again once the claim runs out.
        self.later(wetrakr_score.CLAIM.total_seconds() + 1)
        self.open()
        self.assertEqual(len(self.started), 2)
