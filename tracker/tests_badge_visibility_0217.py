"""0.217.0: badges.visible_to is the one rule for showing another profile's
level, rank or badges, everywhere. Someone who shows their badges but
doesn't share their activity keeps them to themselves: their level is left
out (no lock, no "private" text). Your own always shows."""

from django.contrib.auth.models import User
from django.template import Context, Template
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import badges
from .models import Notification, Profile, ProfileBadgeTier, ProfileLevelUp, ServiceAPIKey

HIDDEN_XP = 40000  # Level 89, Grandmaster
OWN_XP = 5000  # Level 26, Regular


class VisibilityBase(TestCase):
    def setUp(self):
        self.me = Profile.objects.create(
            user=User.objects.create_user("me0217", password="pw-for-tests-only"), display_name="Aljaz", badge_xp=OWN_XP,
        )
        self.client.login(username="me0217", password="pw-for-tests-only")
        # Badges on, sharing off: hidden from everyone else.
        self.quiet = Profile.objects.create(
            user=User.objects.create_user("quiet0217", password="pw-for-tests-only"), display_name="Maja",
            badge_xp=HIDDEN_XP, show_badges=True, share_activity=False, badges_to_feed=True,
        )
        self.hidden = badges.level_info(HIDDEN_XP)
        self.own = badges.level_info(OWN_XP)
        self.assertEqual((self.hidden.level, self.hidden.name), (89, "Grandmaster"))

    def assertNoHiddenLevel(self, html):
        self.assertNotIn(self.hidden.name, html)
        self.assertNotIn(f"Level {self.hidden.level}", html)
        self.assertNotIn(f"level {self.hidden.level}", html)
        self.assertNotIn("keeps their badges private", html)

    def get(self, name, *args, **params):
        resp = self.client.get(reverse(name, args=args), params)
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def check_rule(self):
        self.assertFalse(badges.visible_to(self.me, self.quiet))
        self.assertTrue(badges.visible_to(self.quiet, self.quiet))


class HouseholdMenuTests(VisibilityBase):
    def test_household_menu_leaves_the_level_out(self):
        html = self.get("dashboard")
        self.assertIn("Maja", html)
        self.assertNoHiddenLevel(html)

    def test_household_menu_shows_it_once_they_share(self):
        self.quiet.share_activity = True
        self.quiet.save()
        self.assertIn(self.hidden.name, self.get("dashboard"))

    def test_household_sheet_leaves_the_level_out(self):
        html = self.get("household_sheet")
        self.assertIn("Maja", html)
        self.assertNoHiddenLevel(html)


class AvatarLevelDotTests(VisibilityBase):
    def render(self, profile, viewer, own=False):
        tpl = Template("{% load badges_ui %}{% level_dot p own=own %}|{{ p|badge_level:viewer }}|{{ p|badge_level_name:viewer }}")
        return tpl.render(Context({"p": profile, "active_profile": viewer, "viewer": viewer, "own": own}))

    def test_the_dot_and_filters_follow_visible_to(self):
        self.check_rule()
        self.assertEqual(self.render(self.quiet, self.me).strip(), "||")
        # Nobody signed in: nothing.
        self.assertEqual(self.render(self.quiet, None).strip(), "||")
        # Your own: always.
        own = self.render(self.quiet, self.quiet)
        self.assertIn(f'title="Level {self.hidden.level}, {self.hidden.name}"', own)
        self.assertIn(f"|{self.hidden.level}|{self.hidden.name}", own)
        self.assertIn(f'title="Level {self.hidden.level}', self.render(self.quiet, self.me, own=True))


class PersonPopupTests(VisibilityBase):
    def test_popup_leaves_the_level_out(self):
        html = self.get("profile_popup", self.quiet.pk)
        self.assertNoHiddenLevel(html)
        self.assertNotIn("pp-level", html)

    def test_your_own_popup_shows_your_level_with_sharing_off(self):
        self.me.share_activity = False
        self.me.save()
        html = self.get("profile_popup", self.me.pk)
        # (The popup recounts XP from history, so the level itself is 1 here.)
        self.assertIn("pp-level", html)
        self.assertIn("Level 1 of 100", html)


class FeedTests(VisibilityBase):
    def setUp(self):
        super().setUp()
        ProfileLevelUp.objects.create(profile=self.quiet, level=self.hidden.level, xp_total=HIDDEN_XP, rank_name=self.hidden.name)
        ProfileBadgeTier.objects.create(profile=self.quiet, badge_key="marathoner", tier=3, xp=5, notified=True,
                                        earned_at=timezone.now())

    def test_feed_leaves_their_level_ups_and_badges_out(self):
        self.assertEqual(badges.feed_items(viewer=self.me), [])
        self.assertNoHiddenLevel(self.get("activity"))

    def test_your_own_show_in_your_feed_with_sharing_off(self):
        self.me.share_activity = False
        self.me.badges_to_feed = True
        self.me.save()
        ProfileLevelUp.objects.create(profile=self.me, level=self.own.level, xp_total=OWN_XP, rank_name=self.own.name)
        mine = badges.feed_items(viewer=self.me)
        self.assertEqual([(i["profile"].pk, i["kind"]) for i in mine], [(self.me.pk, "level_up")])
        self.assertIn(f"level {self.own.level}, {self.own.name}", self.get("activity"))
        # Not in anyone else's (Maja sees only her own).
        self.assertEqual({i["profile"].pk for i in badges.feed_items(viewer=self.quiet)}, {self.quiet.pk})


class CompareTests(VisibilityBase):
    def test_compare_leaves_the_level_out(self):
        self.assertNoHiddenLevel(self.get("stats"))
        self.assertNoHiddenLevel(self.get("stats", compare=self.quiet.pk))


class LeaderboardTests(VisibilityBase):
    def test_household_leaderboard_leaves_the_level_out(self):
        for period in ("week", "year"):
            self.assertNoHiddenLevel(self.get("activity", period=period))

    def test_badge_holders_leave_them_out_but_keep_you(self):
        ProfileBadgeTier.objects.create(profile=self.quiet, badge_key="marathoner", tier=3, xp=5, notified=True)
        ProfileBadgeTier.objects.create(profile=self.me, badge_key="marathoner", tier=1, xp=5, notified=True)
        self.me.share_activity = False
        self.me.save()
        members = badges.badge_detail(self.me, "marathoner", viewer=self.me)["members"]
        self.assertEqual([m["profile"].pk for m in members], [self.me.pk])
        html = self.get("badge_detail", "marathoner")
        self.assertNotIn("Maja", html)

    def test_their_badges_page_is_not_there_at_all(self):
        resp = self.client.get(reverse("badges"), {"profile": self.quiet.pk})
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn("keeps their badges private", resp.content.decode())


class NotificationTests(VisibilityBase):
    def test_their_level_up_never_reaches_your_notifications(self):
        ProfileLevelUp.objects.create(profile=self.quiet, level=self.hidden.level, xp_total=HIDDEN_XP, rank_name=self.hidden.name)
        ProfileBadgeTier.objects.create(profile=self.quiet, badge_key="marathoner", tier=3, xp=5, notified=False)
        self.assertEqual(badges.pending_unlocks(self.me), ([], []))
        self.assertFalse(Notification.objects.filter(profile=self.me).exists())
        self.assertNoHiddenLevel(self.get("notifications_panel"))
        self.assertNoHiddenLevel(self.get("notifications_list"))


class ApiTests(VisibilityBase):
    def test_api_has_no_level_or_badges(self):
        key = ServiceAPIKey.objects.create(name="spool-wrapped", key=ServiceAPIKey.generate_value())
        self.quiet.wrapped_enabled = True
        self.quiet.save()
        resp = self.client.get("/api/reports/profiles/", HTTP_AUTHORIZATION=f"Bearer {key.key}")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("Maja", body)
        for word in ("level", "badge", "xp", self.hidden.name):
            self.assertNotIn(word, body.lower())
