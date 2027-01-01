"""0.219.4: a Stats bar whose value is 0 draws nothing (no 3px stub); a small
value above 0 keeps its 3px. The element stays, so the labels stay."""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import MediaType, Profile, Title, WatchEvent


class EmptyStatsBarsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("bars", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Bars", timezone="UTC")
        self.client.force_login(self.user)
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="One Film", year=2020, runtime_minutes=100)
        self.at = timezone.now()
        WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=self.at)

    def chart(self, html, name):
        block = re.search(rf'<ol class="st-bars {name}">(.*?)</ol>', html, re.S)
        self.assertIsNotNone(block, name)
        return re.findall(r'<span[^>]*class="st-bar[ "][^>]*>', block.group(1))

    def test_an_hour_without_plays_is_marked_empty_and_kept(self):
        html = self.client.get(reverse("stats")).content.decode()
        bars = self.chart(html, "st-bars-hour")
        self.assertEqual(len(bars), 24)  # every hour keeps its element
        self.assertEqual(sum("is-zero" in b for b in bars), 23)
        self.assertNotIn("is-zero", bars[self.at.hour])  # the profile is on UTC

    def test_the_week_chart_marks_only_days_without_time(self):
        html = self.client.get(reverse("stats")).content.decode()
        bars = self.chart(html, "st-bars-week")  # the first is the average day
        self.assertEqual(len(bars), 7)
        self.assertEqual(sum("is-zero" not in b for b in bars), 1)

    def test_the_minimum_is_dropped_only_for_zero(self):
        css = (Path(settings.BASE_DIR) / "static" / "src" / "app.css").read_text(encoding="utf-8")
        self.assertIn(".st-bar.is-zero { min-height: 0; }", css)
        base = re.search(r"\.st-bar \{[^}]*\}", css).group(0)
        self.assertIn("min-height: 3px", base)
