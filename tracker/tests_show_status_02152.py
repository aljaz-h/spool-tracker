"""0.215.2: one rule for a show's status on the title page (the status button
and the Household rows), and a removed show without a copy still lists the
episodes other people in the household watched."""

from django.contrib.auth.models import User
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from . import household
from .models import Episode, Profile, WatchEvent, WatchProgress
from .show_progress import show_status
from .tests_tmdb_copies_0215 import CopiesBase


class ShowStatusRuleTests(SimpleTestCase):
    def test_a_dropped_status_always_shows(self):
        for complete in (True, False, None):
            self.assertEqual(show_status("dropped", complete, True), "dropped")

    def test_with_a_known_total_the_episodes_decide(self):
        self.assertEqual(show_status(None, True, True), "completed")
        self.assertEqual(show_status("watching", True, True), "completed")
        self.assertEqual(show_status("completed", False, True), "watching")
        self.assertEqual(show_status("completed", False, False), "not_started")
        self.assertEqual(show_status("planned", False, False), "planned")

    def test_without_a_total_the_status_you_set(self):
        self.assertEqual(show_status("completed", None, False), "completed")
        self.assertEqual(show_status("completed", None, True), "completed")
        self.assertEqual(show_status("watching", None, False), "watching")
        self.assertEqual(show_status(None, None, True), "watching")
        self.assertEqual(show_status(None, None, False), "not_started")

    def test_the_household_rows_use_the_same_rule(self):
        member = {"progress_status": "completed", "plays": [object()]}
        self.assertEqual(household._tv_status(member, 3, 0), "completed")  # unknown total: as set
        self.assertEqual(household._tv_status(member, 3, 10), "watching")  # 3 of 10: the episodes decide
        self.assertEqual(household._tv_status({"progress_status": None, "plays": []}, 0, 0), "not_started")


class RemovedShowWithoutCopyTests(CopiesBase):
    """TMDB answers 404 and there is no copy: the case of the One Pace report."""

    def setUp(self):
        super().setUp()
        self.fake.state = "gone"
        self.mark_removed()
        self.friend = Profile.objects.create(user=User.objects.create_user("friend", password="pass12345"), display_name="Friend")
        now = timezone.now()
        for n, name in ((1, "Romance Dawn"), (2, "Orange Town"), (3, "Syrup Village")):
            ep = Episode.objects.create(title=self.show, season=1, episode=n, name=name)
            WatchEvent.objects.create(profile=self.friend, title=self.show, episode=ep, watched_at=now)

    def page(self):
        self.client.login(username="copyowner", password="pass12345")
        return self.client.get(reverse("title_detail", args=[self.show.pk]))

    def test_button_and_household_agree_on_the_status_you_set(self):
        WatchProgress.objects.filter(profile=self.profile, title=self.show).update(status=WatchProgress.Status.COMPLETED)
        ep = Episode.objects.get(title=self.show, season=1, episode=1)
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=ep, watched_at=timezone.now())
        response = self.page()
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        button = html[html.index(f'id="tv-watched-wrap-{self.show.pk}"'):]
        button = button[: button.index("</button>")]
        self.assertIn("Finished", button)
        self.assertNotIn("Watching", button)
        rows = {r["name"]: r["status"] for r in response.context["household"]["rows"]}
        self.assertEqual(rows["You"], "completed")

    def test_a_status_set_to_watching_reads_watching_in_both(self):
        ep = Episode.objects.get(title=self.show, season=1, episode=2)
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=ep, watched_at=timezone.now())
        response = self.page()
        html = response.content.decode()
        button = html[html.index(f'id="tv-watched-wrap-{self.show.pk}"'):]
        self.assertIn("<span>Watching</span>", button[: button.index("</button>")])
        rows = {r["name"]: r["status"] for r in response.context["household"]["rows"]}
        self.assertEqual(rows["You"], "watching")

    def test_the_episodes_others_watched_are_listed_to_mark(self):
        response = self.page()
        self.assertEqual(response.status_code, 200)
        for name in ("Romance Dawn", "Orange Town", "Syrup Village"):
            self.assertContains(response, name)
