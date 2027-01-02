"""SPL-77 (0.223.1): "See activity" for the live watching add-on."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from . import addon_activity
from .models import AddonActivity, Profile, WatchEvent
from .tests_addon_0222 import AddonBase


class AddonActivityTests(AddonBase):
    def rows(self):
        return list(AddonActivity.objects.filter(profile=self.profile).order_by("-at", "-id"))

    def test_play_pause_stop_each_show_with_what_spool_did(self):
        self.event("series", "tmdb:1399:1:2", "start", 0, 2_400_000)
        self.event("series", "tmdb:1399:1:2", "pause", 960_000, 2_400_000)
        self.event("series", "tmdb:1399:1:2", "stop", 2_350_000, 2_400_000)
        stop, pause, start = self.rows()
        self.assertEqual((start.action_label, start.label, start.percent, start.result), ("Play", "Kestrel Point S1E2", 0, "progress"))
        self.assertEqual((pause.action_label, pause.percent), ("Pause", 40.0))
        self.assertEqual((stop.action_label, stop.result), ("Stop", "watched"))
        page = self.client.get(reverse("nuvio_addon_activity"))
        self.assertContains(page, "Last message")
        self.assertContains(page, "Kestrel Point S1E2")
        self.assertContains(page, "Added to your history")
        self.assertContains(page, "Updated Continue watching")
        self.assertContains(page, 'hx-trigger="every 5s"')

    def test_repeated_pauses_of_the_same_episode_are_one_line(self):
        for position in (600_000, 700_000, 800_000):
            self.event("series", "tmdb:1399:1:2", "pause", position, 2_400_000)
        [row] = self.rows()
        self.assertEqual(row.count, 3)
        self.assertEqual(row.percent, round(800_000 * 100 / 2_400_000, 1))

    def test_a_title_spool_cannot_recognise_shows_the_reason(self):
        with mock.patch("tracker.integrations.nuvio._get_or_create_title", side_effect=RuntimeError("no match")):
            self.event("movie", "tt7654321", "start", 0, 6_000_000)
        [row] = self.rows()
        self.assertEqual(row.result, "ignored")
        self.assertIn("couldn't recognise", row.reason)
        self.assertContains(self.client.get(reverse("nuvio_addon_activity")), "couldn&#x27;t recognise")

    def test_an_id_spool_cannot_read_and_an_odd_message_say_why(self):
        self.event("series", "nonsense", "start", 0, 100)
        self.event("movie", "tt0137523", "seek", 0, 100)
        odd, unreadable = self.rows()
        self.assertEqual(unreadable.reason, "Not a movie or episode id Spool can read")
        self.assertEqual(odd.reason, "Not a play, pause or stop message")

    def test_nothing_received_yet(self):
        self.assertContains(self.client.get(reverse("nuvio_addon_activity")), "Nothing received yet")

    def test_a_wrong_link_saves_nothing(self):
        self.event("movie", "tt0137523", "start", 0, 6_000_000, token="not-a-real-link")
        self.assertFalse(AddonActivity.objects.exists())

    def test_each_person_sees_only_their_own(self):
        self.event("movie", "tt0137523", "start", 0, 6_000_000)
        other = User.objects.create_user("other", password="pw-for-tests-only")
        Profile.objects.create(user=other, display_name="Bo")
        self.client.force_login(other)
        page = self.client.get(reverse("nuvio_addon_activity"))
        self.assertNotContains(page, "Glass Harbour")
        self.assertContains(page, "The add-on is off")

    def test_the_link_and_the_request_are_never_saved_or_shown(self):
        self.event("movie", "tt0137523", "start", 0, 6_000_000)
        row = self.rows()[0]
        saved = " ".join(str(getattr(row, f.attname)) for f in AddonActivity._meta.fields)
        self.assertNotIn(self.token, saved)
        self.assertNotIn("currentTime", saved)
        self.assertNotIn("127.0.0.1", saved)
        self.assertNotIn(self.token, self.client.get(reverse("nuvio_addon_activity")).content.decode())

    def test_keeps_the_last_100_and_7_days(self):
        now = timezone.now()
        AddonActivity.objects.bulk_create([
            AddonActivity(profile=self.profile, first_at=now - timedelta(minutes=i), at=now - timedelta(minutes=i),
                          action="pause", label=f"Film {i}", result="progress")
            for i in range(120)
        ] + [AddonActivity(profile=self.profile, first_at=now - timedelta(days=8), at=now - timedelta(days=8),
                           action="stop", label="Old", result="watched")])
        self.event("movie", "tt0137523", "start", 0, 6_000_000)
        self.assertEqual(AddonActivity.objects.filter(profile=self.profile).count(), addon_activity.KEEP)
        self.assertFalse(AddonActivity.objects.filter(label="Old").exists())
        self.assertEqual(self.rows()[0].label, "Glass Harbour")

    def test_a_failure_while_saving_never_stops_the_watch(self):
        self.event("movie", "tt0137523", "start", 0, 6_000_000)
        with mock.patch("tracker.addon_activity._record", side_effect=RuntimeError("disk full")):
            resp = self.event("movie", "tt0137523", "stop", 5_900_000, 6_000_000)
        self.assertEqual(resp.json(), {"spool": "watched"})
        self.assertTrue(WatchEvent.objects.filter(profile=self.profile, title=self.movie).exists())

    def test_passed_on_to_wetrakr_is_shown(self):
        with mock.patch("tracker.wetrakr_live.account_for", return_value=object()), \
                mock.patch("tracker.wetrakr_live.note"):
            self.event("movie", "tt0137523", "start", 0, 6_000_000)
        self.assertTrue(self.rows()[0].wetrakr)
        self.assertContains(self.client.get(reverse("nuvio_addon_activity")), "Passed on to WeTrakr")

    def test_the_card_has_a_see_activity_button(self):
        page = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(page, reverse("nuvio_addon_activity"))
        self.assertContains(page, "See activity")


class WeTrakrCardNameTests(AddonBase):
    """SPL-75 (part, 0.223.1): the card says WeTrakr, not Wetrakr."""

    def test_sending_to_wetrakr_is_spelled_right(self):
        from . import crypto
        from .models import ExternalAccount

        ExternalAccount.objects.create(profile=self.profile, provider="wetrakr", encrypted_access_token=crypto.encrypt("x"),
                                       sync_direction="push", push_confirmed_at=timezone.now())
        page = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(page, "Sending to WeTrakr")
        self.assertNotContains(page, "Sending to Wetrakr")
