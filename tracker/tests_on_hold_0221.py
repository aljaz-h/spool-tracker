"""SPL-60 and SPL-59 (0.221.0): the On hold status for shows, and getting the
Nuvio library into Spool (against a fake Nuvio, never the real one)."""
from datetime import timedelta
from unittest import mock

import requests
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import completion, notifications, season_alerts, selectors
from .models import (
    Episode,
    MediaType,
    Profile,
    ReleaseSchedule,
    Title,
    WatchEvent,
    WatchProgress,
)
from .show_progress import show_status


class OnHoldBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("holder", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Ana")
        # No TMDB id: nothing here reaches out to TMDB.
        self.show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024, external_ids={})
        self.e1 = Episode.objects.create(title=self.show, season=1, episode=1, runtime_minutes=40)
        self.e2 = Episode.objects.create(title=self.show, season=1, episode=2, runtime_minutes=40)
        self.e3 = Episode.objects.create(title=self.show, season=1, episode=3, runtime_minutes=40)
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=self.e1,
                                  watched_at=timezone.now() - timedelta(days=3))
        self.progress = WatchProgress.objects.create(profile=self.profile, title=self.show,
                                                     status=WatchProgress.Status.WATCHING, current_episode=self.e2,
                                                     position_seconds=600)
        self.client.force_login(self.user)

    def hold(self):
        return self.client.post(reverse("title_hold", args=[self.show.pk]))


class PutOnHoldTests(OnHoldBase):
    def test_the_status_menu_offers_it_and_keeps_progress_and_history(self):
        resp = self.hold()
        self.assertEqual(resp.status_code, 302)
        self.progress.refresh_from_db()
        self.assertEqual(self.progress.status, "on_hold")
        self.assertEqual((self.progress.current_episode, self.progress.position_seconds), (self.e2, 600))
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile).count(), 1)

    def test_the_menu_shows_put_on_hold_then_resume(self):
        from django.template.loader import render_to_string

        html = render_to_string("tracker/partials/tv_watched_menu_panel.html",
                                {"title": self.show, "progress": self.progress, "status": self.progress.status, "season_cards": [],
                                 "active_profile": self.profile})
        self.assertIn(reverse("title_hold", args=[self.show.pk]), html)
        self.hold()
        self.progress.refresh_from_db()
        html = render_to_string("tracker/partials/tv_watched_menu_panel.html",
                                {"title": self.show, "progress": self.progress, "status": self.progress.status, "season_cards": [],
                                 "active_profile": self.profile})
        self.assertIn("Resume watching", html)
        self.assertNotIn(reverse("title_hold", args=[self.show.pk]), html)

    def test_a_movie_cannot_be_put_on_hold(self):
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Glass Harbour", year=2019)
        self.assertEqual(self.client.post(reverse("title_hold", args=[movie.pk])).status_code, 404)

    def test_the_status_button_says_on_hold(self):
        self.assertEqual(show_status("on_hold", False, True), "on_hold")
        self.assertEqual(show_status("on_hold", None, True), "on_hold")
        self.hold()
        resp = self.client.get(reverse("title_detail", args=[self.show.pk]))
        self.assertContains(resp, "On hold")


class HiddenWhileOnHoldTests(OnHoldBase):
    def test_hidden_from_continue_watching(self):
        self.assertEqual(len(selectors.continue_watching(self.profile)), 1)
        self.hold()
        self.assertEqual(len(selectors.continue_watching(self.profile)), 0)

    def test_hidden_from_up_next(self):
        from django.core.cache import cache

        ReleaseSchedule.objects.create(title=self.show, episode=self.e3, release_type=ReleaseSchedule.ReleaseType.EPISODE,
                                       release_date=timezone.now() + timedelta(days=2))
        cache.clear()
        self.assertEqual(len(selectors.up_next(self.profile)), 1)
        self.hold()
        cache.clear()
        self.assertEqual(len(selectors.up_next(self.profile)), 0)

    def test_no_new_episode_or_season_alerts(self):
        self.assertIn(self.profile, notifications._profiles_watching(self.show))
        self.assertIn(self.profile, notifications._profiles_tracking(self.show))
        self.assertIn(self.profile, season_alerts._recipients(self.show))
        self.hold()
        self.assertNotIn(self.profile, notifications._profiles_watching(self.show))
        self.assertNotIn(self.profile, notifications._profiles_tracking(self.show))
        self.assertNotIn(self.profile, season_alerts._recipients(self.show))

    def test_other_people_still_get_alerts(self):
        other_user = User.objects.create_user("other", password="pw-for-tests-only")
        other = Profile.objects.create(user=other_user, display_name="Bo")
        WatchEvent.objects.create(profile=other, title=self.show, episode=self.e1, watched_at=timezone.now())
        self.hold()
        self.assertIn(other, notifications._profiles_watching(self.show))


class ResumeTests(OnHoldBase):
    def test_resuming_continues_at_the_same_episode(self):
        self.hold()
        self.client.post(reverse("title_resume_watching", args=[self.show.pk]))
        self.progress.refresh_from_db()
        self.assertEqual(self.progress.status, "watching")
        self.assertEqual((self.progress.current_episode, self.progress.position_seconds), (self.e2, 600))
        item = selectors.continue_watching(self.profile)[0]
        self.assertEqual(item["episode_number"], 2)

    def test_watching_an_episode_sets_it_back_to_watching(self):
        self.hold()
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=self.e2, watched_at=timezone.now())
        completion.sync_show_completion(self.profile, self.show, ensure_watching=True)
        self.progress.refresh_from_db()
        self.assertEqual(self.progress.status, "watching")

    def test_dropped_shows_are_still_left_alone(self):
        self.progress.status = WatchProgress.Status.DROPPED
        self.progress.save()
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=self.e2, watched_at=timezone.now())
        completion.sync_show_completion(self.profile, self.show, ensure_watching=True)
        self.progress.refresh_from_db()
        self.assertEqual(self.progress.status, "dropped")


class FindOnHoldShowsTests(OnHoldBase):
    def test_history_filters_by_show_status(self):
        other = Title.objects.create(media_type=MediaType.TV, name="Far Meadow", year=2023, external_ids={})
        WatchEvent.objects.create(profile=self.profile, title=other, watched_at=timezone.now())
        self.hold()
        resp = self.client.get(reverse("history") + "?show_status=on_hold")
        self.assertContains(resp, "Kestrel Point")
        self.assertNotContains(resp, "Far Meadow")
        self.assertEqual(resp.context["history_filters_active"], 1)
        resp = self.client.get(reverse("history"))
        self.assertContains(resp, "Far Meadow")
        self.assertContains(resp, 'value="on_hold"')

    def test_an_unknown_value_is_ignored(self):
        resp = self.client.get(reverse("history") + "?show_status=nonsense")
        self.assertEqual(resp.context["show_status"], "")


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class GetNuvioLibraryTests(TestCase):
    """SPL-59: "Get library" brings the Nuvio library into Spool."""

    def setUp(self):
        from .fake_nuvio import FakeNuvio
        from .models import NuvioConnection

        self.fake = FakeNuvio(profiles=(1,))
        self.user = User.objects.create_user("libget", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Ana")
        self.connection = NuvioConnection.objects.create(profile=self.profile, email="a@x.com", nuvio_profile_id=1)
        self.connection.set_refresh_token(self.fake.issue_refresh_token())
        self.connection.save()
        self.titles = {
            "tt0137523": Title.objects.create(media_type=MediaType.MOVIE, name="Glass Harbour", year=2019,
                                              external_ids={"imdb": "tt0137523"}),
            "tmdb:1399": Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024,
                                              external_ids={"tmdb": 1399}),
            "tmdb:2000": Title.objects.create(media_type=MediaType.TV, name="Far Meadow", year=2023,
                                              external_ids={"tmdb": 2000}),
            "tmdb:3000": Title.objects.create(media_type=MediaType.TV, name="Low Tide", year=2022,
                                              external_ids={"tmdb": 3000}),
        }
        self.client.force_login(self.user)

    def sync(self):
        from . import tasks

        # Title matching is covered by the Nuvio import tests; the ids here
        # resolve to the titles made above.
        def same(media_type, content_id, *a):
            return self.titles[content_id]

        with self.fake.patched(), mock.patch("tracker.integrations.nuvio._get_or_create_title", side_effect=same):
            return tasks.sync_nuvio_history(self.profile.id)

    def turn_on(self):
        with mock.patch("tracker.views._dispatch_sync_task_safely"):
            self.client.post(reverse("nuvio_library_toggle"), {"get_library": "on"})
        self.connection.refresh_from_db()

    def watchlist_names(self):
        from .models import WatchListItem

        return sorted(WatchListItem.objects.filter(watchlist__profile=self.profile, watchlist__is_watchlist=True)
                      .values_list("title__name", flat=True))

    def status(self, content_id):
        row = WatchProgress.objects.filter(profile=self.profile, title=self.titles[content_id]).first()
        return row and row.status

    def test_off_by_default(self):
        self.assertFalse(self.connection.get_library)
        self.fake.add_library(1, "tt0137523", "movie", "Glass Harbour")
        self.sync()
        self.assertEqual(self.watchlist_names(), [])
        self.assertFalse(any(name == "sync_pull_library" for name, _p in self.fake.calls))

    def test_statuses_come_in_and_plan_to_watch_goes_to_the_watchlist(self):
        self.fake.add_library(1, "tt0137523", "movie", "Glass Harbour", status="plantowatch", added_at=1000)
        self.fake.add_library(1, "tmdb:1399", "series", "Kestrel Point", status="hold", added_at=2000)
        self.fake.add_library(1, "tmdb:2000", "series", "Far Meadow", status="completed", added_at=3000)
        self.fake.add_library(1, "tmdb:3000", "series", "Low Tide", status=None, added_at=4000)
        self.turn_on()
        self.sync()
        self.assertEqual(self.watchlist_names(), ["Glass Harbour", "Low Tide"])
        self.assertEqual(self.status("tmdb:1399"), "on_hold")
        self.assertEqual(self.status("tmdb:2000"), "completed")
        # A status alone makes no watch history.
        self.assertFalse(WatchEvent.objects.filter(profile=self.profile).exists())

    def test_saved_titles_come_in_once(self):
        self.fake.add_library(1, "tt0137523", "movie", "Glass Harbour", status="plantowatch")
        self.turn_on()
        self.sync()
        self.sync()
        self.assertEqual(self.watchlist_names(), ["Glass Harbour"])

    def test_a_status_set_in_spool_is_never_overwritten(self):
        WatchProgress.objects.create(profile=self.profile, title=self.titles["tmdb:1399"], status="watching")
        WatchEvent.objects.create(profile=self.profile, title=self.titles["tt0137523"], watched_at=timezone.now())
        self.fake.add_library(1, "tmdb:1399", "series", "Kestrel Point", status="dropped")
        self.fake.add_library(1, "tt0137523", "movie", "Glass Harbour", status="plantowatch")
        self.turn_on()
        self.sync()
        self.assertEqual(self.status("tmdb:1399"), "watching")
        self.assertEqual(self.watchlist_names(), [])  # already watched in Spool

    def test_a_title_removed_in_spool_is_not_put_back(self):
        from .models import WatchListItem

        self.fake.add_library(1, "tt0137523", "movie", "Glass Harbour", status="plantowatch")
        self.turn_on()
        self.sync()
        WatchListItem.objects.filter(watchlist__profile=self.profile).delete()
        self.sync()
        self.assertEqual(self.watchlist_names(), [])

    def test_a_later_status_in_nuvio_is_used_only_where_spool_has_none(self):
        self.fake.add_library(1, "tmdb:1399", "series", "Kestrel Point", status="plantowatch")
        self.turn_on()
        self.sync()
        self.assertEqual(self.watchlist_names(), ["Kestrel Point"])
        self.fake.add_library(1, "tmdb:1399", "series", "Kestrel Point", status="watching", added_at=5)
        self.sync()
        self.assertEqual(self.status("tmdb:1399"), "watching")
        self.fake.add_library(1, "tmdb:1399", "series", "Kestrel Point", status="dropped", added_at=6)
        self.sync()
        self.assertEqual(self.status("tmdb:1399"), "watching")

    def test_nothing_in_nuvio_is_changed(self):
        self.fake.add_library(1, "tt0137523", "movie", "Glass Harbour", status="plantowatch")
        self.turn_on()
        self.sync()
        self.assertEqual(self.fake.writes("sync_push_library_items"), [])
        self.assertEqual(self.fake.refused, [])

    def test_switch_shows_only_when_importing(self):
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, "Get library")
        self.connection.sync_direction = "push"
        self.connection.save()
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertNotContains(resp, "Get library")

    def test_turning_it_off_stops_it_and_keeps_spool_as_is(self):
        self.fake.add_library(1, "tt0137523", "movie", "Glass Harbour", status="plantowatch")
        self.turn_on()
        self.sync()
        self.client.post(reverse("nuvio_library_toggle"), {})
        self.connection.refresh_from_db()
        self.assertFalse(self.connection.get_library)
        self.fake.add_library(1, "tmdb:3000", "series", "Low Tide")
        self.sync()
        self.assertEqual(self.watchlist_names(), ["Glass Harbour"])


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class OnHoldWithNuvioProgressTests(OnHoldBase):
    """Nuvio keeps re-reporting its Continue Watching entries on every sync:
    an On hold show stays On hold until it is really played again."""

    def setUp(self):
        super().setUp()
        from .fake_nuvio import FakeNuvio
        from .models import NuvioConnection

        self.fake = FakeNuvio(profiles=(1,))
        self.connection = NuvioConnection.objects.create(profile=self.profile, email="a@x.com", nuvio_profile_id=1)
        self.connection.set_refresh_token(self.fake.issue_refresh_token())
        self.connection.save()
        self.show.external_ids = {"tmdb": 1399, "nuvio": "tmdb:1399"}
        self.show.save()

    def sync(self):
        from . import tasks

        with self.fake.patched(), \
                mock.patch("tracker.integrations.nuvio._get_or_create_title", return_value=self.show), \
                mock.patch("tracker.episode_matching.resolve_episode_season", side_effect=lambda t, i, s, e: (s, e)):
            tasks.sync_nuvio_history(self.profile.id)
        self.progress.refresh_from_db()

    def test_an_old_entry_does_not_resume_it(self):
        played = int((timezone.now() - timedelta(days=2)).timestamp() * 1000)
        self.fake.add_progress(1, "tmdb:1399", "series", 600_000, 2_400_000, played, season=1, episode=2)
        self.hold()
        self.sync()
        self.assertEqual(self.progress.status, "on_hold")

    def test_an_old_near_finished_entry_does_not_complete_it(self):
        played = int((timezone.now() - timedelta(days=2)).timestamp() * 1000)
        self.fake.add_progress(1, "tmdb:1399", "series", 2_399_000, 2_400_000, played, season=1, episode=2)
        self.hold()
        self.sync()
        self.assertEqual(self.progress.status, "on_hold")

    def test_a_new_play_resumes_it(self):
        self.hold()
        played = int((timezone.now() + timedelta(minutes=5)).timestamp() * 1000)
        self.fake.add_progress(1, "tmdb:1399", "series", 900_000, 2_400_000, played, season=1, episode=2)
        self.sync()
        self.assertEqual(self.progress.status, "watching")
        self.assertEqual(self.progress.position_seconds, 900)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class NuvioChangesOnlyTests(TestCase):
    """SPL-61: after the first sync, only what changed in Nuvio is read."""

    def setUp(self):
        from .fake_nuvio import FakeNuvio
        from .models import NuvioConnection

        self.fake = FakeNuvio(profiles=(1,))
        self.user = User.objects.create_user("delta", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Ana")
        self.connection = NuvioConnection.objects.create(profile=self.profile, email="a@x.com", nuvio_profile_id=1)
        self.connection.set_refresh_token(self.fake.issue_refresh_token())
        self.connection.save()
        self.titles = {}
        for n in range(1, 6):
            cid = f"tt000000{n}"
            self.titles[cid] = Title.objects.create(media_type=MediaType.MOVIE, name=f"Film {n}", year=2000 + n,
                                                    external_ids={"imdb": cid})
        self.base = int((timezone.now() - timedelta(days=10)).timestamp() * 1000)

    def sync(self, profile=None):
        from . import tasks

        def same(media_type, content_id, *a):
            return self.titles[content_id]

        with self.fake.patched(), mock.patch("tracker.integrations.nuvio._get_or_create_title", side_effect=same):
            return tasks.sync_nuvio_history((profile or self.profile).id)

    def watched(self, n, minutes=0):
        self.fake.add_watched(1, f"tt000000{n}", "movie", self.base + n * 3_600_000 + minutes * 60_000)

    def reads(self, name):
        return sum(1 for function, _p in self.fake.calls if function == name)

    def plays(self, profile=None):
        return sorted(WatchEvent.objects.filter(profile=profile or self.profile)
                      .values_list("title__name", "watched_at"))

    def test_first_sync_reads_everything_then_only_changes(self):
        self.watched(1)
        self.watched(2)
        self.sync()
        self.assertEqual(self.reads("sync_pull_watched_items"), 1)
        self.connection.refresh_from_db()
        self.assertIsNotNone(self.connection.watched_cursor)
        self.watched(3)
        self.sync()
        self.assertEqual(self.reads("sync_pull_watched_items"), 1)  # no second full read
        self.assertEqual(self.reads("sync_pull_watched_items_delta"), 1)
        self.assertEqual(len(self.plays()), 3)

    def test_the_result_is_the_same_as_a_full_sync(self):
        from .models import NuvioConnection

        self.watched(1)
        self.sync()
        self.watched(2)
        self.watched(4, minutes=5)
        self.sync()
        self.watched(5)
        self.fake.remove_watched(1, "tt0000002")
        self.sync()
        # Someone else reading the same Nuvio profile in one full sync.
        other_user = User.objects.create_user("full", password="pw-for-tests-only")
        other = Profile.objects.create(user=other_user, display_name="Bo")
        conn = NuvioConnection.objects.create(profile=other, email="b@x.com", nuvio_profile_id=1)
        conn.set_refresh_token(self.fake.issue_refresh_token())
        conn.save()
        self.sync(other)
        full = [(name, at) for name, at in self.plays(other)]
        mine = [(name, at) for name, at in self.plays()]
        # Same, except that a watch removed in Nuvio stays in Spool.
        self.assertEqual([p for p in mine if p[0] != "Film 2"], full)
        self.assertIn("Film 2", [p[0] for p in mine])

    def test_removed_watches_delete_nothing_in_spool(self):
        self.watched(1)
        self.sync()
        self.fake.remove_watched(1, "tt0000001")
        self.sync()
        self.assertEqual(len(self.plays()), 1)

    def test_a_failed_sync_loses_nothing(self):
        self.watched(1)
        self.sync()
        self.connection.refresh_from_db()
        before = (self.connection.watched_cursor, self.connection.progress_cursor)
        self.watched(2)
        # The progress changes fail, and so does the full read it falls back to.
        self.fake.fail_next["sync_pull_watch_progress_delta"] = 503
        self.fake.fail_next["sync_pull_watch_progress"] = 503
        with self.assertRaises(requests.HTTPError):
            self.sync()
        self.connection.refresh_from_db()
        self.assertEqual((self.connection.watched_cursor, self.connection.progress_cursor), before)
        self.sync()
        self.assertEqual([name for name, _at in self.plays()], ["Film 1", "Film 2"])

    def test_unusable_changes_fall_back_to_reading_everything(self):
        self.watched(1)
        self.sync()
        self.watched(2)
        self.fake.fail_next["sync_pull_watched_items_delta"] = 500
        self.sync()
        self.assertEqual(self.reads("sync_pull_watched_items"), 2)
        self.assertEqual(len(self.plays()), 2)

    def test_a_feed_that_went_back_is_read_in_full(self):
        self.watched(1)
        self.sync()
        self.connection.refresh_from_db()
        self.connection.watched_cursor += 1000  # as if Nuvio's feed was reset
        self.connection.save()
        self.watched(2)
        self.sync()
        self.assertEqual(self.reads("sync_pull_watched_items"), 2)
        self.assertEqual(len(self.plays()), 2)
        self.connection.refresh_from_db()
        self.assertLess(self.connection.watched_cursor, 1000)

    def test_an_empty_answer_while_the_feed_moved_is_read_in_full(self):
        from .integrations import nuvio

        self.watched(1)
        self.sync()
        self.connection.refresh_from_db()
        before = self.connection.watched_cursor
        self.watched(2)
        with mock.patch.object(nuvio, "fetch_changes", side_effect=lambda t, p, kind, since: ([], since)):
            self.sync()
        self.assertEqual(self.reads("sync_pull_watched_items"), 2)
        self.assertEqual(len(self.plays()), 2)
        self.connection.refresh_from_db()
        self.assertGreater(self.connection.watched_cursor, before)

    def test_an_answer_in_the_wrong_shape_is_read_in_full(self):
        from .integrations import nuvio

        self.watched(1)
        self.sync()
        self.watched(2)
        real = nuvio._rpc

        def odd(function, *a, **k):
            return {"unexpected": True} if function == "sync_pull_watched_items_delta" else real(function, *a, **k)

        with mock.patch.object(nuvio, "_rpc", side_effect=odd):
            self.sync()
        self.assertEqual(self.reads("sync_pull_watched_items"), 2)
        self.assertEqual(len(self.plays()), 2)

    def test_a_429_on_the_changes_pauses_instead_of_reading_everything(self):
        self.watched(1)
        self.sync()
        self.watched(2)
        self.fake.limit_next["sync_pull_watched_items_delta"] = None
        self.sync()
        self.assertEqual(self.reads("429:sync_pull_watched_items_delta"), 1)
        self.assertEqual(self.reads("sync_pull_watched_items"), 1)  # no full read after the 429
        self.assertEqual(len(self.plays()), 2)  # the carry-on after the break read the change

    def test_out_of_order_changes_are_not_trusted(self):
        from .integrations import nuvio

        bad = [{"event_id": 7, "operation": "upsert"}, {"event_id": 5, "operation": "upsert"}]
        with mock.patch("tracker.integrations.nuvio._rpc", return_value=bad), self.assertRaises(nuvio.DeltaUnusable):
            nuvio.fetch_changes("token", 1, "watched", 4)


class ReviewFixesOnHoldTests(OnHoldBase):
    def test_a_show_with_plays_but_no_progress_row_can_be_put_on_hold(self):
        from django.template.loader import render_to_string

        html = render_to_string("tracker/partials/tv_watched_menu_panel.html",
                                {"title": self.show, "progress": None, "status": "watching", "season_cards": [],
                                 "active_profile": self.profile})
        self.assertIn(reverse("title_hold", args=[self.show.pk]), html)

    def test_a_play_from_an_import_after_the_hold_resumes_it(self):
        self.hold()
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=self.e2,
                                  watched_at=timezone.now() + timedelta(seconds=5))
        completion.sync_show_completion(self.profile, self.show)  # as every importer calls it
        self.progress.refresh_from_db()
        self.assertEqual(self.progress.status, "watching")

    def test_an_older_play_read_late_does_not(self):
        self.hold()
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=self.e2,
                                  watched_at=timezone.now() - timedelta(days=1))
        completion.sync_show_completion(self.profile, self.show)
        self.progress.refresh_from_db()
        self.assertEqual(self.progress.status, "on_hold")

    def test_the_filter_names_on_hold_shows_without_plays(self):
        quiet = Title.objects.create(media_type=MediaType.TV, name="Quiet Bay", year=2021, external_ids={})
        WatchProgress.objects.create(profile=self.profile, title=quiet, status="on_hold")
        resp = self.client.get(reverse("history") + "?show_status=on_hold")
        self.assertContains(resp, "No plays yet")
        self.assertContains(resp, "Quiet Bay")


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class GetLibraryWithProgressTests(GetNuvioLibraryTests):
    def test_a_paused_show_with_a_continue_watching_entry_comes_in_on_hold(self):
        played = int((timezone.now() - timedelta(days=1)).timestamp() * 1000)
        self.fake.add_progress(1, "tmdb:1399", "series", 600_000, 2_400_000, played, season=1, episode=2)
        self.fake.add_library(1, "tmdb:1399", "series", "Kestrel Point", status="hold", added_at=5)
        self.turn_on()
        with mock.patch("tracker.episode_matching.resolve_episode_season", side_effect=lambda t, i, s, e: (s, e)):
            self.sync()
        row = WatchProgress.objects.get(profile=self.profile, title=self.titles["tmdb:1399"])
        self.assertEqual(row.status, "on_hold")
        self.assertEqual((row.current_episode.episode, row.position_seconds), (2, 600))
