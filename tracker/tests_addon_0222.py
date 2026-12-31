"""SPL-62 (0.222.0): the optional Spool add-on for Nuvio (live watching).
Nuvio's requests are made by hand here, the sync goes to a fake Nuvio."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import nuvio_addon, redact
from .fake_nuvio import FakeNuvio
from .models import (
    Episode,
    MediaType,
    NuvioAddonLink,
    NuvioConnection,
    Profile,
    Title,
    WatchEvent,
    WatchProgress,
)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class AddonBase(TestCase):
    def setUp(self):
        self.fake = FakeNuvio(profiles=(1,))
        self.user = User.objects.create_user("addon", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Ana")
        self.connection = NuvioConnection.objects.create(profile=self.profile, email="a@x.com", nuvio_profile_id=1)
        self.connection.set_refresh_token(self.fake.issue_refresh_token())
        self.connection.save()
        self.movie = Title.objects.create(media_type=MediaType.MOVIE, name="Glass Harbour", year=2019,
                                          external_ids={"imdb": "tt0137523", "nuvio": "tt0137523"})
        self.show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024,
                                         external_ids={"tmdb": 1399, "nuvio": "tmdb:1399"})
        self.ep = Episode.objects.create(title=self.show, season=1, episode=2, runtime_minutes=40)
        self.client.force_login(self.user)
        self.token = nuvio_addon.make_link(self.profile)
        same = {"tt0137523": self.movie, "tmdb:1399": self.show}
        for target, value in (
            ("tracker.integrations.nuvio._get_or_create_title", lambda media_type, cid, *a, **k: same[cid]),
            ("tracker.episode_matching.resolve_episode_season", lambda t, i, s, e: (s, e)),
            ("tracker.completion.sync_show_completion", lambda *a, **k: None),
        ):
            patcher = mock.patch(target, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def event(self, kind, video_id, action, position, duration, token=None):
        url = reverse("nuvio_addon_player", args=[
            token or self.token, kind, video_id, f"action={action}&currentTime={position}&duration={duration}"])
        self.client.logout()  # Nuvio has no Spool sign-in
        try:
            return self.client.get(url)
        finally:
            self.client.force_login(self.user)

    def sync(self):
        from . import tasks

        with self.fake.patched():
            tasks.sync_nuvio_history(self.profile.id)


class AddonLinkTests(AddonBase):
    def test_the_manifest_asks_for_player_events_only(self):
        self.client.logout()
        resp = self.client.get(reverse("nuvio_addon_manifest", args=[self.token]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Access-Control-Allow-Origin"], "*")
        data = resp.json()
        self.assertEqual(data["resources"], ["player"])
        self.assertEqual(set(data["types"]), {"movie", "series"})
        for key in ("id", "name", "version"):
            self.assertTrue(data[key])

    def test_a_wrong_link_is_refused(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("nuvio_addon_manifest", args=["not-the-link"])).status_code, 404)
        self.assertEqual(self.event("movie", "tt0137523", "start", 0, 100, token="not-the-link").status_code, 404)

    def test_a_new_link_turns_off_the_old_one(self):
        old = self.token
        self.client.post(reverse("nuvio_addon_link"))
        new = nuvio_addon.token_for(self.profile)
        self.assertNotEqual(new, old)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("nuvio_addon_manifest", args=[old])).status_code, 404)
        self.assertEqual(self.client.get(reverse("nuvio_addon_manifest", args=[new])).status_code, 200)

    def test_turning_it_off_refuses_the_link(self):
        self.client.post(reverse("nuvio_addon_link"), {"off": "1"})
        self.assertFalse(NuvioAddonLink.objects.exists())
        self.assertEqual(self.event("movie", "tt0137523", "start", 0, 100).status_code, 404)

    def test_turning_it_off_works_without_a_connection(self):
        NuvioConnection.objects.all().delete()
        self.client.post(reverse("nuvio_addon_link"), {"off": "1"})
        self.assertFalse(NuvioAddonLink.objects.exists())

    def test_disconnecting_nuvio_turns_the_link_off(self):
        for name in ("disconnect_provider", "disconnect_and_wipe_provider"):
            with self.subTest(name):
                self.token = nuvio_addon.make_link(self.profile)
                NuvioConnection.objects.get_or_create(profile=self.profile, defaults={"email": "a@x.com", "nuvio_profile_id": 1})
                self.client.post(reverse(name, args=["nuvio"]))
                self.assertFalse(NuvioAddonLink.objects.exists())
                self.assertEqual(self.client.get(reverse("nuvio_addon_manifest", args=[self.token])).status_code, 404)

    def test_another_nuvio_account_or_profile_turns_the_link_off(self):
        def reconnect(email, nuvio_profile):
            session = {"access_token": "at", "refresh_token": self.fake.issue_refresh_token()}
            with mock.patch("tracker.integrations.nuvio.authenticate",
                            return_value=(session, [{"profile_index": nuvio_profile, "name": "P"}])), \
                    mock.patch("tracker.views._dispatch_sync_task_safely"):
                self.client.post(reverse("nuvio_connect_submit"), {"email": email, "password": "pw-for-tests-only"})

        reconnect("a@x.com", 1)  # the same account and profile: kept
        self.assertTrue(NuvioAddonLink.objects.exists())
        reconnect("a@x.com", 2)
        self.assertFalse(NuvioAddonLink.objects.exists())
        nuvio_addon.make_link(self.profile)
        reconnect("b@x.com", 2)
        self.assertFalse(NuvioAddonLink.objects.exists())

    def test_sentry_traces_hide_the_link_too(self):
        url = f"https://spool.example/nuvio-addon/{self.token}/manifest.json"
        event = {"type": "transaction", "request": {"url": url},
                 "spans": [{"data": {"url": url}, "description": f"GET {url}"}]}
        self.assertNotIn(self.token, str(redact.sentry_before_send(event, {})))

    def test_only_a_hash_is_looked_up_and_the_link_is_kept_encrypted(self):
        link = NuvioAddonLink.objects.get()
        self.assertNotIn(self.token, link.token_hash)
        self.assertNotIn(self.token, link.encrypted_token)

    def test_settings_shows_the_link_only_to_its_person(self):
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, "Live watching add-on")
        self.assertContains(resp, reverse("nuvio_addon_manifest", args=[self.token]))

    def test_people_without_it_see_make_a_link_and_nothing_changes(self):
        NuvioAddonLink.objects.all().delete()
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, "Make a link")
        self.sync()
        self.assertFalse(WatchEvent.objects.exists())

    def test_the_link_never_reaches_the_log(self):
        line = f"Not Found: /nuvio-addon/{self.token}/player/movie/tt1/action=stop.json"
        self.assertNotIn(self.token, redact.redact(line))
        self.assertIn("/nuvio-addon/[hidden]/", redact.redact(line))
        with self.assertLogs("django.request", level="WARNING") as logs:
            self.client.get(reverse("nuvio_addon_manifest", args=["an-old-link-" + "x" * 20]))
        from django.conf import settings

        self.assertIn("redact_secrets", settings.LOGGING["handlers"]["console"]["filters"])
        self.assertTrue(logs.output)


class LiveWatchingTests(AddonBase):
    def test_start_puts_it_on_continue_watching(self):
        resp = self.event("series", "tmdb:1399:1:2", "start", 300_000, 2_400_000)
        self.assertEqual(resp.json(), {"spool": "progress"})
        row = WatchProgress.objects.get(profile=self.profile)
        self.assertEqual((row.title, row.current_episode, row.position_seconds, row.status),
                         (self.show, self.ep, 300, "watching"))

    def test_nuvio_encoded_ids_are_understood(self):
        url = f"/nuvio-addon/{self.token}/player/series/tmdb%3A1399%3A1%3A2/action=pause&currentTime=600000&duration=2400000.json"
        self.client.logout()
        self.assertEqual(self.client.get(url).json(), {"spool": "progress"})
        self.assertEqual(WatchProgress.objects.get().position_seconds, 600)

    def test_stopping_near_the_end_logs_the_watch_once(self):
        self.event("movie", "tt0137523", "start", 0, 6_000_000)
        self.assertEqual(self.event("movie", "tt0137523", "stop", 5_700_000, 6_000_000).json(), {"spool": "watched"})
        self.assertEqual(self.event("movie", "tt0137523", "stop", 5_800_000, 6_000_000).json(), {"spool": "already"})
        event = WatchEvent.objects.get(profile=self.profile)
        self.assertEqual(event.source, WatchEvent.Source.NUVIO)  # never sent back to Nuvio

    def test_stopping_early_or_with_no_length_is_not_a_watch(self):
        self.event("movie", "tt0137523", "stop", 600_000, 6_000_000)
        self.event("movie", "tt0137523", "stop", 600_000, 0)
        self.assertFalse(WatchEvent.objects.exists())

    def test_addon_then_sync_counts_once(self):
        self.event("series", "tmdb:1399:1:2", "stop", 2_350_000, 2_400_000)
        nuvio_time = timezone.now() + timedelta(minutes=2)
        self.fake.add_watched(1, "tmdb:1399", "series", int(nuvio_time.timestamp() * 1000), season=1, episode=2)
        self.sync()
        events = WatchEvent.objects.filter(profile=self.profile)
        self.assertEqual(events.count(), 1)
        self.assertEqual(int(events.get().watched_at.timestamp()), int(nuvio_time.timestamp()))  # Nuvio's time

    def test_sync_then_addon_counts_once(self):
        nuvio_time = timezone.now() - timedelta(minutes=3)
        self.fake.add_watched(1, "tt0137523", "movie", int(nuvio_time.timestamp() * 1000))
        self.sync()
        self.assertEqual(self.event("movie", "tt0137523", "stop", 5_900_000, 6_000_000).json(), {"spool": "already"})
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile).count(), 1)

    def test_ignored_while_the_card_does_not_read_from_nuvio(self):
        for direction in ("push", "off"):
            self.connection.sync_direction = direction
            self.connection.save()
            self.assertEqual(self.event("movie", "tt0137523", "stop", 5_900_000, 6_000_000).json(), {"spool": "ignored"})
        self.assertFalse(WatchEvent.objects.exists())
        self.assertFalse(WatchProgress.objects.exists())

    def test_odd_events_are_ignored(self):
        for kind, video_id, action in (("movie", "tt0137523", "seek"), ("channel", "tt0137523", "start"),
                                       ("movie", "kitsu:1", "start"), ("series", "tmdb:1399", "start")):
            self.assertEqual(self.event(kind, video_id, action, 0, 100).json(), {"spool": "ignored"})
        self.assertFalse(WatchProgress.objects.exists())

    def test_it_only_adds(self):
        self.event("movie", "tt0137523", "stop", 5_900_000, 6_000_000)
        self.sync()
        self.assertEqual(self.fake.refused, [])
        self.assertEqual(self.fake.writes("sync_push_watched_items"), [])


class FakeNuvioCommandTests(TestCase):
    """manage.py fake_nuvio (test stacks only): library-only rows use titles
    nobody has played or tracked, so Get library has something to show."""

    def test_library_rows_avoid_titles_with_history(self):
        from django.core.management import call_command

        user = User.objects.create_user("cmd", password="pw-for-tests-only")
        profile = Profile.objects.create(user=user, display_name="Cmd")
        titles = {}
        for n in range(1, 5):
            titles[f"m{n}"] = Title.objects.create(media_type=MediaType.MOVIE, name=f"Film {n}", year=2000 + n,
                                                   external_ids={"imdb": f"tt000000{n}"})
            titles[f"s{n}"] = Title.objects.create(media_type=MediaType.TV, name=f"Show {n}", year=2000 + n,
                                                   external_ids={"tmdb": 100 + n})
        WatchEvent.objects.create(profile=profile, title=titles["m1"], watched_at=timezone.now())
        WatchEvent.objects.create(profile=profile, title=titles["m2"], watched_at=timezone.now())
        WatchProgress.objects.create(profile=profile, title=titles["s1"], status=WatchProgress.Status.WATCHING)
        seen = {}
        with mock.patch("tracker.fake_nuvio.serve", side_effect=lambda fake, **kw: seen.setdefault("fake", fake)):
            call_command("fake_nuvio", "--titles", "8", stdout=mock.MagicMock())
        library = seen["fake"].library(1)
        self.assertEqual(len(library), 4)
        played = {"tt0000001", "tt0000002", "tmdb:101"}
        self.assertFalse(played & {key[0] for key in library})
        self.assertEqual(sorted(row["status"] for row in library.values()),
                         ["hold", "plantowatch", "plantowatch", "watching"])
        self.assertTrue(seen["fake"].watched(1))

        # --untouched-for: only that person's history counts.
        other = Profile.objects.create(user=User.objects.create_user("other", password="pw-for-tests-only"),
                                       display_name="Other")
        WatchEvent.objects.create(profile=other, title=titles["m3"], watched_at=timezone.now())
        with mock.patch("tracker.fake_nuvio.serve", side_effect=lambda fake, **kw: seen.__setitem__("fake", fake)):
            call_command("fake_nuvio", "--titles", "8", "--untouched-for", "other", stdout=mock.MagicMock())
        keys = {key[0] for key in seen["fake"].library(1)}
        # Film 3 is now played by "other"; Films 1 and 2 are the watched rows.
        self.assertEqual(keys, {"tt0000004", "tmdb:103", "tmdb:104"})
