"""SPL-60 (0.221.0): the On hold status for shows."""
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import completion, notifications, season_alerts, selectors
from .models import Episode, MediaType, Profile, ReleaseSchedule, Title, WatchEvent, WatchProgress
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
                                {"title": self.show, "progress": self.progress, "season_cards": [], "active_profile": self.profile})
        self.assertIn(reverse("title_hold", args=[self.show.pk]), html)
        self.hold()
        self.progress.refresh_from_db()
        html = render_to_string("tracker/partials/tv_watched_menu_panel.html",
                                {"title": self.show, "progress": self.progress, "season_cards": [], "active_profile": self.profile})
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
