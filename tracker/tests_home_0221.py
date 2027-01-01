"""0.221.0: Home's Continue watching row has every item, newest first, the
ones in the hero too, and Mark watched in the hero or on a tile updates both."""
import json
import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Episode, MediaType, Profile, Title, TitleFanartCache, WatchEvent, WatchProgress


class ContinueWatchingRowTests(TestCase):
    def setUp(self):
        user = User.objects.create_user("rowall", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=user, display_name="Rowan")
        self.client.force_login(user)

    def show(self, name, hours_ago):
        title = Title.objects.create(media_type=MediaType.TV, name=name, year=2024)
        TitleFanartCache.objects.create(title=title, backdrop_url=f"https://example.invalid/{title.pk}.jpg",
                                        fetch_attempted=True)
        eps = [Episode.objects.create(title=title, season=1, episode=n, runtime_minutes=40) for n in (1, 2, 3)]
        WatchProgress.objects.create(profile=self.profile, title=title, status=WatchProgress.Status.WATCHING)
        when = timezone.now() - timedelta(hours=hours_ago)
        WatchEvent.objects.create(profile=self.profile, title=title, episode=eps[0], watched_at=when)
        # The row and hero follow the last activity; set it, so shows made
        # within the same instant don't tie.
        WatchProgress.objects.filter(profile=self.profile, title=title).update(last_activity_at=when)
        return title

    def top(self):
        with patch("tracker.integrations.tmdb.get_full_details", return_value={}), \
                patch("tracker.integrations.tmdb.get_season_details", return_value={}):
            return self.client.get(reverse("dashboard_top"))

    @staticmethod
    def row(body):
        row = body[body.index('class="dash-continue"'):]
        return [int(pk) for pk in re.findall(r'id="watch-progress-card-(\d+)"', row)]

    def test_every_item_is_in_the_row_newest_first_the_hero_ones_too(self):
        old, mid, new = self.show("Old", 30), self.show("Mid", 20), self.show("New", 10)
        resp = self.top()
        body = resp.content.decode()
        heroes = [h["title"].pk for h in resp.context["heroes"]]
        self.assertEqual(heroes, [new.pk, mid.pk, old.pk])
        self.assertEqual(self.row(body), [new.pk, mid.pk, old.pk])
        # None of them is hidden (before 0.221.0 the hero's tile was, by CSS class).
        self.assertNotIn("cw-hero-first", body)
        self.assertNotIn("cw-in-hero", body)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_one_item_is_in_both_places(self):
        only = self.show("Only", 5)
        resp = self.top()
        body = resp.content.decode()
        self.assertEqual([h["title"].pk for h in resp.context["heroes"]], [only.pk])
        self.assertEqual(self.row(body), [only.pk])

    def test_hero_and_row_refresh_together_after_any_watch_change(self):
        self.show("A", 5)
        body = self.top().content.decode()
        head = body[:body.index(">")]
        self.assertIn('id="dash-top"', head)
        self.assertIn("watch", re.search(r'data-live="([^"]*)"', head).group(1).split())
        # Both the hero and the row are inside that one block.
        self.assertLess(body.index('class="dash-hero'), body.index('class="dash-continue"'))
        self.assertEqual(body.count('id="dash-top"'), 1)

    def test_mark_watched_in_the_hero_moves_the_tile_on_too(self):
        title = self.show("Moving", 5)
        resp = self.client.post(
            reverse("episode_mark_watched", args=[title.pk, 1, 2]),
            {"when": "now", "id_suffix": "-hero", "oob": "0"}, HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("watch", json.loads(resp["HX-Trigger"])["spool:changed"]["kinds"])
        row = self.top().content.decode().split('class="dash-continue"', 1)[1]
        card = row[row.index(f'id="watch-progress-card-{title.pk}"'):][:3000]
        self.assertIn("S1E3", card)  # the tile now offers the next episode

    def test_mark_watched_on_a_tile_moves_the_hero_on_too(self):
        title = self.show("Tile", 5)
        resp = self.client.post(reverse("episode_mark_watched", args=[title.pk, 1, 2]), {"when": "now"},
                                HTTP_HX_REQUEST="true")
        self.assertIn("watch", json.loads(resp["HX-Trigger"])["spool:changed"]["kinds"])
        hero = self.top().content.decode().split('class="dash-continue"', 1)[0]
        self.assertIn(reverse("episode_mark_watched", args=[title.pk, 1, 3]), hero)
