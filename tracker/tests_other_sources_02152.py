"""0.215.2: One Pace's episodes from the OnePacerr community list
(tracker/other_sources.py). Always a saved sample of the file
(test_samples/onepace_metadata_sample.json), never the live address."""

import json
from pathlib import Path
from unittest.mock import patch

import requests
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from . import other_sources, tasks, tmdb_copies
from .integrations import tmdb
from .models import (
    DataLog,
    Episode,
    MediaType,
    Notification,
    ReleaseSchedule,
    Title,
    TitleSeason,
    TmdbCopy,
    WatchEvent,
    WatchProgress,
)
from .tests_tmdb_copies_0215 import CopiesBase

ONE_PACE_ID = 336584
SAMPLE = Path(__file__).resolve().parent / "test_samples" / "onepace_metadata_sample.json"
FAKE_LINK = "magnet:?xt=urn:btih:never-saved-0215"


def sample():
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def with_download_links(doc):
    """The real file also holds download links and other fields: added here,
    in memory only, to check they never get anywhere."""
    for arc in doc["arcs"]:
        arc["status"] = "complete"
        for ep in arc["episodes"]:
            ep["files"] = {"standard": {"magnetURI": FAKE_LINK, "size": 1}}
            ep["magnetURI"] = FAKE_LINK
            ep["mangaChapters"] = "1-2"
            ep["animeEpisodes"] = "1"
    return doc


class SourceBase(CopiesBase):
    def setUp(self):
        super().setUp()
        self.fake.state = "gone"
        # Never the live address: any real download fails the test.
        patcher = patch.object(other_sources, "download", side_effect=AssertionError("live fetch"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pace = Title.objects.create(
            media_type=MediaType.ANIME, name="One Pace", year=2013,
            external_ids={"tmdb": str(ONE_PACE_ID), "tmdb_kind": "tv"},
            poster_url="/media/posters/one-pace.jpg",
        )
        WatchProgress.objects.create(profile=self.profile, title=self.pace, status=WatchProgress.Status.WATCHING)
        self.fetched = []

    def fetch_doc(self, doc):
        def fetch(url):
            self.fetched.append(url)
            return json.dumps(doc).encode()

        return fetch

    def refresh(self, doc=None):
        result = other_sources.refresh(other_sources.ONE_PACE, fetch=self.fetch_doc(doc or sample()))
        tmdb_copies.invalidate()
        return result

    def saved_parts(self):
        return dict(
            TmdbCopy.objects.filter(tmdb_id=ONE_PACE_ID, part__startswith="src:").values_list("part", "data")
        )

    def watch(self, season, episode, name=""):
        ep, _ = Episode.objects.get_or_create(title=self.pace, season=season, episode=episode, defaults={"name": name})
        WatchEvent.objects.create(profile=self.profile, title=self.pace, episode=ep, watched_at=timezone.now())
        return ep


class ParseTests(SourceBase):
    def test_only_numbers_names_descriptions_and_dates_are_kept(self):
        self.assertEqual(self.refresh(with_download_links(sample())), "saved")
        stored = " ".join(tmdb_copies.decode(data).__repr__() for data in self.saved_parts().values())
        for left_out in ("magnet", "btih", "files", "mangaChapters", "animeEpisodes", "complete"):
            self.assertNotIn(left_out, stored)
        logged = " ".join(DataLog.objects.values_list("detail", flat=True))
        self.assertNotIn("magnet", logged)
        first = tmdb.get_season_details(ONE_PACE_ID, 1)["episodes"][0]
        self.assertEqual(first["episode_number"], 1)
        self.assertEqual(first["name"], "Romance Dawn, the Dawn of an Adventure")
        self.assertTrue(first["overview"])
        self.assertNotIn(FAKE_LINK, repr(first))

    def test_an_arc_is_a_season_and_the_specials_are_season_0(self):
        self.refresh()
        base = tmdb_copies.decode(self.saved_parts()["src:"])
        self.assertEqual([s["season_number"] for s in base["seasons"]], [0, 1, 2, 29, 36])
        self.assertEqual(base["seasons"][1]["name"], "Romance Dawn")
        self.assertEqual(base["number_of_episodes"], 14)  # 4 + 3 + 4 + 3, without the 2 specials
        self.assertEqual(base["number_of_seasons"], 4)

    def test_the_last_aired_episode_is_the_highest_one_out_not_the_newest_date(self):
        # Arc 29's last episode has the newest date; arc 36 was released earlier.
        self.refresh()
        base = tmdb_copies.decode(self.saved_parts()["src:"])
        last = base["last_episode_to_air"]
        self.assertEqual((last["season_number"], last["episode_number"]), (36, 3))
        self.assertIsNone(base["next_episode_to_air"])

    def test_an_episode_dated_in_the_future_is_next_not_aired(self):
        doc = sample()
        doc["arcs"][-1]["episodes"].append({"arc": 36, "episode": 4, "title": "Soon", "released": "2099-01-01T00:00:00.000Z"})
        self.refresh(doc)
        base = tmdb_copies.decode(self.saved_parts()["src:"])
        self.assertEqual(base["last_episode_to_air"]["episode_number"], 3)
        self.assertEqual(base["next_episode_to_air"]["episode_number"], 4)
        self.assertEqual(TitleSeason.objects.get(title=self.pace, season=36).aired_count, 3)


class LikeAnyShowTests(SourceBase):
    def test_seasons_episodes_and_the_calendar_are_saved_and_specials_dont_count(self):
        self.refresh()
        seasons = dict(TitleSeason.objects.filter(title=self.pace).values_list("season", "episode_count"))
        self.assertEqual(seasons, {1: 4, 2: 3, 29: 4, 36: 3})  # no season 0
        self.assertEqual(
            dict(TitleSeason.objects.filter(title=self.pace).values_list("season", "aired_count")), seasons
        )
        self.assertTrue(ReleaseSchedule.objects.filter(title=self.pace, episode__season=36).exists())
        details = tmdb.get_full_details("tv", ONE_PACE_ID)
        self.assertEqual(details["name"], "One Pace")
        self.assertEqual(details["number_of_episodes"], 14)
        names = [e["name"] for e in tmdb.get_season_details(ONE_PACE_ID, 2)["episodes"]]
        self.assertEqual(len(names), 3)

    def test_it_answers_without_a_tmdb_key_and_without_asking_tmdb(self):
        self.refresh()
        self.fake.calls.clear()
        with patch("tracker.integrations.tmdb._api_key", return_value=""):
            details = tmdb.get_full_details("tv", ONE_PACE_ID)
        self.assertEqual(details["number_of_episodes"], 14)
        self.assertEqual(self.fake.calls, [])

    def test_existing_watches_land_on_the_same_season_and_episode(self):
        first = self.watch(1, 2, "")
        self.refresh()
        ep = Episode.objects.get(title=self.pace, season=1, episode=2)
        self.assertEqual(ep.pk, first.pk)
        self.assertEqual(WatchEvent.objects.get(title=self.pace).episode_id, first.pk)
        self.assertEqual(other_sources.mismatches(self.pace), [])

    def test_the_page_says_not_on_tmdb_and_names_the_list_in_the_footer(self):
        self.refresh()
        self.client.login(username="copyowner", password="pass12345")
        resp = self.client.get(reverse("title_detail", args=[self.pace.pk]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("Not on TMDB", html)
        self.assertIn("Episodes come from the OnePacerr community list.", html)
        self.assertNotIn("No longer on TMDB", html)
        self.assertIn('href="https://github.com/eltharynd/one-pace-api"', html)
        self.assertIn("Episodes of One Pace come from the", html)
        self.assertNotIn("Add episode", html)

    def test_other_titles_have_no_source_line_in_the_footer(self):
        self.client.login(username="copyowner", password="pass12345")
        resp = self.client.get(reverse("title_detail", args=[self.show.pk]))
        self.assertNotIn("OnePacerr", resp.content.decode())

    @override_settings(BADGE_REBUILD_IN_BACKGROUND=True)
    def test_opening_the_page_before_anything_is_saved_queues_the_first_fetch(self):
        self.client.login(username="copyowner", password="pass12345")
        with patch.object(tasks.other_source_refresh, "apply_async") as queued:
            self.client.get(reverse("title_detail", args=[self.pace.pk]))
        queued.assert_called_once()
        self.assertEqual(queued.call_args[0][0], ("onepace",))
        self.refresh()
        with patch.object(tasks.other_source_refresh, "apply_async") as queued:
            self.client.get(reverse("title_detail", args=[self.pace.pk]))
        queued.assert_not_called()


class QuietTests(SourceBase):
    def test_the_first_fill_marks_it_quietly_and_announces_no_season(self):
        Title.objects.filter(pk=self.pace.pk).update(known_season=1)
        self.watch(1, 1)
        self.refresh()
        self.pace.refresh_from_db()
        self.assertIsNotNone(self.pace.tmdb_removed_on)
        self.assertEqual(self.pace.known_season, 36)
        self.assertFalse(Notification.objects.exists())
        self.assertFalse([c for c in self.fake.calls if c[0].startswith("find/")])  # no IMDb switch

    def test_tmdbs_404_marks_it_without_the_removal_notice(self):
        result = tmdb_copies.mark_removed(self.pace)
        self.assertEqual(result, "removed")
        self.assertFalse(Notification.objects.exists())
        self.assertFalse([c for c in self.fake.calls if c[0].startswith("find/")])

    def test_the_copy_checks_leave_it_alone(self):
        self.refresh()
        suspects, recheck = tmdb_copies.due_checks()
        self.assertNotIn(self.pace, list(suspects))
        self.assertNotIn(self.pace, list(recheck))
        self.assertEqual(tmdb_copies.look_again(self.pace), "gone")
        self.assertEqual(self.saved_parts().keys(), {"src:", "src:season/0", "src:season/1", "src:season/2", "src:season/29", "src:season/36"})

    def test_a_second_run_with_the_same_list_changes_nothing(self):
        self.refresh()
        self.assertEqual(self.refresh(), "same")


class KeepTheLastGoodListTests(SourceBase):
    def test_a_source_that_is_down_keeps_the_old_episodes_and_is_logged(self):
        self.refresh()
        before = self.saved_parts()
        # The real download, with the network refusing: "down", not a format change.
        with patch("requests.get", side_effect=requests.ConnectionError("down")), \
                self.assertRaises(other_sources.Unusable) as caught:
            type(self)._real_download(other_sources.ONE_PACE.url)
        self.assertTrue(caught.exception.down)

        def down(url):
            raise other_sources.Unusable("it could not be reached (ConnectionError)", down=True)

        self.assertEqual(other_sources.refresh(other_sources.ONE_PACE, fetch=down), "down")
        self.assertEqual(self.saved_parts(), before)
        self.assertTrue(DataLog.objects.filter(detail__contains="can't be used (it could not be reached").exists())

    _real_download = staticmethod(other_sources.download)

    def test_a_changed_format_keeps_the_old_episodes_and_is_logged(self):
        self.refresh()
        before = self.saved_parts()
        broken = [
            b"<html>not json</html>",
            json.dumps({"seasons": []}).encode(),
            json.dumps({"arcs": [{"arc": "one", "episodes": []}]}).encode(),
            json.dumps({"arcs": [{"arc": 1, "episodes": [{"episode": 1}, {"episode": 1}]}]}).encode(),
        ]
        for raw in broken:
            self.assertEqual(other_sources.refresh(other_sources.ONE_PACE, fetch=lambda url, raw=raw: raw), "format")
        self.assertEqual(self.saved_parts(), before)
        self.assertEqual(DataLog.objects.filter(detail__contains="Spool keeps the episodes it has").count(), len(broken))

    def test_a_list_that_suddenly_lost_most_episodes_is_not_saved(self):
        self.refresh()
        doc = sample()
        doc["arcs"] = [a for a in doc["arcs"] if a["arc"] in (0, 2)]
        self.assertEqual(self.refresh(doc), "format")
        self.assertEqual(tmdb_copies.decode(self.saved_parts()["src:"])["number_of_episodes"], 14)

    def test_nobody_has_the_show_so_nothing_is_fetched(self):
        WatchProgress.objects.filter(title=self.pace).delete()
        self.assertEqual(self.refresh(), "untracked")
        self.assertEqual(self.fetched, [])

    def test_the_saved_list_stays_with_the_switch_off_and_when_nobody_has_the_show(self):
        self.refresh()
        self.switch(False)
        tmdb_copies.prune()
        self.assertEqual(len(self.saved_parts()), 6)
        WatchProgress.objects.filter(title=self.pace).delete()
        tmdb_copies.prune()
        self.assertEqual(len(self.saved_parts()), 6)

    def test_the_nightly_task_refreshes_it_without_a_tmdb_key_or_the_switch(self):
        with patch.object(other_sources, "download", return_value=json.dumps(sample()).encode()), \
                patch("tracker.integrations.tmdb._api_key", return_value=""):
            tasks.tmdb_copies_nightly()
        self.assertEqual(len(self.saved_parts()), 6)


class MismatchTests(SourceBase):
    def test_watches_the_list_doesnt_have_are_kept_listed_and_dont_change_the_total(self):
        lost = self.watch(1, 9, "A lost episode")
        renamed = self.watch(1, 1, "Something else entirely")
        self.refresh()
        self.assertTrue(Episode.objects.filter(pk=lost.pk).exists())
        self.assertEqual(WatchEvent.objects.filter(title=self.pace).count(), 2)
        found = other_sources.mismatches(self.pace)
        self.assertEqual([(m["season"], m["episode"]) for m in found], [(1, 1), (1, 9)])
        self.assertIsNone(found[1]["list_name"])
        self.assertEqual(found[0]["name"], "Something else entirely")
        self.assertEqual(Episode.objects.get(pk=renamed.pk).name, "Something else entirely")
        log = DataLog.objects.filter(detail__contains="don't match").get().detail
        self.assertIn("S1E9", log)
        self.assertIn("Nothing was deleted", log)
        # Still on its season, but the arc's total stays the list's.
        numbers = [e["episode_number"] for e in tmdb.get_season_details(ONE_PACE_ID, 1)["episodes"]]
        self.assertEqual(numbers, [1, 2, 3, 4, 9])
        self.assertEqual(TitleSeason.objects.get(title=self.pace, season=1).episode_count, 4)

    def test_maintenance_lists_them(self):
        self.watch(1, 9, "A lost episode")
        self.refresh()
        self.client.login(username="copyowner", password="pass12345")
        resp = self.client.get(reverse("admin_dashboard") + "?tab=maintenance")
        html = resp.content.decode()
        self.assertIn("Episodes come from the", html)
        self.assertIn("S1E9</span> A lost episode: not on the list", html)
