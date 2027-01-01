"""0.214.0 (badges-prompt.md): badges and levels that keep going.

Part 1: the title details the badges count, filled in by a background task.
"""

import datetime
import io
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from . import badges, scheduling, tasks, title_details
from .integrations import tmdb
from .models import (
    Episode,
    Genre,
    MediaType,
    Profile,
    ProfileBadgeTier,
    ProfileLevelUp,
    Title,
    TitleSeason,
    TmdbCollection,
    WatchEvent,
    WatchlistClearing,
    WatchProgress,
)


def _movie_details(tmdb_id, **extra):
    """What get_full_details(..., with_credits=True) returns for a movie."""
    return {
        "tmdb_id": tmdb_id, "media_type": "movie", "name": "A movie", "year": "2001",
        "countries": ["New Zealand", "United States of America"],
        "production_companies": ["WingNut Films", "New Line Cinema", "The Saul Zaentz Company"],
        "networks": [], "original_language": "en", "status": "Released",
        "release_date": "2001-12-18", "first_air_date": None,
        "collection_id": 119, "collection_name": "The Lord of the Rings Collection",
        "seasons": [], "season_air_dates": {}, "last_episode_to_air": None,
        "reports_credits": {"cast": ["Elijah Wood", "Ian McKellen"], "cast_genders": {"Elijah Wood": 2, "Ian McKellen": 2},
                            "directors": ["Peter Jackson"], "writers": ["Fran Walsh", "Philippa Boyens"]},
        **extra,
    }


def _show_details(tmdb_id, **extra):
    return {
        "tmdb_id": tmdb_id, "media_type": "tv", "name": "A show", "year": "2019",
        "countries": ["United Kingdom"], "production_companies": ["Two Brothers"], "networks": ["BBC One"],
        "original_language": "en", "status": "Returning Series",
        "release_date": None, "first_air_date": "2019-03-01",
        "collection_id": None, "collection_name": "",
        "seasons": [(1, 8), (2, 8), (3, 10)],
        "season_air_dates": {1: "2019-03-01", 2: "2021-03-01", 3: "2026-11-01"},
        "last_episode_to_air": {"air_date": "2026-12-20", "season_number": 3, "episode_number": 6, "name": ""},
        "reports_credits": {"cast": ["Olivia Colman"], "cast_genders": {"Olivia Colman": 1}, "directors": [], "writers": ["A Writer"]},
        **extra,
    }


class TitleDetailsSaveTests(TestCase):
    def test_saves_every_country_studio_and_the_rest(self):
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Fellowship", year=2001, external_ids={"tmdb": "120"})
        title_details.apply_details(movie, _movie_details(120))
        movie.refresh_from_db()
        self.assertEqual(movie.countries, ["New Zealand", "United States of America"])
        self.assertEqual(movie.studios, ["WingNut Films", "New Line Cinema", "The Saul Zaentz Company"])
        self.assertEqual((movie.original_language, movie.collection_tmdb_id, movie.collection_name),
                         ("en", 119, "The Lord of the Rings Collection"))
        self.assertEqual(movie.release_date, datetime.date(2001, 12, 18))
        self.assertEqual(movie.show_status, "")
        # The old single fields are filled where empty...
        self.assertEqual((movie.country, movie.studio, movie.network), ("New Zealand", "WingNut Films", ""))
        self.assertEqual(movie.directors, ["Peter Jackson"])
        self.assertEqual(movie.cast, ["Elijah Wood", "Ian McKellen"])
        self.assertEqual(movie.writers, ["Fran Walsh", "Philippa Boyens"])
        self.assertTrue(movie.details_found)
        self.assertIsNotNone(movie.details_checked_at)

    def test_keeps_the_old_fields_that_are_already_there(self):
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Fellowship", year=2001, external_ids={"tmdb": "120"},
                                     country="Wonderland", studio="Old Studio", directors=["Someone"], cast=["Old Cast"])
        title_details.apply_details(movie, _movie_details(120))
        movie.refresh_from_db()
        self.assertEqual((movie.country, movie.studio, movie.directors, movie.cast),
                         ("Wonderland", "Old Studio", ["Someone"], ["Old Cast"]))
        # The new fields are filled in all the same.
        self.assertEqual(len(movie.countries), 2)
        self.assertEqual(len(movie.studios), 3)

    def test_a_shows_seasons_count_only_aired_episodes(self):
        show = Title.objects.create(media_type=MediaType.TV, name="Show", year=2019, external_ids={"tmdb": "7"})
        title_details.apply_details(show, _show_details(7))
        show.refresh_from_db()
        self.assertEqual((show.network, show.studio, show.show_status), ("BBC One", "", "Returning Series"))
        self.assertEqual(show.release_date, datetime.date(2019, 3, 1))
        rows = list(TitleSeason.objects.filter(title=show).order_by("season").values_list("season", "episode_count", "aired_count"))
        self.assertEqual(rows, [(1, 8, 8), (2, 8, 8), (3, 10, 6)])
        # A season after the one airing now, and specials.
        rows = title_details._seasons({"seasons": [(0, 3), (1, 6), (2, 6)], "season_air_dates": {},
                                       "last_episode_to_air": {"season_number": 1, "episode_number": 6}})
        self.assertEqual([r[:3] for r in rows], [(1, 6, 6), (2, 6, 0)])
        # Nothing aired yet.
        rows = title_details._seasons({"seasons": [(1, 6)], "season_air_dates": {}, "last_episode_to_air": None})
        self.assertEqual([r[:3] for r in rows], [(1, 6, 0)])

    def test_a_season_tmdb_no_longer_lists_goes(self):
        show = Title.objects.create(media_type=MediaType.TV, name="Show", year=2019, external_ids={"tmdb": "7"})
        TitleSeason.objects.create(title=show, season=9, episode_count=1, aired_count=1)
        title_details.apply_details(show, _show_details(7))
        self.assertFalse(TitleSeason.objects.filter(title=show, season=9).exists())

    def test_every_director_of_a_co_directed_film_is_saved(self):
        credits = {"cast": [], "crew": [{"job": "Director", "name": "Joel Coen"}, {"job": "Writer", "name": "Ethan Coen"},
                                         {"job": "Director", "name": "Ethan Coen"}, {"job": "Director", "name": "Joel Coen"}]}
        self.assertEqual(tmdb._reports_credits(credits)["directors"], ["Joel Coen", "Ethan Coen"])

    def test_the_credits_come_from_the_same_request_and_read_like_the_old_helpers(self):
        credits = {
            "cast": [{"name": f"Actor {n}", "gender": 2, "id": n} for n in range(8)],
            "crew": [{"name": "Dir", "job": "Director"}, {"name": "Dir Two", "job": "Director"},
                     {"name": "Writer", "job": "Screenplay"}, {"name": "Writer", "job": "Writer"}, {"name": "Grip", "job": "Grip"}],
        }
        payload = {"id": 5, "title": "X", "release_date": "2020-01-01", "credits": credits}
        with patch("tracker.integrations.tmdb._list_request", return_value=payload) as request:
            details = tmdb.get_full_details("movie", 5, with_credits=True)
        self.assertEqual(request.call_count, 1)
        self.assertIn("credits", request.call_args.args[1]["append_to_response"])
        self.assertEqual(details["reports_credits"]["cast"], [f"Actor {n}" for n in range(5)])
        self.assertEqual(details["reports_credits"]["directors"], ["Dir", "Dir Two"])  # every director
        # The old helpers, given the same payload, say the same.
        with patch("tracker.integrations.tmdb._list_request", return_value=credits):
            self.assertEqual(tmdb.get_writers("movie", 5), details["reports_credits"]["writers"])
            self.assertEqual(tmdb.get_director("movie", 5)["name"], details["reports_credits"]["directors"][0])
            self.assertEqual([c["name"] for c in tmdb.get_credits("movie", 5, limit=5)], details["reports_credits"]["cast"])


@override_settings(TMDB_API_KEY="k")
class TitleDetailsBatchTests(TestCase):
    def _title(self, tmdb_id, kind=MediaType.MOVIE):
        return Title.objects.create(media_type=kind, name=f"T{tmdb_id}", year=2000, external_ids={"tmdb": str(tmdb_id)})

    def test_one_request_per_title_and_titles_tmdb_has_nothing_for_wait_30_days(self):
        found, gone = self._title(1), self._title(2)
        no_id = Title.objects.create(media_type=MediaType.MOVIE, name="No id", year=2000)
        answers = {"1": _movie_details(1, collection_id=None), "2": None}
        with patch("tracker.integrations.tmdb.get_full_details", side_effect=lambda kind, i, **kw: answers[str(i)]) as get, \
                patch("tracker.integrations.tmdb._api_key", return_value="k"):
            checked, n, ids = title_details.run_batch(gap=0)
        self.assertEqual((checked, n), (2, 1))
        self.assertEqual(get.call_count, 2)
        self.assertTrue(all(c.kwargs.get("with_credits") for c in get.call_args_list))
        gone.refresh_from_db()
        self.assertIs(gone.details_found, False)
        self.assertNotIn(no_id, title_details.pending())
        self.assertFalse(title_details.pending().exists())
        # 30 days later it is tried again.
        self.assertIn(gone, title_details.pending(now=timezone.now() + datetime.timedelta(days=31)))
        self.assertNotIn(found, title_details.pending(now=timezone.now() + datetime.timedelta(days=31)))

    def test_a_show_still_on_the_air_is_looked_up_again_after_a_week_an_ended_one_is_not(self):
        airing, ended, movie = self._title(5, MediaType.TV), self._title(6, MediaType.TV), self._title(7)
        week_ago = timezone.now() - datetime.timedelta(days=8)
        Title.objects.filter(pk=airing.pk).update(details_found=True, details_checked_at=week_ago, show_status="Returning Series")
        Title.objects.filter(pk=ended.pk).update(details_found=True, details_checked_at=week_ago, show_status="Ended")
        Title.objects.filter(pk=movie.pk).update(details_found=True, details_checked_at=week_ago)
        self.assertEqual(list(title_details.pending()), [airing])
        # Not counted as "left" in Settings > Maintenance: its details are there.
        self.assertEqual(title_details.progress()["left"], 0)

    def test_a_batch_that_gets_nothing_at_all_marks_nothing(self):
        for n in range(4):
            self._title(n + 1)
        with patch("tracker.integrations.tmdb.get_full_details", return_value=None), \
                patch("tracker.integrations.tmdb._api_key", return_value="k"):
            with self.assertRaises(title_details.TmdbUnavailable):
                title_details.run_batch(gap=0)
        self.assertEqual(title_details.pending().count(), 4)

    def test_no_tmdb_key_does_nothing(self):
        self._title(1)
        with patch("tracker.integrations.tmdb._api_key", return_value=""), \
                patch("tracker.integrations.tmdb.get_full_details") as get:
            self.assertEqual(title_details.run_batch(gap=0), (0, 0, []))
        get.assert_not_called()

    def test_titles_that_already_have_the_old_details_still_get_the_new_ones(self):
        old = Title.objects.create(media_type=MediaType.MOVIE, name="Old", year=2000, external_ids={"tmdb": "3"},
                                   country="France", studio="Gaumont", directors=["Besson"])
        self.assertIn(old, title_details.pending())

    def test_collections_are_saved_once_with_their_released_movies_and_refreshed_after_30_days(self):
        self._title(1)
        parts = {"id": 119, "name": "Rings", "parts": [
            {"id": 120, "release_date": "2001-12-18"}, {"id": 121, "release_date": "2002-12-18"},
            {"id": 999, "release_date": "2099-01-01"}, {"id": 998, "release_date": ""}]}
        with patch("tracker.integrations.tmdb.get_full_details", return_value=_movie_details(1)), \
                patch("tracker.integrations.tmdb._api_key", return_value="k"), \
                patch("tracker.integrations.tmdb._list_request", return_value=parts) as request:
            title_details.run_batch(gap=0)
        collection = TmdbCollection.objects.get(tmdb_id=119)
        self.assertEqual(collection.released_movie_ids, [120, 121])
        self.assertEqual(request.call_count, 1)
        self.assertEqual(title_details._collections_due(timezone.now()), [])
        self.assertEqual(title_details._collections_due(timezone.now() + datetime.timedelta(days=31)), [119])

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_the_task_carries_on_until_nothing_is_left_one_chain_at_a_time(self):
        self._title(1)
        with patch("tracker.title_details.run_batch", return_value=(1, 1, [])), \
                patch("tracker.title_details.pending") as pending, \
                patch("tracker.tasks.fill_title_details.apply_async") as again:
            pending.return_value.exists.return_value = True
            tasks.fill_title_details()
            again.assert_called_once()
            pending.return_value.exists.return_value = False
            again.reset_mock()
            tasks.fill_title_details()
            again.assert_not_called()
        # A second chain does not start while one runs.
        from django.core.cache import cache

        cache.add(title_details.LOCK_KEY, 1, 60)
        try:
            with patch("tracker.title_details.run_batch") as batch:
                self.assertEqual(tasks.fill_title_details(), "already running")
                batch.assert_not_called()
        finally:
            cache.delete(title_details.LOCK_KEY)

    def test_after_a_batch_the_badges_are_recounted_quietly(self):
        user = User.objects.create_user("viewer")
        profile = Profile.objects.create(user=user, display_name="Viewer")
        badges.rebuild(profile)  # the first rebuild is the silent backfill anyway
        Profile.objects.filter(pk=profile.pk).update(badge_level_seen=1)
        studios = [self._title(n) for n in range(1, 4)]
        for t in studios:
            WatchEvent.objects.create(profile=profile, title=t, watched_at=timezone.now() - datetime.timedelta(days=30))
        Profile.objects.filter(pk=profile.pk).update(badges_stale=False)
        answers = {str(n): _movie_details(n, production_companies=[f"Studio {n}"], collection_id=None) for n in range(1, 4)}
        with patch("tracker.integrations.tmdb.get_full_details", side_effect=lambda kind, i, **kw: answers[str(i)]), \
                patch("tracker.integrations.tmdb._api_key", return_value="k"):
            _, _, ids = title_details.run_batch(gap=0)
        title_details.recount_quietly(ids)
        tier = ProfileBadgeTier.objects.get(profile=profile, badge_key="studio_tour", tier=1)
        self.assertTrue(tier.notified)
        self.assertIsNone(tier.earned_at)
        self.assertFalse(ProfileLevelUp.objects.filter(profile=profile).exists())


class DirectorsAndRemovedTitlesTests(TestCase):
    """The two additions to Part 1: every director, and titles TMDB has removed."""

    def _title(self, tmdb_id, **extra):
        return Title.objects.create(media_type=MediaType.MOVIE, name=f"T{tmdb_id}", year=2000,
                                    external_ids={"tmdb": str(tmdb_id)}, **extra)

    def test_the_import_and_enrich_path_saves_every_director_too(self):
        credits = {"cast": [], "crew": [{"job": "Director", "name": "Lana Wachowski"},
                                        {"job": "Director", "name": "Lilly Wachowski"}]}
        with patch("tracker.integrations.tmdb._list_request", return_value=credits):
            meta = tmdb.get_reports_metadata("movie", 603, {"countries": [], "production_companies": []})
        self.assertEqual(meta["directors"], ["Lana Wachowski", "Lilly Wachowski"])

    def test_a_title_saved_with_only_its_first_director_gets_the_rest(self):
        one = self._title(1, directors=["Joel Coen"])
        other = self._title(2, directors=["Someone Else"])
        both = _movie_details(1, collection_id=None)
        both["reports_credits"]["directors"] = ["Joel Coen", "Ethan Coen"]
        title_details.apply_details(one, both)
        title_details.apply_details(other, both)
        one.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(one.directors, ["Joel Coen", "Ethan Coen"])
        self.assertEqual(other.directors, ["Someone Else"])  # a different list someone saved stays

    def test_a_batch_of_titles_tmdb_no_longer_has_is_marked_and_not_tried_every_night(self):
        import requests

        titles = [self._title(n) for n in range(1, 5)]
        response = MagicMock(status_code=404)
        # 0.215.0: TMDB's own 404 body; only that counts as "removed" (a
        # proxy's or gateway's 404 page doesn't).
        response.json.return_value = {"success": False, "status_code": 34,
                                      "status_message": "The resource you requested could not be found."}
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
        with patch("tracker.integrations.tmdb._http_session.get", return_value=response), \
                patch("tracker.integrations.tmdb._api_key", return_value="k"):
            checked, found, _ = title_details.run_batch(gap=0)  # no TmdbUnavailable: a 404 is an answer
        self.assertEqual((checked, found), (4, 0))
        for t in titles:
            t.refresh_from_db()
            self.assertIs(t.details_found, False)
        self.assertFalse(title_details.pending(now=timezone.now() + datetime.timedelta(days=1)).exists())
        self.assertEqual(title_details.pending(now=timezone.now() + datetime.timedelta(days=31)).count(), 4)
        self.assertEqual(title_details.progress()["missing"], 4)

    def test_tmdb_down_is_not_mistaken_for_removed_titles(self):
        import requests

        for n in range(1, 5):
            self._title(n)
        with patch("tracker.integrations.tmdb._http_session.get", side_effect=requests.ConnectionError()), \
                patch("tracker.integrations.tmdb._api_key", return_value="k"):
            with self.assertRaises(title_details.TmdbUnavailable):
                title_details.run_batch(gap=0)
        self.assertEqual(title_details.pending().count(), 4)

    def test_wrapped_and_the_stats_page_count_each_director_of_a_co_directed_film(self):
        from .stats_page import stats_extras
        from .wrapped.entries import HistoryEntry
        from .wrapped.year_stats import compute_year_in_review

        # Now, not a few hours ago: just after midnight on Jan 1 that would be
        # last year, which the stats page rightly leaves out.
        at = timezone.now()
        entry = HistoryEntry("Fargo", "movie", [], None, at.isoformat(), 98, directors=["Joel Coen", "Ethan Coen"])
        stats = compute_year_in_review([entry], at.year)
        self.assertIn("Joel Coen", str(stats.most_watched_directors))
        self.assertIn("Ethan Coen", str(stats.most_watched_directors))
        profile = Profile.objects.create(user=User.objects.create_user("d"), display_name="D")
        title = self._title(9, directors=["Joel Coen", "Ethan Coen"])
        WatchEvent.objects.create(profile=profile, title=title, watched_at=at)
        people = str(stats_extras(profile))
        self.assertIn("Joel Coen", people)
        self.assertIn("Ethan Coen", people)


class TimeUnknownTests(TestCase):
    def setUp(self):
        self.profile = Profile.objects.create(user=User.objects.create_user("p"), display_name="P")
        self.title = Title.objects.create(media_type=MediaType.MOVIE, name="M", year=2000)

    def _play(self, at, source=""):
        return WatchEvent.objects.create(profile=self.profile, title=self.title, watched_at=at, source=source)

    @override_settings(TIME_ZONE="Europe/Ljubljana")
    def test_only_date_only_imports_at_server_midnight_are_flagged(self):
        server = ZoneInfo("Europe/Ljubljana")
        midnight = datetime.datetime(2026, 3, 4, 0, 0, tzinfo=server)
        flagged = [self._play(midnight), self._play(midnight + datetime.timedelta(days=1), source=WatchEvent.Source.MAL)]
        kept = [
            self._play(midnight + datetime.timedelta(days=2), source=WatchEvent.Source.TRAKT),  # a real time from Trakt
            self._play(midnight + datetime.timedelta(days=3, seconds=1)),  # not exactly midnight
            self._play(datetime.datetime(2026, 3, 8, 0, 0, tzinfo=datetime.timezone.utc)),  # midnight in UTC, 01:00 here
        ]
        # A request may have the profile's own zone active; the server's counts.
        with timezone.override(ZoneInfo("America/New_York")):
            self.assertEqual(title_details.flag_time_unknown(), 2)
        for e in flagged:
            e.refresh_from_db()
            self.assertTrue(e.time_unknown)
        for e in kept:
            e.refresh_from_db()
            self.assertFalse(e.time_unknown)

    def test_imports_flag_their_plays_when_they_settle(self):
        e = self._play(datetime.datetime(2026, 3, 4, 0, 0, tzinfo=timezone.get_default_timezone()))
        badges.settle_imported_plays(self.profile)
        e.refresh_from_db()
        self.assertTrue(e.time_unknown)


class TitleDetailsScheduleTests(TestCase):
    def test_runs_every_night_and_after_an_update(self):
        with patch("tracker.tasks.fill_title_details.apply_async") as queued:
            call_command("bootstrap_periodic_tasks", stdout=io.StringIO())
        task = PeriodicTask.objects.get(name=scheduling.TITLE_DETAILS_TASK_NAME)
        self.assertEqual(task.task, "tracker.tasks.fill_title_details")
        self.assertTrue(task.enabled)
        queued.assert_called_once()

    def test_settings_maintenance_shows_how_far_it_is(self):
        user = User.objects.create_superuser("owner", password="pw-local")
        Profile.objects.create(user=user, display_name="Owner")
        Title.objects.create(media_type=MediaType.MOVIE, name="A", year=2000, external_ids={"tmdb": "1"},
                             details_found=True, details_checked_at=timezone.now())
        Title.objects.create(media_type=MediaType.MOVIE, name="B", year=2000, external_ids={"tmdb": "2"})
        self.client.force_login(user)
        html = self.client.get(reverse("maintenance_counts")).content.decode()
        self.assertIn('id="set-mdetails"', html)
        self.assertIn("1 of 2 done", html)
        Title.objects.filter(name="B").update(details_found=True, details_checked_at=timezone.now())
        html = self.client.get(reverse("maintenance_counts")).content.decode()
        self.assertIn("All done", html)


# --- Part 7: the badges, levels and the quiet recount ----------------------------------


# The 29 badges from before 0.214.0 and their five goals (git show 0.213.1:tracker/badges.py).
OLD_GOALS = {
    "projectionist": (10, 50, 100, 250, 500), "epic_length": (1, 10, 25, 50, 100),
    "double_bill": (1, 5, 25, 50, 100), "saga_keeper": (1, 3, 5, 10, 20), "studio_tour": (3, 5, 10, 25, 50),
    "sunrise_to_sunset": (1, 10, 25, 50, 100), "three_in_a_row": (1, 3, 5, 10, 25),
    "pilot_season": (10, 25, 50, 100, 250), "marathoner": (3, 5, 10, 20, 30),
    "credits_roll": (50, 250, 500, 1000, 2500), "series_finale": (1, 5, 10, 25, 50),
    "opening_theme": (5, 10, 25, 50, 100), "season_sweep": (1, 3, 10, 25, 50), "filler_free": (1, 3, 5, 10, 25),
    "simulcast": (1, 5, 10, 25, 50), "night_owl": (1, 10, 25, 50, 100), "streak_keeper": (3, 7, 14, 30, 60),
    "matinee": (5, 15, 50, 100, 250), "weekender": (1, 4, 12, 26, 52), "comfort_title": (2, 3, 5, 10, 20),
    "movie_night": (1, 5, 10, 25, 50), "cheering_section": (1, 5, 10, 25, 50), "shared_taste": (1, 3, 5, 10, 25),
    "group_binge": (1, 3, 10, 25, 50), "first_watch": (1, 10, 100, 500, 1000), "time_capsule": (2, 4, 6, 8, 10),
    "globetrotter": (3, 5, 10, 15, 25), "critic": (1, 10, 25, 100, 250), "genre_explorer": (3, 6, 10, 15, 19),
}

TMDB_GENRES = {
    "genre_action": "Action", "genre_thriller": "Thriller", "genre_adventure": "Adventure",
    "genre_scifi": "Science Fiction", "genre_comedy": "Comedy", "genre_horror": "Horror", "genre_drama": "Drama",
    "genre_fantasy": "Fantasy", "genre_crime": "Crime", "genre_mystery": "Mystery", "genre_family": "Family",
    "genre_history": "History", "genre_war": "War", "genre_animation": "Animation", "genre_music": "Music",
    "genre_western": "Western", "genre_romance": "Romance", "genre_documentary": "Documentary",
}


class _History:
    """Builders for a small, made-up watch history."""

    def setUp(self):
        self.n = 0
        self.tz = timezone.get_default_timezone()

    def _profile(self, **kwargs):
        self.n += 1
        return Profile.objects.create(
            user=User.objects.create_user(f"p{self.n}", password="pw-local"), display_name=f"P{self.n}", **kwargs
        )

    def _at(self, y, m, d, h=20, minute=0, tz=None):
        return datetime.datetime(y, m, d, h, minute, tzinfo=tz or self.tz)

    def _title(self, kind=MediaType.MOVIE, genres=(), **kwargs):
        self.n += 1
        kwargs.setdefault("year", 2015)
        title = Title.objects.create(media_type=kind, name=f"Title {self.n}", **kwargs)
        for name in genres:
            title.genres.add(Genre.objects.get_or_create(name=name)[0])
        return title

    def _episodes(self, show, count, season=1, runtime=None):
        return [Episode.objects.create(title=show, season=season, episode=i, runtime_minutes=runtime)
                for i in range(1, count + 1)]

    def _watch(self, profile, title, at=None, episode=None, **kwargs):
        return WatchEvent.objects.create(profile=profile, title=title, episode=episode,
                                         watched_at=at or self._at(2024, 5, 1), **kwargs)

    def _movies(self, profile, count, at=None, **kwargs):
        for _ in range(count):
            self._watch(profile, self._title(**kwargs), at)

    def _counts(self, profile, now=None):
        return badges.Counts(profile, now=now).all()


class EveryNewBadgeAtItsFirstGoalTests(_History, TestCase):
    """Each new badge at its first goal, and one short of it."""

    # Builders: (profile, n) -> a history that counts n for the badge.
    def b_member(self, p, n):
        Profile.objects.filter(pk=p.pk).update(created_at=timezone.now() - datetime.timedelta(days=32 * n))
        p.refresh_from_db()

    def b_hours(self, p, n):
        self._movies(p, n, runtime_minutes=60)

    def b_full_set(self, p, n):
        TmdbCollection.objects.create(tmdb_id=900 + self.n, released_movie_ids=[11, 12])
        cid = 900 + self.n
        self._watch(p, self._title(external_ids={"tmdb": "11"}, collection_tmdb_id=cid))
        if n:
            self._watch(p, self._title(external_ids={"tmdb": "12"}, collection_tmdb_id=cid))

    def b_festival(self, p, n):
        self._movies(p, 5 if n else 4, at=self._at(2024, 5, 4))  # a Saturday

    def _season(self, p, episodes, aired, watched, kind=MediaType.TV, days=1, **kwargs):
        show = self._title(kind, **kwargs)
        TitleSeason.objects.create(title=show, season=1, episode_count=episodes, aired_count=aired)
        for i, ep in enumerate(self._episodes(show, watched)):
            self._watch(p, show, self._at(2024, 5, 1 + (i % days)), episode=ep)
        return show

    def b_clean_season(self, p, n):
        self._season(p, 3, 3, 3 if n else 2)

    def b_long_runner(self, p, n):
        show = self._season(p, 100 if n else 99, 100 if n else 99, 1)
        WatchProgress.objects.create(profile=p, title=show, status=WatchProgress.Status.COMPLETED)

    def b_up_to_date(self, p, n):
        self._season(p, 10, 2, 2 if n else 1, show_status="Returning Series")

    def b_one_sitting(self, p, n):
        self._season(p, 6, 6, 6, days=1 if n else 2)

    def b_arc_runner(self, p, n):
        show = self._title(MediaType.ANIME)
        for ep in self._episodes(show, n):
            self._watch(p, show, episode=ep)

    def b_long_arc(self, p, n):
        self.b_arc_runner(p, 50 if n else 49)

    def b_directors_chair(self, p, n):
        for i in range(n):
            self._watch(p, self._title(directors=[f"Director {i}"]))

    def b_writers_room(self, p, n):
        for i in range(n):
            self._watch(p, self._title(writers=[f"Writer {i}"]))

    def b_ensemble(self, p, n):
        self._watch(p, self._title(cast=[f"Actor {i}" for i in range(n)]))

    def b_superfan(self, p, n):
        for _ in range(n):
            self._watch(p, self._title(cast=["The Lead"]))

    def b_leading_role(self, p, n):
        self.b_superfan(p, 10 if n else 9)

    def b_subtitle_reader(self, p, n):
        for lang in ("en", "ja", "fr")[:n]:
            self._watch(p, self._title(original_language=lang))

    def b_silver_screen(self, p, n):
        self._watch(p, self._title(year=1969 if n else 1970))

    def b_encore(self, p, n):
        movie = self._title()
        for i in range(n + 1):
            self._watch(p, movie, self._at(2024, 5, 1 + i))

    def b_year_round(self, p, n):
        movie = self._title()
        for i in range(n):
            self._watch(p, movie, self._at(2024, 5, 1 + i))

    def b_early_bird(self, p, n):
        self._watch(p, self._title(), self._at(2024, 5, 1, 6 if n else 9))

    def b_premiere_night(self, p, n):
        self._watch(p, self._title(release_date=datetime.date(2024, 5, 1 if n else 2)), self._at(2024, 5, 1))

    def b_full_house(self, p, n):
        movie = self._title()
        self._watch(p, movie)
        for _ in range(2 if n else 1):
            self._watch(self._profile(), movie)

    def b_fright_night(self, p, n):
        self._watch(p, self._title(genres=["Horror"]), self._at(2024, 10, 31 if n else 30))

    def b_fresh_reel(self, p, n):
        self._watch(p, self._title(), self._at(2024, 1, 1 if n else 2))

    def b_hat_trick(self, p, n):
        self._watch(p, self._title())
        show = self._title(MediaType.TV)
        self._watch(p, show, episode=self._episodes(show, 1)[0])
        anime = self._title(MediaType.ANIME)
        self._watch(p, anime, self._at(2024, 5, 1 if n else 2), episode=self._episodes(anime, 1)[0])

    def b_clean_slate(self, p, n):
        for _ in range(n):
            WatchlistClearing.objects.create(profile=p, title=self._title())

    def b_century(self, p, n):
        old = self._title(year=1924, release_date=datetime.date(1924, 5, 1))
        self._watch(p, old, self._at(2024, 5, 1) if n else self._at(2024, 4, 30))  # 100 years to the day

    def b_leap_day(self, p, n):
        self._watch(p, self._title(), self._at(2024, 2, 29 if n else 28))

    def b_friday_13th(self, p, n):
        self._watch(p, self._title(genres=["Horror"]), self._at(2024, 9, 13 if n else 12))  # Friday Sep 13, 2024

    def b_midnight_reel(self, p, n):
        self._watch(p, self._title(), self._at(2024, 1, 1, 0 if n else 1, 30))

    def b_triple_feature(self, p, n):
        for i in range(3 if n else 2):
            self._watch(p, self._title(collection_tmdb_id=777, external_ids={"tmdb": str(70 + i)}))

    def b_full_circle(self, p, n):
        movie = self._title()
        self._watch(p, movie, self._at(2022, 5, 1))
        self._watch(p, movie, self._at(2024, 5, 1 if n else 2))

    def _check(self, key, build):
        badge = badges.BADGE_BY_KEY[key]
        goal = badge.tiers[0]
        below_n = goal - 1
        for n, reached in ((goal, True), (below_n, False)):
            with self.subTest(key=key, n=n):
                p = self._profile()
                build(p, n)
                count = self._counts(p)[key]
                if reached:
                    self.assertGreaterEqual(count, goal)
                else:
                    self.assertLess(count, goal)
                badges.rebuild(p)
                held = ProfileBadgeTier.objects.filter(profile=p, badge_key=key, tier=1).exists()
                self.assertEqual(held, reached)

    def test_every_new_badge_has_a_case(self):
        new = {b.key for b in badges.BADGES} - set(OLD_GOALS) - set(badges.META_KEYS) - set(TMDB_GENRES)
        missing = {k for k in new if not hasattr(self, f"b_{k}")}
        self.assertEqual(missing, set())

    def test_milestones_movies_tv_and_anime(self):
        for key in ("member", "hours", "full_set", "festival", "clean_season", "long_runner", "up_to_date",
                    "one_sitting", "arc_runner", "long_arc"):
            self._check(key, getattr(self, f"b_{key}"))

    def test_people_discovery_habits_and_household(self):
        for key in ("directors_chair", "writers_room", "ensemble", "superfan", "leading_role", "subtitle_reader",
                    "silver_screen", "encore", "year_round", "early_bird", "premiere_night", "full_house"):
            self._check(key, getattr(self, f"b_{key}"))

    def test_one_offs(self):
        for key in ("fright_night", "fresh_reel", "hat_trick", "clean_slate", "century", "leap_day", "friday_13th",
                    "midnight_reel", "triple_feature", "full_circle"):
            self._check(key, getattr(self, f"b_{key}"))

    def test_every_genre_badge(self):
        for key, name in TMDB_GENRES.items():
            self._check(key, lambda p, n, name=name: self._movies(p, n, genres=[name]))

    def test_combined_tv_genres_count_for_both_halves_and_once_for_genre_explorer(self):
        p = self._profile()
        show = self._title(MediaType.TV, genres=["Action & Adventure", "Sci-Fi & Fantasy", "War & Politics"])
        self._watch(p, show, episode=self._episodes(show, 1)[0])
        counts = self._counts(p)
        for key in ("genre_action", "genre_adventure", "genre_scifi", "genre_fantasy", "genre_war"):
            self.assertEqual(counts[key], 1, key)
        self.assertEqual(counts["genre_explorer"], 3)
        self.assertEqual(counts["genre_drama"], 0)

    def test_completionist_and_all_gold_count_household_as_done_in_a_household_of_one(self):
        counter = badges.Counts(self._profile())
        tiered = [b for b in badges.TIERED]
        no_household = {(b.key, 1) for b in tiered if b.category != "household"}
        self.assertEqual(counter.meta(no_household, 1)["completionist"], 69)
        self.assertEqual(counter.meta(no_household, 2)["completionist"], 69 - sum(b.category == "household" for b in tiered))
        gold = {(next(b.key for b in tiered if b.category == c), 5) for c in badges.TIERED_CATEGORIES if c != "household"}
        self.assertEqual(counter.meta(gold, 1)["all_gold"], 9)
        self.assertEqual(counter.meta(gold, 3)["all_gold"], 8)
        # 0.215.2: no rare bonus, alone or not (it was 30 in a household of five).
        self.assertEqual(badges.tier_xp(3, 0, 1), 20)
        self.assertEqual(badges.tier_xp(3, 0, 5), 20)


class OldGoalsAndLevelsTests(TestCase):
    def test_the_29_old_badges_keep_their_first_five_goals_and_xp(self):
        for key, goals in OLD_GOALS.items():
            badge = badges.BADGE_BY_KEY[key]
            self.assertEqual(tuple(badge.tiers[:5]), goals, key)
            self.assertEqual([badges.base_xp(t, badge) for t in range(1, 6)], [5, 10, 20, 40, 80], key)

    def test_the_level_formula(self):
        floor = badges.level_floor
        self.assertEqual([floor(n) for n in (1, 2, 50, 51, 99, 100)], [0, 100, 14308, 14800, 47824, 48708])
        for xp, level in ((0, 1), (99, 1), (100, 2), (14799, 50), (14800, 51), (48707, 99), (48708, 100),
                          (10 ** 7, 100)):
            self.assertEqual(badges.level_info(xp).level, level, xp)
        self.assertEqual(floor(101), floor(100))  # nothing above the top
        self.assertEqual([badges.level_name(n) for n in (1, 10, 11, 50, 51, 100)],
                         ["Newcomer", "Newcomer", "Explorer", "Curator", "Expert", "Legend"])


class MemberMonthsTests(TestCase):
    def test_calendar_months(self):
        d = datetime.date
        cases = [
            (d(2024, 3, 15), d(2024, 4, 14), 0), (d(2024, 3, 15), d(2024, 4, 15), 1),
            (d(2023, 6, 10), d(2024, 6, 9), 11), (d(2023, 6, 10), d(2024, 6, 10), 12),
            (d(2024, 1, 31), d(2024, 2, 28), 0), (d(2024, 1, 31), d(2024, 2, 29), 1),
            (d(2023, 1, 31), d(2023, 2, 28), 1), (d(2024, 1, 31), d(2024, 3, 30), 1), (d(2024, 1, 31), d(2024, 3, 31), 2),
            (d(2024, 2, 29), d(2025, 2, 27), 11), (d(2024, 2, 29), d(2025, 2, 28), 12), (d(2024, 2, 29), d(2028, 2, 29), 48),
        ]
        for start, end, months in cases:
            self.assertEqual(badges.months_between(start, end), months, (start, end))

    def test_member_counts_from_the_day_the_profile_was_made_in_its_time_zone(self):
        profile = Profile.objects.create(user=User.objects.create_user("m", password="pw-local"), display_name="M")
        joined = datetime.datetime(2024, 3, 15, 12, tzinfo=datetime.timezone.utc)
        Profile.objects.filter(pk=profile.pk).update(created_at=joined)
        profile.refresh_from_db()
        at = lambda y, m, d: datetime.datetime(y, m, d, 12, tzinfo=datetime.timezone.utc)  # noqa: E731
        self.assertEqual(badges.Counts(profile, now=at(2024, 4, 14)).member(), 0)
        self.assertEqual(badges.Counts(profile, now=at(2024, 4, 15)).member(), 1)
        self.assertEqual(badges.Counts(profile, now=at(2025, 3, 15)).member(), 12)


class TimeOfDayTests(_History, TestCase):
    def test_the_profiles_time_zone_decides_the_hour_and_the_day(self):
        p = self._profile(timezone="America/New_York")
        # 03:00 UTC on Jan 1 is 22:00 on Dec 31 in New York: a night owl play, not New Year's Day.
        self._watch(p, self._title(), datetime.datetime(2024, 1, 1, 3, tzinfo=datetime.timezone.utc))
        counts = self._counts(p)
        self.assertEqual((counts["night_owl"], counts["fresh_reel"], counts["midnight_reel"]), (1, 0, 0))
        # 05:30 UTC on Jan 1 is 00:30 in New York: Midnight reel and New Year's Day.
        self._watch(p, self._title(), datetime.datetime(2024, 1, 1, 5, 30, tzinfo=datetime.timezone.utc))
        counts = self._counts(p)
        self.assertEqual((counts["fresh_reel"], counts["midnight_reel"]), (1, 1))

    def test_plays_with_no_time_of_day_skip_the_time_badges_but_keep_their_day(self):
        p = self._profile(timezone="America/New_York")
        midnight = self._at(2024, 1, 1, 0)  # server midnight, as a date-only import saves it
        self._watch(p, self._title(), midnight, time_unknown=True)
        counts = self._counts(p)
        for key in badges.TIME_OF_DAY_KEYS:
            self.assertEqual(counts[key], 0, key)
        self.assertEqual(counts["fresh_reel"], 1)  # still Jan 1, not Dec 31 in New York
        self.assertEqual(counts["first_watch"], 1)


class ScreenTimeTests(_History, TestCase):
    def test_screen_time_is_the_stats_pages_watch_time(self):
        from . import selectors

        p = self._profile()
        self._movies(p, 3, runtime_minutes=95)
        show = self._title(MediaType.TV)
        for ep in self._episodes(show, 7, runtime=44):
            self._watch(p, show, episode=ep)
        anime = self._title(MediaType.ANIME, runtime_minutes=24)
        for ep in self._episodes(anime, 5):
            self._watch(p, anime, episode=ep)
        expected = selectors.watch_time_breakdown(p)["all_time"]["combined"]["hours"]
        self.assertEqual(self._counts(p)["hours"], expected)


class QuietRecountTests(_History, TestCase):
    def test_the_one_time_recount_after_the_upgrade_is_silent(self):
        p = self._profile(badges_to_feed=True)
        self._movies(p, 12)
        old = ProfileBadgeTier.objects.create(profile=p, badge_key="projectionist", tier=1, xp=5,
                                              earned_at=self._at(2023, 1, 1), notified=True)
        # What migration 0105 does to every profile.
        Profile.objects.filter(pk=p.pk).update(badge_level_seen=0, badges_stale=True, badge_xp=5)
        p.refresh_from_db()
        badges.rebuild(p)
        new = ProfileBadgeTier.objects.filter(profile=p).exclude(pk=old.pk)
        self.assertTrue(new.exists())
        self.assertFalse(new.filter(earned_at__isnull=False).exists())
        self.assertFalse(new.filter(notified=False).exists())
        self.assertFalse(ProfileLevelUp.objects.filter(profile=p).exists())
        old.refresh_from_db()
        self.assertEqual((old.xp, old.earned_at, old.notified), (5, self._at(2023, 1, 1), True))
        # The feed only has the tier that was already there.
        feed = badges.feed_items(profile_id=p.pk)
        self.assertEqual([(i["kind"], i.get("badge_key"), i.get("tier")) for i in feed],
                         [("badge_tier", "projectionist", 1)])
        self.assertEqual(badges.pending_unlocks(p), ([], []))

    def test_a_new_member_tier_is_announced_in_a_quiet_nightly_rebuild(self):
        p = self._profile()
        Profile.objects.filter(pk=p.pk).update(created_at=timezone.now() - datetime.timedelta(days=40),
                                               badge_level_seen=3)
        p.refresh_from_db()
        self._movies(p, 12)
        badges.rebuild(p, quiet=True)
        member = ProfileBadgeTier.objects.get(profile=p, badge_key="member", tier=1)
        self.assertIsNotNone(member.earned_at)
        self.assertFalse(member.notified)
        others = ProfileBadgeTier.objects.filter(profile=p).exclude(badge_key="member")
        self.assertTrue(others.exists())
        self.assertFalse(others.filter(notified=False).exists())

    def test_old_level_ups_keep_their_name_and_are_not_shown_again(self):
        p = self._profile(badges_to_feed=True)
        old = ProfileLevelUp.objects.create(profile=p, level=5, xp_total=650, scale=1)
        self.assertEqual(badges.level_up_name(old), "Curator")  # the old level 5, not rank 1
        feed = [i for i in badges.feed_items(profile_id=p.pk) if i["kind"] == "level_up"]
        self.assertEqual([(i["level"], i["level_name"]) for i in feed], [(5, "Curator")])
        new = ProfileLevelUp.objects.create(profile=p, level=11, xp_total=1360, rank_name="Explorer")
        self.assertEqual(badges.pending_unlocks(p), ([], [new]))
        old.refresh_from_db()
        self.assertTrue(old.shown)

    def test_the_title_details_fill_keeps_older_tiers_quiet(self):
        p = self._profile()
        Profile.objects.filter(pk=p.pk).update(badge_level_seen=3)
        p.refresh_from_db()
        self._movies(p, 9, at=timezone.now() - datetime.timedelta(days=10))
        with patch.object(badges, "_details_filling", return_value=True):
            badges.rebuild(p)
        row = ProfileBadgeTier.objects.get(profile=p, badge_key="first_watch", tier=1)
        self.assertTrue(row.notified)  # reached by old plays while details came in: no popup
        self._movies(p, 1, at=timezone.now())  # the 10th movie, watched now
        with patch.object(badges, "_details_filling", return_value=True):
            badges.rebuild(p)
        self.assertFalse(ProfileBadgeTier.objects.get(profile=p, badge_key="projectionist", tier=1).notified)


class BadgePagesPart5Tests(_History, TestCase):
    def setUp(self):
        super().setUp()
        self.me = self._profile()
        self.client.force_login(self.me.user)

    def test_the_upgrade_notice_shows_once_with_a_close_button(self):
        Profile.objects.filter(pk=self.me.pk).update(badges_notice_closed=False)
        notice = "Badges now go up to tier 10 and levels up to 100. Your badges and XP are all still here."
        self.assertContains(self.client.get(reverse("badges")), notice)
        self.assertEqual(self.client.post(reverse("badges_notice_close")).status_code, 200)
        self.assertNotContains(self.client.get(reverse("badges")), notice)
        newcomer = self._profile()
        self.assertTrue(newcomer.badges_notice_closed)  # new profiles never see it

    def test_each_category_has_its_own_address_and_htmx_swaps_only_the_panel(self):
        url = reverse("badges_category", args=["tv"])
        full = self.client.get(url).content.decode()
        self.assertIn('id="bdg-nav"', full)
        self.assertIn('aria-current="page"', full)
        part = self.client.get(url, HTTP_HX_REQUEST="true", HTTP_HX_TARGET="bdg-panel").content.decode()
        self.assertIn('id="bdg-panel"', part)
        self.assertIn('hx-swap-oob="true"', part)  # moves the highlight in the list
        self.assertNotIn("<html", part)
        self.assertNotIn("Almost there", part)

    def test_almost_there_is_the_same_on_every_page_one_per_category(self):
        self._movies(self.me, 9)  # Projectionist 9 of 10
        show = self._title(MediaType.TV)
        for ep in self._episodes(show, 2):
            self._watch(self.me, show, episode=ep)  # Marathoner 2 of 3
        badges.rebuild(self.me)
        pages = [self.client.get(reverse("badges_category", args=[c])).context["data"]["almost"]
                 for c in ("movies", "habits")]
        keys = [[c["key"] for c in page] for page in pages]
        self.assertEqual(keys[0], keys[1])
        self.assertLessEqual(len(keys[0]), 3)
        cats = [c["category"] for c in pages[0]]
        self.assertEqual(len(cats), len(set(cats)))
