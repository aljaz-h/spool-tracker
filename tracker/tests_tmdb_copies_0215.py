"""0.215.0: keep titles that TMDB removes (tracker/tmdb_copies.py)."""

import datetime
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import requests
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import badges, tasks, title_details, tmdb_copies
from .integrations import tmdb
from .models import (
    DataLog,
    Episode,
    InstanceConfig,
    MediaType,
    Notification,
    Profile,
    Title,
    TitleSeason,
    TmdbCopy,
    WatchEvent,
    WatchList,
    WatchListItem,
    WatchProgress,
)

# Not One Pace's real id (336584): since 0.215.2 that one is answered from
# the OnePacerr list (other_sources.py), which tests_other_sources_02152 covers.
SHOW_ID = 336585
NOT_FOUND = {"success": False, "status_code": 34, "status_message": "The resource you requested could not be found."}


def _show():
    return {
        "id": SHOW_ID, "name": "One Pace", "first_air_date": "2013-01-01", "status": "Returning Series",
        "overview": "A fan edit.", "poster_path": "/poster.jpg", "backdrop_path": "/backdrop.jpg",
        "genres": [{"id": 16, "name": "Animation"}], "episode_run_time": [24], "origin_country": ["JP"],
        "networks": [{"id": 1, "name": "Fan Network", "logo_path": "/logo.png"}], "original_language": "ja",
        "number_of_seasons": 2, "number_of_episodes": 5, "vote_average": 9.1, "vote_count": 40,
        "last_episode_to_air": {"air_date": "2014-01-01", "season_number": 2, "episode_number": 2, "name": "B2"},
        "next_episode_to_air": None,
        "seasons": [
            {"season_number": 1, "episode_count": 3, "air_date": "2013-01-01", "poster_path": "/s1.jpg", "overview": "x" * 500},
            {"season_number": 2, "episode_count": 2, "air_date": "2014-01-01", "poster_path": None},
        ],
        "content_ratings": {"results": [{"iso_3166_1": "US", "rating": "TV-14"}]},
        "credits": {"cast": [{"id": 7, "name": "Mayumi Tanaka", "character": "Luffy", "profile_path": "/m.jpg",
                              "gender": 1, "order": 0, "credit_id": "abc", "popularity": 3.2}],
                    "crew": [{"id": 8, "name": "Editor One", "job": "Director", "department": "Directing"}]},
        "videos": {"results": [{"key": "yt1", "site": "YouTube", "type": "Trailer", "official": True, "name": "T"},
                               {"key": "v1", "site": "Vimeo", "type": "Trailer"}]},
        "images": {"backdrops": [{"file_path": f"/b{i}.jpg", "vote_average": i} for i in range(20)],
                   "posters": [{"file_path": "/p.jpg"}], "logos": [{"file_path": "/l.png"}]},
        "keywords": {"results": [{"id": 1, "name": "pirate"}]},
        "external_ids": {"imdb_id": "tt0000001", "tvdb_id": 99},
    }


def _season(number, count):
    return {
        "id": 1000 + number, "_id": "x", "season_number": number, "name": f"Arc {number}", "air_date": "2013-01-01",
        "episodes": [
            {"id": number * 100 + n, "episode_number": n, "season_number": number, "name": f"Episode {number}.{n}",
             "overview": "Pirates.", "still_path": f"/still{number}{n}.jpg", "air_date": f"201{2 + number}-01-0{n}",
             "runtime": 24, "vote_average": 8,
             "crew": [{"id": 8, "name": "Editor One", "job": "Director"}, {"id": 9, "name": "Grip", "job": "Grip"}],
             "guest_stars": [{"id": 10, "name": "Guest", "character": "Buggy", "profile_path": None, "popularity": 1}]}
            for n in range(1, count + 1)
        ],
    }


def _response(status, body=None):
    resp = MagicMock(status_code=status, content=b"img")
    resp.json.return_value = body if body is not None else {}
    if status >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
    return resp


class FakeTmdb:
    """TMDB as the tests need it: "live" answers the show, "gone" 404s,
    "down" can't be reached. Counts requests."""

    def __init__(self):
        self.state = "live"
        self.find = {}
        self.extra = {}
        self.calls = []

    def get(self, url, params=None, timeout=None):
        path = url.split("/3/", 1)[1] if "/3/" in url else url
        self.calls.append((path, dict(params or {})))
        if urlsplit(url).hostname == "image.tmdb.org":  # the exact host, not a prefix (CodeQL #27)
            return _response(200)
        if self.state == "down":
            raise requests.ConnectionError("down")
        if path.startswith("find/"):
            return _response(200, self.find.get(path.split("/", 1)[1], {"movie_results": [], "tv_results": []}))
        if path in self.extra:
            return _response(200, self.extra[path])
        if self.state == "gone" and path.startswith(f"tv/{SHOW_ID}"):
            return _response(404, NOT_FOUND)
        if path == f"tv/{SHOW_ID}":
            data = _show()
            for item in (params or {}).get("append_to_response", "").split(","):
                if item.startswith("season/"):
                    n = int(item.split("/")[1])
                    # As TMDB does: an appended season has "_id" but no "id".
                    data[item] = {k: v for k, v in _season(n, 3 if n == 1 else 2).items() if k != "id"}
            return _response(200, data)
        if path.startswith(f"tv/{SHOW_ID}/season/"):
            n = int(path.rsplit("/", 1)[1])
            return _response(200, _season(n, 3 if n == 1 else 2))
        if path.startswith(f"tv/{SHOW_ID}/"):
            sub = path.split("/", 2)[2]
            return _response(200, _show().get(sub, {"results": []}))
        return _response(404, NOT_FOUND)


class CopiesBase(TestCase):
    def setUp(self):
        tmdb_copies.invalidate()
        self.addCleanup(tmdb_copies.invalidate)
        self.fake = FakeTmdb()
        for target in ("tracker.integrations.tmdb._http_session.get", "tracker.integrations.tmdb.requests.get"):
            patcher = patch(target, side_effect=self.fake.get)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target in ("tracker.integrations.tmdb._api_key", "tracker.instance_config.get_tmdb_api_key"):
            patcher = patch(target, return_value="k")
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = User.objects.create_superuser("copyowner", password="pass12345")
        self.profile = Profile.objects.create(user=self.user, display_name="Owner")
        self.show = Title.objects.create(
            media_type=MediaType.ANIME, name="One Pace", year=2013,
            external_ids={"tmdb": str(SHOW_ID), "tmdb_kind": "tv", "imdb": "tt0000001"},
            poster_url="https://image.tmdb.org/t/p/w500/poster.jpg",
        )
        WatchProgress.objects.create(profile=self.profile, title=self.show, status=WatchProgress.Status.WATCHING)

    def switch(self, on=True):
        config = InstanceConfig.load()
        config.keep_tmdb_copies = on
        config.save()
        from django.core.cache import cache

        cache.clear()

    def build(self):
        self.switch(True)
        self.assertEqual(tmdb_copies.build(self.show, network=True, gap=0), "saved")

    def mark_removed(self, days_ago=3):
        self.show.tmdb_404_on = timezone.localdate() - datetime.timedelta(days=days_ago)
        self.show.tmdb_removed_on = timezone.localdate() - datetime.timedelta(days=days_ago - 1)
        self.show.tmdb_rechecked_at = timezone.now()
        self.show.save()
        tmdb_copies.invalidate()


class CopyStorageTests(CopiesBase):
    def test_a_copy_is_trimmed_compressed_and_has_every_season(self):
        self.build()
        parts = dict(TmdbCopy.objects.values_list("part", "size"))
        self.assertEqual(set(parts), {"", "season/1", "season/2"})
        base = tmdb_copies.decode(TmdbCopy.objects.get(part="").data)
        self.assertEqual(len(base["images"]["backdrops"]), 12)
        self.assertNotIn("posters", base["images"])
        self.assertEqual([v["key"] for v in base["videos"]["results"]], ["yt1"])
        self.assertNotIn("credit_id", base["credits"]["cast"][0])
        self.assertNotIn("overview", base["seasons"][0])
        self.assertEqual(base["external_ids"]["imdb_id"], "tt0000001")
        season = tmdb_copies.decode(TmdbCopy.objects.get(part="season/1").data)
        self.assertIsNotNone(season["id"])  # an appended season has none of its own
        self.assertEqual([c["job"] for c in season["episodes"][0]["crew"]], ["Director"])  # the grip is left out
        self.assertEqual(season["episodes"][0]["guest_stars"][0]["character"], "Buggy")
        self.assertTrue(all(size > 0 for size in parts.values()))

    def test_seasons_ride_along_with_the_details_request(self):
        self.build()
        details_requests = [c for c in self.fake.calls if c[0] == f"tv/{SHOW_ID}"]
        # The details with their parts, then both seasons in one more request.
        self.assertEqual(len(details_requests), 2)
        self.assertEqual(details_requests[1][1]["append_to_response"], "season/1,season/2")

    def test_with_the_setting_off_nothing_is_saved(self):
        self.switch(False)
        self.assertFalse(tmdb_copies.queue_capture(self.show))
        tasks.capture_tmdb_copy(self.show.pk)
        stats = tmdb_copies.nightly(gap=0)
        self.assertEqual(stats["new"], 0)
        self.assertFalse(TmdbCopy.objects.exists())

    def test_the_title_page_doesnt_save_a_copy_with_the_setting_off(self):
        self.client.login(username="copyowner", password="pass12345")
        with patch("tracker.tasks.capture_tmdb_copy.apply_async") as queued, \
                self.settings(BADGE_REBUILD_IN_BACKGROUND=True):
            self.client.get(reverse("title_detail", args=[self.show.pk]))
        queued.assert_not_called()
        self.assertFalse(TmdbCopy.objects.exists())

    def test_the_title_page_queues_a_copy_with_the_setting_on(self):
        self.switch(True)
        self.client.login(username="copyowner", password="pass12345")
        with patch("tracker.tasks.capture_tmdb_copy.apply_async") as queued, \
                self.settings(BADGE_REBUILD_IN_BACKGROUND=True):
            self.client.get(reverse("title_detail", args=[self.show.pk]))
        queued.assert_called_once()

    def test_copies_older_than_five_months_are_refreshed(self):
        self.build()
        old = timezone.now() - datetime.timedelta(days=151)
        TmdbCopy.objects.update(checked_at=old)
        self.show.show_status = "Ended"
        self.show.save()
        self.assertEqual(tmdb_copies.due_refresh(), [self.show.pk])
        stats = tmdb_copies.nightly(gap=0)
        self.assertEqual(stats["refreshed"], 1)
        self.assertTrue(all(c > old for c in TmdbCopy.objects.values_list("checked_at", flat=True)))

    def test_a_recent_copy_of_an_ended_show_waits(self):
        self.build()
        self.show.show_status = "Ended"
        self.show.save()
        TmdbCopy.objects.update(checked_at=timezone.now() - datetime.timedelta(days=10))
        self.assertEqual(tmdb_copies.due_refresh(), [])

    def test_an_airing_show_is_refreshed_every_night(self):
        self.build()
        self.show.show_status = "Returning Series"
        self.show.save()
        TmdbCopy.objects.update(checked_at=timezone.now() - datetime.timedelta(days=1))
        self.assertEqual(tmdb_copies.due_refresh(), [self.show.pk])

    def test_a_copy_goes_when_nobody_tracks_the_title(self):
        self.build()
        WatchProgress.objects.all().delete()
        self.assertGreater(tmdb_copies.prune(), 0)
        self.assertFalse(TmdbCopy.objects.exists())

    def test_turning_the_setting_off_keeps_only_removed_titles_copies(self):
        self.build()
        self.switch(False)
        tmdb_copies.prune()
        self.assertFalse(TmdbCopy.objects.exists())
        self.build()
        self.mark_removed()
        self.switch(False)
        tmdb_copies.prune()
        self.assertTrue(TmdbCopy.objects.exists())


class CopyAnswerTests(CopiesBase):
    def test_a_404_with_a_copy_answers_from_the_copy(self):
        self.build()
        self.fake.state = "gone"
        details = tmdb.get_full_details("tv", SHOW_ID)
        self.assertEqual(details["name"], "One Pace")
        self.assertEqual(details["seasons"], [(1, 3), (2, 2)])
        season = tmdb.get_season_details(SHOW_ID, 1)
        self.assertEqual([e["name"] for e in season["episodes"]], ["Episode 1.1", "Episode 1.2", "Episode 1.3"])
        self.assertEqual(season["episodes"][0]["directors"][0]["name"], "Editor One")
        self.assertEqual(tmdb.get_credits("tv", SHOW_ID)[0]["name"], "Mayumi Tanaka")
        self.assertIn("yt1", str(tmdb.get_trailer("tv", SHOW_ID)))
        self.assertEqual(len(tmdb.get_backdrops("tv", SHOW_ID)), 12)
        self.assertEqual(tmdb.get_tv_external_ids(SHOW_ID)["imdb_id"], "tt0000001")

    def test_similar_titles_and_where_to_watch_are_left_out(self):
        self.build()
        self.fake.state = "gone"
        self.assertEqual(tmdb.get_similar("tv", SHOW_ID), [])
        self.assertEqual(tmdb.get_watch_providers("tv", SHOW_ID), [])

    def test_tmdb_down_with_nothing_cached_uses_the_copy_and_marks_nothing(self):
        self.build()
        self.fake.state = "down"
        self.assertEqual(tmdb.get_full_details("tv", SHOW_ID)["name"], "One Pace")
        self.show.refresh_from_db()
        self.assertIsNone(self.show.tmdb_404_on)
        self.assertIsNone(self.show.tmdb_removed_on)

    def test_real_answers_never_see_the_copy(self):
        self.build()
        self.fake.state = "gone"
        with tmdb.real_answers():
            self.assertIsNone(tmdb.get_full_details("tv", SHOW_ID))

    def test_the_details_task_never_saves_a_copy_as_tmdb_answer(self):
        self.build()
        self.fake.state = "gone"
        TitleSeason.objects.create(title=self.show, season=1, episode_count=3, aired_count=3)
        Title.objects.filter(pk=self.show.pk).update(details_checked_at=None)
        title_details.run_batch(gap=0)
        self.show.refresh_from_db()
        self.assertIs(self.show.details_found, False)
        self.assertEqual(self.show.tmdb_404_on, timezone.localdate())
        self.assertTrue(TitleSeason.objects.filter(title=self.show).exists())

    def test_saved_pictures_replace_tmdb_addresses(self):
        self.build()
        self.mark_removed()
        with self.settings(MEDIA_ROOT=self._media()):
            saved = tmdb_copies.save_pictures(self.show)
            self.assertGreater(saved, 0)
            self.fake.state = "gone"
            details = tmdb.get_full_details("tv", SHOW_ID)
            self.assertTrue(details["poster_url"].startswith(f"/media/tmdb_saved/tv/{SHOW_ID}/"))
            still = tmdb.get_season_details(SHOW_ID, 1)["episodes"][0]["still_url"]
            self.assertTrue(still.startswith("/media/tmdb_saved/"))

    def test_pictures_tmdb_already_deleted_are_skipped(self):
        self.build()
        self.mark_removed()
        with self.settings(MEDIA_ROOT=self._media()):
            saved = tmdb_copies.save_pictures(self.show, fetch=lambda url: _response(404))
        self.assertEqual(saved, 0)
        self.assertFalse(TmdbCopy.objects.filter(part="images").exists())

    def _media(self):
        import shutil
        import tempfile

        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        return folder


class DetectionTests(CopiesBase):
    def test_a_404_on_one_day_doesnt_mark_it(self):
        self.fake.state = "gone"
        self.assertEqual(tmdb_copies.check_title(self.show), "404")
        self.show.refresh_from_db()
        self.assertEqual(self.show.tmdb_404_on, timezone.localdate())
        self.assertIsNone(self.show.tmdb_removed_on)
        tmdb_copies.check_title(self.show)  # the same day again
        self.show.refresh_from_db()
        self.assertIsNone(self.show.tmdb_removed_on)

    def test_404s_on_two_days_mark_it_removed(self):
        self.fake.state = "gone"
        yesterday = timezone.now() - datetime.timedelta(days=1)
        tmdb_copies.check_title(self.show, yesterday)
        tmdb_copies.check_title(self.show)
        self.show.refresh_from_db()
        self.assertEqual(self.show.tmdb_removed_on, timezone.localdate())
        self.assertEqual(self.show.tmdb_404_on, timezone.localdate(yesterday))
        self.assertTrue(DataLog.objects.filter(action=DataLog.Action.TMDB_REMOVED).exists())

    def test_an_outage_in_between_neither_counts_nor_clears(self):
        self.fake.state = "gone"
        first = timezone.now() - datetime.timedelta(days=2)
        tmdb_copies.check_title(self.show, first)
        self.fake.state = "down"
        self.assertEqual(tmdb_copies.check_title(self.show, timezone.now() - datetime.timedelta(days=1)), "down")
        self.show.refresh_from_db()
        self.assertEqual(self.show.tmdb_404_on, timezone.localdate(first))
        self.assertIsNone(self.show.tmdb_removed_on)
        self.fake.state = "gone"
        tmdb_copies.check_title(self.show)
        self.show.refresh_from_db()
        self.assertIsNotNone(self.show.tmdb_removed_on)

    def test_a_proxy_404_page_doesnt_count(self):
        def proxy(url, params=None, timeout=None):
            resp = _response(404)
            resp.json.side_effect = ValueError("html")
            return resp

        with patch("tracker.integrations.tmdb._http_session.get", side_effect=proxy):
            self.assertEqual(tmdb_copies.check_title(self.show), "down")
        self.show.refresh_from_db()
        self.assertIsNone(self.show.tmdb_404_on)

    def test_an_answer_clears_the_first_404_day(self):
        self.show.tmdb_404_on = timezone.localdate() - datetime.timedelta(days=1)
        self.show.save()
        self.assertEqual(tmdb_copies.check_title(self.show), "found")
        self.show.refresh_from_db()
        self.assertIsNone(self.show.tmdb_404_on)

    def test_the_nightly_run_seeds_titles_the_details_task_found_nothing_for(self):
        self.fake.state = "gone"
        Title.objects.filter(pk=self.show.pk).update(details_found=False)
        tmdb_copies.nightly(gap=0)
        self.show.refresh_from_db()
        self.assertEqual(self.show.tmdb_404_on, timezone.localdate())
        self.assertIsNone(self.show.tmdb_removed_on)

    def test_people_watching_or_listing_it_are_told_history_only_is_not(self):
        watcher = self.profile
        lister = Profile.objects.create(user=User.objects.create_user("lister"), display_name="Lister")
        historian = Profile.objects.create(user=User.objects.create_user("historian"), display_name="Historian")
        watchlist = WatchList.objects.create(profile=lister, name="Later")
        WatchListItem.objects.create(watchlist=watchlist, title=self.show)
        WatchEvent.objects.create(profile=historian, title=self.show, watched_at=timezone.now())
        self.fake.state = "gone"
        tmdb_copies.check_title(self.show, timezone.now() - datetime.timedelta(days=1))
        tmdb_copies.check_title(self.show)
        told = set(Notification.objects.filter(kind=Notification.Kind.TMDB_REMOVED).values_list("profile_id", flat=True))
        self.assertEqual(told, {watcher.pk, lister.pk})
        message = Notification.objects.filter(kind=Notification.Kind.TMDB_REMOVED).first().message
        self.assertEqual(message, "One Pace is no longer on TMDB. Your history and Spool's saved copy stay.")

    def test_a_title_that_comes_back_loses_the_mark(self):
        self.mark_removed()
        self.assertEqual(tmdb_copies.look_again(self.show), "back")
        self.show.refresh_from_db()
        self.assertIsNone(self.show.tmdb_removed_on)

    def test_removed_titles_are_looked_at_again_after_30_days(self):
        self.mark_removed()
        Title.objects.filter(pk=self.show.pk).update(tmdb_rechecked_at=timezone.now() - datetime.timedelta(days=31))
        stats = tmdb_copies.nightly(gap=0)
        self.assertEqual(stats["back"], 1)

    def test_a_title_moved_to_a_new_id_switches_to_it(self):
        self.fake.state = "gone"
        self.fake.find["tt0000001"] = {"movie_results": [], "tv_results": [{"id": 777}]}
        tmdb_copies.check_title(self.show, timezone.now() - datetime.timedelta(days=1))
        tmdb_copies.check_title(self.show)
        self.show.refresh_from_db()
        self.assertEqual(self.show.external_ids["tmdb"], "777")
        self.assertEqual(self.show.external_ids["tmdb_old"], [str(SHOW_ID)])
        self.assertIsNone(self.show.tmdb_removed_on)
        self.assertIsNone(self.show.details_checked_at)

    def test_a_new_id_already_in_spool_is_shown_not_merged(self):
        other = Title.objects.create(media_type=MediaType.ANIME, name="One Piece", year=1999,
                                     external_ids={"tmdb": "777", "tmdb_kind": "tv"})
        self.fake.state = "gone"
        self.fake.find["tt0000001"] = {"movie_results": [], "tv_results": [{"id": 777}]}
        tmdb_copies.check_title(self.show, timezone.now() - datetime.timedelta(days=1))
        tmdb_copies.check_title(self.show)
        self.show.refresh_from_db()
        self.assertEqual(self.show.external_ids["tmdb"], str(SHOW_ID))
        self.assertIsNotNone(self.show.tmdb_removed_on)
        self.assertEqual(self.show.tmdb_candidate_id, 777)
        self.assertTrue(Title.objects.filter(pk=other.pk).exists())

    def test_two_titles_under_the_imdb_id_is_not_a_match(self):
        self.fake.state = "gone"
        self.fake.find["tt0000001"] = {"movie_results": [], "tv_results": [{"id": 777}, {"id": 778}]}
        tmdb_copies.check_title(self.show, timezone.now() - datetime.timedelta(days=1))
        tmdb_copies.check_title(self.show)
        self.show.refresh_from_db()
        self.assertIsNotNone(self.show.tmdb_removed_on)
        self.assertIsNone(self.show.tmdb_candidate_id)


class RemovedTitlePageTests(CopiesBase):
    def setUp(self):
        super().setUp()
        self.client.login(username="copyowner", password="pass12345")
        dispatch = patch("tracker.views._dispatch_sync_task_safely")
        dispatch.start()
        self.addCleanup(dispatch.stop)

    def _removed_with_copy(self):
        self.build()
        self.mark_removed()
        self.fake.state = "gone"

    def test_a_removed_show_with_a_copy_works(self):
        self._removed_with_copy()
        resp = self.client.get(reverse("title_detail", args=[self.show.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "No longer on TMDB")
        self.assertContains(resp, "Episode 1.1")
        self.assertContains(resp, "Saved copy")
        extras = self.client.get(reverse("title_extras", args=[self.show.pk]))
        self.assertEqual(extras.status_code, 200)
        self.assertContains(extras, "Mayumi Tanaka")

    def test_marking_the_next_episode_progress_and_badges(self):
        self._removed_with_copy()
        url = reverse("episode_mark_watched", args=[self.show.pk, 1, 1])
        resp = self.client.post(url)
        self.assertLess(resp.status_code, 400)
        episode = Episode.objects.get(title=self.show, season=1, episode=1)
        self.assertEqual(episode.name, "Episode 1.1")
        self.assertTrue(WatchEvent.objects.filter(profile=self.profile, episode=episode).exists())
        self.client.post(reverse("title_mark_season_watched", args=[self.show.pk, 1]))
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile, episode__season=1).values("episode").distinct().count(), 3)
        page = self.client.get(reverse("title_detail", args=[self.show.pk]))
        self.assertContains(page, "Episode 2.1")
        badges.refresh_profiles({self.profile.pk})

    def test_a_removed_title_without_a_copy_doesnt_crash(self):
        self.mark_removed()
        self.fake.state = "gone"
        Episode.objects.create(title=self.show, season=1, episode=1, name="Romance Dawn")
        TitleSeason.objects.create(title=self.show, season=1, episode_count=3, aired_count=3)
        resp = self.client.get(reverse("title_detail", args=[self.show.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "One Pace")
        self.assertContains(resp, "Romance Dawn")
        self.assertContains(resp, "Spool shows what it still knows")
        extras = self.client.get(reverse("title_extras", args=[self.show.pk]))
        self.assertEqual(extras.status_code, 200)

    def test_a_title_still_on_tmdb_has_no_label(self):
        self.build()
        resp = self.client.get(reverse("title_detail", args=[self.show.pk]))
        self.assertNotContains(resp, "No longer on TMDB")

    def test_tmdb_down_shows_the_copy_without_a_label(self):
        self.build()
        self.fake.state = "down"
        resp = self.client.get(reverse("title_detail", args=[self.show.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Episode 1.1")
        self.assertNotContains(resp, "No longer on TMDB")


class RemovedTitleActionsTests(CopiesBase):
    def setUp(self):
        super().setUp()
        self.client.login(username="copyowner", password="pass12345")
        dispatch = patch("tracker.views._dispatch_sync_task_safely")
        dispatch.start()
        self.addCleanup(dispatch.stop)

    def test_add_episode_only_for_removed_titles(self):
        url = reverse("title_add_episode", args=[self.show.pk])
        self.assertEqual(self.client.post(url, {"season": 1, "episode": 4}).status_code, 404)
        self.mark_removed()
        self.fake.state = "gone"
        self.client.post(url, {"season": 1, "episode": 4, "name": "Orange Town"})
        episode = Episode.objects.get(title=self.show, season=1, episode=4)
        self.assertEqual((episode.name, episode.source), ("Orange Town", Episode.Source.MANUAL))
        page = self.client.get(reverse("title_detail", args=[self.show.pk]) + "?season=1")
        self.assertContains(page, "Orange Town")
        self.assertContains(page, "Add episode")

    def test_add_episode_form_is_not_on_a_live_title(self):
        self.build()
        page = self.client.get(reverse("title_detail", args=[self.show.pk]))
        self.assertNotContains(page, "Add episode")

    def test_bad_numbers_add_nothing(self):
        self.mark_removed()
        self.client.post(reverse("title_add_episode", args=[self.show.pk]), {"season": "x", "episode": 0})
        self.assertFalse(Episode.objects.filter(title=self.show).exists())

    def test_episodes_from_tvmaze_only_on_an_exact_imdb_match(self):
        self.mark_removed()
        sources = {
            "tvmaze": lambda imdb: [(1, 1, "Romance Dawn", 24), (1, 2, "Buggy", 24)] if imdb == "tt0000001" else [],
            "tenrai": lambda mal: self.fail("Tenrai isn't asked when TVmaze answered"),
            "anilist": lambda mal: self.fail("AniList isn't asked when TVmaze answered"),
        }
        self.assertEqual(tmdb_copies.fill_episodes(self.show, sources), 2)
        self.assertEqual(
            list(Episode.objects.filter(title=self.show).values_list("episode", "name", "source")),
            [(1, "Romance Dawn", "tvmaze"), (2, "Buggy", "tvmaze")],
        )
        self.assertEqual(tmdb_copies.fill_episodes(self.show, sources), 0)  # nothing twice

    def test_one_season_sources_need_a_one_season_show(self):
        self.mark_removed()
        self.show.external_ids = {**self.show.external_ids, "imdb": None, "mal": "123"}
        self.show.save()
        TitleSeason.objects.create(title=self.show, season=2, episode_count=5)
        sources = {"tvmaze": lambda i: [], "tenrai": lambda m: [(1, 1, "x", None)], "anilist": lambda m: []}
        self.assertEqual(tmdb_copies.fill_episodes(self.show, sources), 0)
        TitleSeason.objects.all().delete()
        self.assertEqual(tmdb_copies.fill_episodes(self.show, sources), 1)
        self.assertEqual(Episode.objects.get(title=self.show).source, "tenrai")

    def test_maintenance_lists_removed_titles_for_the_owner(self):
        self.mark_removed()
        resp = self.client.get(reverse("admin_dashboard") + "?tab=maintenance")
        self.assertContains(resp, "Titles TMDB removed")
        self.assertContains(resp, "Use another TMDB entry")
        self.assertContains(resp, "No saved copy.")

    def test_look_again_from_maintenance(self):
        self.mark_removed()
        self.client.post(reverse("tmdb_removed_look_again", args=[self.show.pk]))
        self.show.refresh_from_db()
        self.assertIsNone(self.show.tmdb_removed_on)

    def test_use_another_tmdb_entry(self):
        self.mark_removed()
        self.fake.extra["tv/555"] = {"id": 555, "name": "One Pace (new)"}
        self.client.post(reverse("tmdb_removed_use_id", args=[self.show.pk]),
                         {"tmdb_id": "https://www.themoviedb.org/tv/555-one-pace/"})
        self.show.refresh_from_db()
        self.assertEqual(self.show.external_ids["tmdb"], "555")
        self.assertIsNone(self.show.tmdb_removed_on)

    def test_another_entry_must_exist_on_tmdb(self):
        self.mark_removed()
        self.client.post(reverse("tmdb_removed_use_id", args=[self.show.pk]), {"tmdb_id": "999"})
        self.show.refresh_from_db()
        self.assertEqual(self.show.external_ids["tmdb"], str(SHOW_ID))

    def test_members_cant_use_the_maintenance_actions(self):
        self.mark_removed()
        member = User.objects.create_user("member", password="pass12345")
        Profile.objects.create(user=member, display_name="Member")
        self.client.login(username="member", password="pass12345")
        resp = self.client.post(reverse("tmdb_removed_look_again", args=[self.show.pk]))
        self.assertEqual(resp.status_code, 404)

    def test_the_switch_saves_on_and_off(self):
        url = reverse("save_instance_config")
        self.client.post(url, {"keep_tmdb_copies_submitted": "1", "keep_tmdb_copies": "1"})
        self.assertTrue(InstanceConfig.objects.get(pk=1).keep_tmdb_copies)
        self.client.post(url, {"keep_tmdb_copies_submitted": "1"})
        self.assertFalse(InstanceConfig.objects.get(pk=1).keep_tmdb_copies)
        self.client.post(url, {"tmdb_api_key": ""})  # another form's save leaves it alone
        self.assertFalse(InstanceConfig.objects.get(pk=1).keep_tmdb_copies)

    def test_the_switch_is_off_by_default_and_explained(self):
        self.assertFalse(InstanceConfig.load().keep_tmdb_copies)
        resp = self.client.get(reverse("admin_dashboard") + "?tab=server_integrations")
        self.assertContains(resp, "Keep a copy of titles in case TMDB removes them")
        self.assertContains(resp, "TMDB's terms limit how long its data may be stored")

    def test_removed_titles_stay_out_of_new_title_search(self):
        self.mark_removed()
        hit = {"id": SHOW_ID, "name": "One Pace", "media_type": "tv", "first_air_date": "2013-01-01"}
        with patch("tracker.integrations.tmdb.search", return_value={"results": [tmdb._normalize_result(hit, "tv")]}):
            resp = self.client.get(reverse("search") + "?q=one+pace")
        self.assertEqual(len(resp.context["tmdb_results"]), 0)
        self.assertIn(self.show, resp.context["library_results"])


class PoolThreadTests(TestCase):
    def test_a_web_servers_request_thread_may_read_copies_a_pages_worker_thread_may_not(self):
        # gunicorn's request threads are ThreadPoolExecutor threads too, so
        # it's Django's request_started that tells them apart, not the name.
        from concurrent.futures import ThreadPoolExecutor
        from django.core.signals import request_started

        def as_request():
            request_started.send(sender=None)
            try:
                inside = tmdb_copies._in_pool_thread()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    worker = pool.submit(tmdb_copies._in_pool_thread).result()
            finally:
                tmdb_copies._request_finished()
            return inside, worker

        with ThreadPoolExecutor(max_workers=1) as server:
            inside, worker = server.submit(as_request).result()
            idle = server.submit(tmdb_copies._in_pool_thread).result()
        self.assertFalse(inside)
        self.assertTrue(worker)
        self.assertTrue(idle)
        self.assertFalse(tmdb_copies._in_pool_thread())  # the main thread
