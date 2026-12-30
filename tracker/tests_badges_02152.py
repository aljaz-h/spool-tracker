"""0.215.2: rare tiers no longer pay extra XP. The one-time recount is quiet,
keeps every tier and pin, and the badges page says so once to those whose XP
went down."""

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import badges
from .badge_views import RARE_XP_NOTICE_TEXT
from .models import Notification, Profile, ProfileBadgeTier, ProfileLevelUp


def plain_badge():
    return next(b for b in badges.TIERED if b.category != "genres" and not b.one_off)


class RecountTests(TestCase):
    def setUp(self):
        self.badge = plain_badge()
        self.big = self._profile("Big")  # earned rare tiers in a household of nine
        self.solo = self._profile("Solo")
        # Tier 5 paid 120 with the bonus, its base is 80; tier 1 paid 8, base 5.
        self._tier(self.big, 1, 8)
        self._tier(self.big, 5, 120)
        self._tier(self.solo, 1, 5)
        Profile.objects.filter(pk=self.big.pk).update(
            badge_xp=128, badge_level_seen=badges.level_info(128).level, pinned_badges=[self.badge.key],
        )
        Profile.objects.filter(pk=self.solo.pk).update(badge_xp=5, badge_level_seen=1)

    def _profile(self, name):
        user = User.objects.create_user(username=name.lower(), password="pw-for-tests-only")
        return Profile.objects.get_or_create(user=user, defaults={"display_name": name})[0]

    def _tier(self, profile, tier, xp):
        ProfileBadgeTier.objects.create(profile=profile, badge_key=self.badge.key, tier=tier, xp=xp, notified=True)

    def recount(self):
        return badges.recount_without_rare_bonus(ProfileBadgeTier, Profile)

    def test_every_tier_goes_to_its_base_xp_and_the_total_follows(self):
        self.assertEqual(self.recount(), {self.big.pk: (128, 85)})
        self.assertEqual(
            sorted(ProfileBadgeTier.objects.filter(profile=self.big).values_list("tier", "xp")), [(1, 5), (5, 80)]
        )
        big = Profile.objects.get(pk=self.big.pk)
        self.assertEqual((big.badge_xp, big.badge_level_seen), (85, badges.level_info(85).level))

    def test_it_is_quiet_and_keeps_tiers_and_pins(self):
        tiers = ProfileBadgeTier.objects.count()
        self.recount()
        self.assertEqual(ProfileBadgeTier.objects.count(), tiers)
        self.assertFalse(ProfileLevelUp.objects.exists())
        self.assertFalse(Notification.objects.exists())
        self.assertTrue(ProfileBadgeTier.objects.filter(notified=False).count() == 0)
        self.assertEqual(Profile.objects.get(pk=self.big.pk).pinned_badges, [self.badge.key])

    def test_only_a_profile_whose_xp_went_down_gets_the_message(self):
        self.recount()
        self.assertEqual(Profile.objects.get(pk=self.big.pk).pending_notices, [badges.RARE_XP_NOTICE])
        self.assertEqual(Profile.objects.get(pk=self.solo.pk).pending_notices, [])

    def test_running_it_again_changes_nothing(self):
        self.recount()
        self.assertEqual(self.recount(), {})
        self.assertEqual(Profile.objects.get(pk=self.big.pk).pending_notices, [badges.RARE_XP_NOTICE])

    def test_pins_above_the_new_limit_stay(self):
        keys = [b.key for b in badges.TIERED[:6]]
        for key in keys:
            ProfileBadgeTier.objects.get_or_create(profile=self.big, badge_key=key, tier=1, defaults={"xp": 5})
        Profile.objects.filter(pk=self.big.pk).update(pinned_badges=keys)
        self.recount()
        big = Profile.objects.get(pk=self.big.pk)
        self.assertGreater(len(big.pinned_badges), badges.pin_limit(badges.level_info(big.badge_xp).level))
        self.assertEqual(big.pinned_badges, keys)
        self.assertEqual([c["key"] for c in badges.pinned_cards(big)], keys)

    def test_the_badges_page_says_it_once(self):
        self.recount()
        self.client.force_login(self.big.user)
        self.assertContains(self.client.get(reverse("badges")), RARE_XP_NOTICE_TEXT)
        self.assertEqual(self.client.post(reverse("badges_notice_close")).status_code, 200)
        self.assertEqual(Profile.objects.get(pk=self.big.pk).pending_notices, [])
        self.assertNotContains(self.client.get(reverse("badges")), RARE_XP_NOTICE_TEXT)

    def test_nobody_else_sees_it(self):
        self.recount()
        self.client.force_login(self.solo.user)
        self.assertNotContains(self.client.get(reverse("badges")), RARE_XP_NOTICE_TEXT)
        # Not on someone else's badges page either.
        self.client.force_login(self.solo.user)
        response = self.client.get(reverse("badges") + f"?profile={self.big.pk}")
        self.assertNotContains(response, RARE_XP_NOTICE_TEXT)
