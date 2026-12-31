"""0.219.0 (wrapped-prompt.md): Wrapped's numbers. One function for the
streak, levels from the tiers' XP, every country and studio counted, no
"Least watched", "Watching since", and unknown-time plays left out of the
time-of-day numbers."""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from . import selectors, stats_page
from .models import Episode, MediaType, Profile, ProfileBadgeTier, Title, WatchEvent
from .wrapped import extras, insights, numbers
from .wrapped.entries import history_entries, profile_tz
from .wrapped.stats import compute_stats
from .wrapped.year_stats import compute_all_time, compute_year_in_review

LA = ZoneInfo("America/Los_Angeles")


def local(y, m, d, h, mi=0, tz=LA):
    return datetime(y, m, d, h, mi, tzinfo=tz)


class Base(TestCase):
    tz_name = "America/Los_Angeles"

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = User.objects.create_user("w219", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Ana", timezone=self.tz_name)
        self.show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024, runtime_minutes=40)
        self.movie = Title.objects.create(media_type=MediaType.MOVIE, name="Glass Harbour", year=2019, runtime_minutes=100)
        self._ep = 0

    def episode(self):
        self._ep += 1
        return Episode.objects.create(title=self.show, season=1, episode=self._ep, runtime_minutes=40)

    def watch(self, when, title=None, episode=None, **kw):
        title = title or self.show
        if title is self.show and episode is None:
            episode = self.episode()
        return WatchEvent.objects.create(profile=self.profile, title=title, episode=episode, watched_at=when, **kw)


class StreakIsOneNumberTests(Base):
    """Wrapped said 47 and the badge 87: the badge counted days in the
    server's zone (UTC in the Celery job), Wrapped in the profile's. Both now
    count the profile's own days, and so does Stats."""

    def setUp(self):
        super().setUp()
        # Local Jan 1 at 01:00 and 23:00, then Jan 3 at 01:00. In UTC those
        # are Jan 1, Jan 2 and Jan 3 (three days in a row); in Los Angeles
        # only Jan 1 and Jan 3, so the longest run is 1 day.
        self.watch(local(2025, 1, 1, 1))
        self.watch(local(2025, 1, 1, 23))
        self.watch(local(2025, 1, 3, 1))
        # And a real 4-day run later on.
        for d in range(10, 14):
            self.watch(local(2025, 2, d, 22))

    def test_wrapped_stats_and_the_badge_agree_on_the_longest_streak(self):
        _current, badge = selectors.streaks(self.profile)
        entries = history_entries(self.profile, date(2025, 1, 1), date(2026, 1, 1))
        wrapped_tile = compute_stats(entries, self.tz_name).longest_streak_days
        wrapped_card = insights.streak(entries, profile_tz(self.profile))
        with timezone.override(LA):
            stats = stats_page._compute(WatchEvent.objects.filter(profile=self.profile), date(2025, 12, 31), "year")
        self.assertEqual(badge, 4)
        self.assertEqual(wrapped_tile, 4)
        self.assertEqual(wrapped_card.headline, "4-day streak")
        self.assertEqual(stats["tiles"]["longest_streak"], 4)

    def test_the_badge_counts_local_days_even_when_the_job_runs_in_utc(self):
        with timezone.override(dt_timezone.utc):
            days = numbers.local_days(self.profile)
        self.assertEqual(days[:2], [date(2025, 1, 1), date(2025, 1, 3)])
        self.assertEqual(numbers.longest_run(days).days, 4)

    def test_equally_long_runs_pick_the_earliest(self):
        run = numbers.longest_run([date(2025, 1, 1), date(2025, 1, 2), date(2025, 3, 1), date(2025, 3, 2)])
        self.assertEqual((run.days, run.start, run.end), (2, date(2025, 1, 1), date(2025, 1, 2)))
        self.assertEqual(numbers.longest_run([]).days, 0)

    def test_a_blank_profile_zone_falls_back_to_the_server_zone_not_utc(self):
        from django.conf import settings

        self.profile.timezone = ""
        self.assertEqual(profile_tz(self.profile).key, settings.TIME_ZONE)


class LevelAndTierTests(Base):
    def tier(self, key, n, xp, when):
        return ProfileBadgeTier.objects.create(profile=self.profile, badge_key=key, tier=n, xp=xp, earned_at=when)

    def test_all_time_counts_every_tier_and_shows_the_current_level(self):
        self.tier("projectionist", 1, 300, None)
        self.tier("projectionist", 2, 100, "2025-03-01T12:00:00Z")
        change = numbers.level_change(self.profile)
        self.assertEqual((change.start, change.end), (None, 4))  # 400 XP
        self.assertEqual(numbers.tiers_in(self.profile).count(), 2)

    def test_a_period_counts_only_tiers_dated_in_it(self):
        self.tier("projectionist", 1, 300, None)
        self.tier("projectionist", 2, 100, "2025-03-01T12:00:00Z")
        self.tier("epic_length", 1, 100, "2025-05-01T12:00:00Z")
        self.assertEqual(numbers.tiers_in(self.profile, date(2025, 3, 1), date(2025, 4, 1)).count(), 1)
        self.assertEqual(numbers.tiers_in(self.profile, date(2025, 1, 1), date(2026, 1, 1)).count(), 2)

    def test_the_start_is_unknown_while_undated_tiers_could_be_from_before(self):
        self.tier("projectionist", 1, 300, None)
        self.tier("projectionist", 2, 100, "2025-03-01T12:00:00Z")
        self.tier("epic_length", 1, 100, "2025-05-01T12:00:00Z")
        # Before the first dated tier: the undated one may or may not count.
        early = numbers.level_change(self.profile, date(2025, 1, 1), date(2026, 1, 1))
        self.assertIsNone(early.start)
        self.assertEqual(early.end, badges_level(500))
        # After it: the undated tier was backfilled before, so it counts.
        later = numbers.level_change(self.profile, date(2025, 4, 1), date(2025, 6, 1))
        self.assertEqual((later.start, later.end), (badges_level(400), badges_level(500)))
        self.assertTrue(later.moved)

    def test_an_undated_tier_added_after_dated_ones_does_not_count_before_them(self):
        # An import awards tiers quietly (no date) after tiers that have one.
        self.tier("projectionist", 1, 100, "2025-03-01T12:00:00Z")
        self.tier("epic_length", 1, 300, None)  # added later, by an import
        change = numbers.level_change(self.profile, date(2025, 2, 1), date(2025, 4, 1))
        self.assertEqual(change.start, 1)  # nothing before March 1... the import came after it
        later = numbers.level_change(self.profile, date(2025, 3, 2), date(2025, 4, 1))
        self.assertIsNone(later.start)  # the import's date isn't known relative to March 2

    def test_a_new_rank_is_named(self):
        from tracker import badges

        self.tier("projectionist", 1, badges.level_floor(10), "2025-01-05T12:00:00Z")
        self.tier("projectionist", 2, badges.level_floor(12) - badges.level_floor(10), "2025-06-05T12:00:00Z")
        change = numbers.level_change(self.profile, date(2025, 6, 1), date(2025, 7, 1))
        self.assertEqual((change.start, change.end), (10, 12))
        self.assertEqual(change.new_rank, "Explorer")
        card = extras.badges_card(self.profile, date(2025, 6, 1), date(2025, 7, 1))
        self.assertEqual(card.detail, "From level 10 to 12, and a new rank: Explorer.")

    def test_no_tiers_at_all_means_no_card(self):
        self.assertIsNone(extras.badges_card(self.profile))
        self.assertIsNone(extras.badges_card(self.profile, date(2025, 1, 1), date(2026, 1, 1)))


def badges_level(xp):
    from tracker import badges

    return badges.level_info(xp).level


class CountEveryCountryAndStudioTests(Base):
    def test_every_country_and_studio_of_a_title_counts_and_totals_are_real(self):
        self.movie.countries = ["US", "GB"]
        self.movie.studios = [f"Studio {i}" for i in range(35)]
        self.movie.save()
        self.watch(local(2025, 3, 1, 20), title=self.movie)
        entries = history_entries(self.profile, date(2025, 1, 1), date(2026, 1, 1))
        stats = compute_year_in_review(entries, 2025, self.tz_name)
        self.assertEqual([c.count for c in stats.movies.countries], [1, 1])  # one play, both countries
        self.assertEqual(stats.movies.country_count, 2)
        self.assertEqual(len(stats.movies.secondary), 30)  # the shortened list
        self.assertEqual(stats.movies.secondary_count, 35)  # the real total
        every = compute_all_time(entries, self.tz_name)
        self.assertEqual(len(every.countries), 2)
        self.assertEqual(every.movies.secondary_count, 35)

    def test_least_watched_is_gone(self):
        from pathlib import Path

        from django.conf import settings

        for name in ("wrapped_genres.html", "wrapped_geo.html", "wrapped_nets.html"):
            text = (Path(settings.BASE_DIR) / "tracker/templates/tracker/partials" / name).read_text(encoding="utf-8")
            self.assertNotIn("Least watched", text, name)


class WatchingSinceTests(Base):
    def test_all_time_says_watching_since_and_days_come_from_created_at(self):
        from tracker.wrapped import service

        self.watch(local(2017, 6, 1, 20))
        Profile.objects.filter(pk=self.profile.pk).update(created_at=timezone.now() - timedelta(days=9))
        self.profile.refresh_from_db()
        context = service.all_time_context(self.profile)
        self.assertEqual(context["since_line"], "Watching since 2017")
        self.assertEqual(context["stats"].days_on_spool, 10)


class UnknownTimeTests(Base):
    def test_unknown_time_plays_leave_the_binge_and_your_time_alone(self):
        for _ in range(8):
            self.watch(local(2025, 3, 1, 0), time_unknown=True)
        entries = history_entries(self.profile, date(2025, 1, 1), date(2026, 1, 1))
        tz = profile_tz(self.profile)
        self.assertIsNone(insights.binge(entries, tz))
        self.assertIsNone(insights.heatmap(entries, tz))
        self.assertEqual(insights.personality_metrics(entries, tz).night_share, 0.0)

    def test_known_time_plays_still_count(self):
        for h in range(18, 24):
            self.watch(local(2025, 3, 1, h))
        self.watch(local(2025, 3, 1, 12), time_unknown=True)
        entries = history_entries(self.profile, date(2025, 1, 1), date(2026, 1, 1))
        card = insights.binge(entries, profile_tz(self.profile))
        self.assertEqual(card.headline, "6 episodes of Kestrel Point")


class WrappedPageTests(Base):
    """Part 2: Month, Year and All time on one page (mockup 63)."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        for d in range(1, 6):
            self.watch(local(2025, 3, d, 20))
        self.watch(local(2025, 3, 7, 21), title=self.movie)
        self.watch(local(2025, 4, 2, 21), title=self.movie)

    def get(self, name, *args):
        from django.urls import reverse

        resp = self.client.get(reverse(name, args=args))
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_month_year_and_all_time_share_one_page(self):
        for name, args, big in (("wrapped_month", (2025, 3), "March"), ("wrapped_year", (2025,), "2025"),
                                ("wrapped_all_time", (), "All time")):
            html = self.get(name, *args)
            self.assertIn('class="wpg"', html)
            self.assertIn(big, html)
            self.assertIn("Your favourites", html)
            for gone in ("Least watched", "Show Trends", "Movie Trends", "wp-heat", "country-map"):
                self.assertNotIn(gone, html, (name, gone))

    def test_all_time_says_watching_since_and_shows_release_years(self):
        html = self.get("wrapped_all_time")
        self.assertIn("Watching since 2025", html)

    def test_review_links_land_on_the_year(self):
        from django.urls import reverse

        resp = self.client.get(reverse("wrapped_review", args=[2025]))
        self.assertRedirects(resp, reverse("wrapped_year", args=[2025]), fetch_redirect_response=False)

    def test_an_empty_period_says_so_and_draws_no_sections(self):
        html = self.get("wrapped_month", 2025, 8)
        self.assertIn("Nothing watched in August 2025", html)
        self.assertNotIn("Your favourites", html)
        page_part = html.split('class="wpg"', 1)[1].split("<script", 1)[0]
        self.assertNotIn("0%", page_part)

    def test_tiles_leave_out_zero_and_fill_their_row(self):
        from tracker.wrapped import page

        data = page.build(self.profile, page.Period(page.MONTH, 2025, 4), date(2026, 1, 5))
        labels = [t["label"] for t in data["tiles"]]
        self.assertNotIn("episodes", labels)  # April: one movie, no episodes
        self.assertEqual(page.rows_of(4), [2, 2])
        self.assertEqual(page.rows_of(5), [3, 2])
        self.assertEqual([t["span"] for t in page.fill_rows([{}] * 5)], [2, 2, 2, 3, 3])

    def test_shows_rank_by_time_and_movies_by_plays_then_time(self):
        from tracker.wrapped import page

        long_show = Title.objects.create(media_type=MediaType.TV, name="Long Night", year=2020, runtime_minutes=90)
        ep = Episode.objects.create(title=long_show, season=1, episode=1, runtime_minutes=300)
        self.watch(local(2025, 3, 10, 20), title=long_show, episode=ep)  # 300 min vs Kestrel's 5 x 40
        short = Title.objects.create(media_type=MediaType.MOVIE, name="Short", year=2020, runtime_minutes=20)
        for d in (11, 12, 13):
            self.watch(local(2025, 3, d, 20), title=short)
        data = page.build(self.profile, page.Period(page.YEAR, 2025), date(2026, 1, 5))
        favs = {f["key"]: f for f in data["favourites"]}
        self.assertEqual(favs["shows"]["top"]["name"], "Long Night")
        self.assertEqual(favs["movies"]["top"]["name"], "Short")  # 3 plays beat 2 longer ones
        self.assertEqual(favs["movies"]["top"]["value"], "Watched 3 times")

    def test_compare_uses_neutral_words(self):
        from tracker.wrapped import page

        self.watch(local(2024, 6, 1, 20), title=self.movie)
        data = page.build(self.profile, page.Period(page.YEAR, 2025), date(2026, 1, 5))
        self.assertEqual(data["compare"], "1 more title and 5 more hours than in 2024.")
        html = self.get("wrapped_year", 2025)
        self.assertNotIn("danger", html.split('class="wpg-compare"')[1][:200])

    def test_household_is_hidden_when_alone_and_lists_only_sharing_profiles(self):
        from tracker.wrapped import page

        period = page.Period(page.YEAR, 2025)
        self.assertIsNone(page.household(self.profile, period, date(2026, 1, 5)))
        private = Profile.objects.create(user=User.objects.create_user("p219", password="pw-for-tests-only"),
                                         display_name="Quiet", share_activity=False)
        WatchEvent.objects.create(profile=private, title=self.movie, watched_at=local(2025, 3, 3, 20))
        self.assertIsNone(page.household(self.profile, period, date(2026, 1, 5)))
        maja = Profile.objects.create(user=User.objects.create_user("m219", password="pw-for-tests-only"),
                                      display_name="Maja", share_activity=True)
        WatchEvent.objects.create(profile=maja, title=self.movie, watched_at=local(2025, 3, 3, 20))
        h = page.household(self.profile, period, date(2026, 1, 5))
        self.assertEqual([w["profile"].display_name for w in h["who"]], ["Ana", "Maja"])
        self.assertTrue(h["headline"].startswith("Two of you watched"))
        self.assertIsNone(h["match"])  # 1 title in common, under 10

    def test_closest_match_needs_ten_titles_in_common(self):
        from tracker.wrapped import page

        maja = Profile.objects.create(user=User.objects.create_user("m219", password="pw-for-tests-only"),
                                      display_name="Maja", share_activity=True)
        for i in range(10):
            t = Title.objects.create(media_type=MediaType.MOVIE, name=f"Film {i}", year=2020, runtime_minutes=90)
            WatchEvent.objects.create(profile=self.profile, title=t, watched_at=local(2025, 5, i + 1, 20), user_rating=8)
            WatchEvent.objects.create(profile=maja, title=t, watched_at=local(2025, 5, i + 1, 21), user_rating=9 if i < 4 else 3)
        h = page.household(self.profile, page.Period(page.YEAR, 2025), date(2026, 1, 5))
        self.assertEqual(h["match"]["profile"], maja)
        self.assertEqual(h["match"]["detail"], "10 titles in common, and you rated 4 of them alike")

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "w219"}})
    def test_a_closed_period_is_cached_and_a_new_play_refreshes_it(self):
        from django.core.cache import cache
        from django.test.utils import CaptureQueriesContext
        from django.db import connection

        from tracker.wrapped import page

        cache.clear()
        period = page.Period(page.YEAR, 2025)
        first = page.page_data(self.profile, period, date(2026, 1, 5))
        with CaptureQueriesContext(connection) as ctx:
            again = page.page_data(self.profile, period, date(2026, 1, 5))
        self.assertEqual(first, again)
        self.assertLessEqual(len(ctx.captured_queries), 5)  # the fingerprint, nothing rebuilt
        self.watch(local(2025, 3, 20, 20), title=self.movie)
        self.assertNotEqual(page.page_data(self.profile, period, date(2026, 1, 5))["tiles"], first["tiles"])

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "w219wl"}})
    def test_a_watchlist_change_refreshes_the_cached_page(self):
        from django.core.cache import cache

        from tracker.models import WatchListItem
        from tracker.watchlists import ensure_watchlist
        from tracker.wrapped import page

        cache.clear()
        period = page.Period(page.MONTH, 2025, 3)
        page.page_data(self.profile, period, date(2025, 3, 20))
        with __import__("unittest").mock.patch("django.utils.timezone.now", return_value=local(2025, 3, 18, 12)):
            WatchListItem.objects.create(watchlist=ensure_watchlist(self.profile), title=self.movie)
        tiles = page.page_data(self.profile, period, date(2025, 3, 20))["stood_out"]
        self.assertIn("Your Watchlist", [t["label"] for t in tiles])

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "w219bd"}})
    def test_a_page_without_its_hero_picture_is_kept_only_briefly(self):
        from django.core.cache import cache

        from tracker.wrapped import page

        cache.clear()
        with __import__("unittest").mock.patch.object(cache, "set", wraps=cache.set) as spy, \
                __import__("unittest").mock.patch.object(page, "_backdrop", return_value=""):
            page.page_data(self.profile, page.Period(page.YEAR, 2025), date(2026, 1, 5))
        self.assertEqual(spy.call_args.args[2], page.MISSING_PICTURE_TTL)

    def test_old_saved_recaps_still_open(self):
        from django.urls import reverse

        from tracker.models import WrappedReport

        for kind, since, until in (("year_in_review", date(2025, 1, 1), date(2026, 1, 1)),
                                   ("monthly", date(2025, 3, 1), date(2025, 4, 1))):
            WrappedReport.objects.create(profile=self.profile, kind=kind, since=since, until=until, status="success",
                                         period_label="x", token=f"tok{kind}" * 3)
        html = self.get("wrapped_year", 2025)
        self.assertIn("Saved recaps", html)
        self.assertIn("Make it again", html)
        resp = self.client.get(reverse("wrapped_review", args=[2025]), follow=True)
        self.assertEqual(resp.status_code, 200)


class WrappedNumbersAgreeTests(Base):
    """The same period shows the same numbers in Wrapped, Stats and Badges."""

    def test_wrapped_and_stats_agree_on_episodes_movies_and_streak_for_a_year(self):
        from tracker.wrapped import page

        for d in (1, 2, 3):
            self.watch(local(2025, 2, d, 23, 30))
        self.watch(local(2025, 2, 4, 0, 30), title=self.movie)
        data = page.build(self.profile, page.Period(page.YEAR, 2025), date(2025, 12, 31))
        tiles = {t["label"]: t["value"] for t in data["tiles"]}
        with timezone.override(LA):
            stats = stats_page._compute(WatchEvent.objects.filter(profile=self.profile), date(2025, 12, 31), "year")
        self.assertEqual(int(tiles["episodes"]), stats["tiles"]["episodes_year"])
        self.assertEqual(int(tiles["movie"]), stats["tiles"]["movies_year"])
        self.assertEqual(int(tiles["days in a row"]), stats["tiles"]["longest_streak"])
        self.assertEqual(int(tiles["days in a row"]), selectors.streaks(self.profile)[1])


class WrappedReadyTests(Base):
    """Part 5: recaps on for everybody, at 09:00 local on the 1st, one
    notification per period, idempotent, catching up, nothing for old
    periods, and December 2026 / 2026 made again once."""

    UPDATE = datetime(2026, 12, 31, 12, tzinfo=dt_timezone.utc)  # 0.219.0 installed

    def setUp(self):
        super().setUp()
        from unittest import mock

        import itertools

        counter = itertools.count()
        self.render = mock.patch("tracker.wrapped.render.render_png",
                                 side_effect=lambda *a, **k: (f"tok{next(counter):030d}", "/nonexistent.png"))
        self.render.start()
        self.addCleanup(self.render.stop)
        self.profile.timezone = "Europe/Ljubljana"
        self.profile.save()
        for d in (3, 4):
            self.watch(datetime(2026, 12, d, 20, tzinfo=ZoneInfo("Europe/Ljubljana")))
        self.watch(datetime(2026, 6, 1, 20, tzinfo=ZoneInfo("Europe/Ljubljana")), title=self.movie)

    def run_at(self, when, update=UPDATE):
        from tracker import tasks
        from unittest import mock

        with mock.patch("tracker.wrapped.service.update_time", return_value=update), \
                mock.patch("django.utils.timezone.now", return_value=when.astimezone(dt_timezone.utc)):
            return tasks.generate_wrapped_recaps(now=when)

    def notes(self):
        from tracker.models import Notification

        return list(Notification.objects.filter(profile=self.profile, kind=Notification.Kind.WRAPPED_READY)
                    .order_by("pk").values_list("message", flat=True))

    def test_the_note_shows_the_poster_and_opens_the_wrapped_page(self):
        from django.urls import reverse

        from tracker.wrapped import service

        service.announce(self.profile, "yearly", 2026, None, self.movie.pk)
        self.client.force_login(self.user)
        for name in ("notifications_panel", "notifications_list"):
            html = self.client.get(reverse(name)).content.decode()
            self.assertIn('href="/wrapped/2026/"', html, name)
            self.assertNotIn(f'href="/titles/{self.movie.pk}/"', html, name)

    def test_recaps_are_on_for_new_profiles(self):
        fresh = Profile.objects.create(user=User.objects.create_user("n219", password="pw-for-tests-only"), display_name="New")
        self.assertTrue(fresh.wrapped_recaps_enabled)

    def _editor(self):
        from django.db import connection

        return type("Editor", (), {"connection": connection, "add_field": __import__("unittest").mock.Mock()})()

    def _migration(self, name):
        import importlib

        return importlib.import_module(f"tracker.migrations.{name}")

    def _profile(self, name, recaps, webhook, discord=False):
        user = User.objects.create_user(name, password="pw-for-tests-only")
        return Profile.objects.create(
            user=user, display_name=name, wrapped_recaps_enabled=recaps, wrapped_discord_enabled=discord,
            wrapped_webhook_url="https://discord.com/api/webhooks/1/test-only" if webhook else "",
        )

    def test_updating_turns_recaps_on_but_discord_only_where_recaps_were_on(self):
        from django.apps import apps

        off_hook = self._profile("offhook", False, True)
        on_hook = self._profile("onhook", True, True)
        off_plain = self._profile("offplain", False, False)
        self._migration("0108_wrapped_recaps_on").note_consent_then_turn_on(apps, self._editor())
        for p in (off_hook, on_hook, off_plain):
            p.refresh_from_db()
            self.assertTrue(p.wrapped_recaps_enabled, p.display_name)  # page, bell and push for everybody
        self.assertFalse(off_hook.wrapped_discord_enabled)  # had recaps off: nothing to Discord
        self.assertTrue(on_hook.wrapped_discord_enabled)
        self.assertFalse(off_plain.wrapped_discord_enabled)

    def test_a_server_on_0_219_0_gets_the_switch_off_and_its_recaps_left_alone(self):
        from unittest import mock

        from django.apps import apps

        mig = self._migration("0109_wrapped_discord_repair")
        turned_off = self._profile("turnedoff", False, True)  # turned recaps off after 0.219.0
        editor = self._editor()
        with mock.patch.object(mig, "has_column", return_value=False):  # 0.219.0's 0108 added no column
            mig.repair(apps, editor)
        editor.add_field.assert_called_once()
        self.assertEqual(editor.add_field.call_args.args[1].name, "wrapped_discord_enabled")
        self.assertFalse(editor.add_field.call_args.args[1].default)  # off for everybody
        turned_off.refresh_from_db()
        self.assertFalse(turned_off.wrapped_recaps_enabled)  # their choice stays

    def test_a_server_on_0_219_1_has_every_discord_guess_undone(self):
        from django.apps import apps
        from django.db.migrations.recorder import MigrationRecorder

        guessed = self._profile("guessed", True, True, discord=True)
        turned_off = self._profile("turnedoff", False, True)
        MigrationRecorder.Migration.objects.create(app="tracker", name="0109_wrapped_discord_switch")
        self._migration("0109_wrapped_discord_repair").repair(apps, self._editor())
        guessed.refresh_from_db()
        turned_off.refresh_from_db()
        self.assertFalse(guessed.wrapped_discord_enabled)  # they turn it on themselves
        self.assertTrue(guessed.wrapped_recaps_enabled)
        self.assertFalse(turned_off.wrapped_recaps_enabled)

    def test_a_fresh_update_keeps_what_0108_recorded(self):
        from django.apps import apps

        agreed = self._profile("agreed", True, True, discord=True)
        self._migration("0109_wrapped_discord_repair").repair(apps, self._editor())
        agreed.refresh_from_db()
        self.assertTrue(agreed.wrapped_discord_enabled)

    @__import__("unittest").mock.patch("tracker.wrapped.service._post_to_discord")
    def test_recaps_never_go_to_discord_until_the_switch_is_on(self, post):
        from tracker.wrapped import service

        self.profile.wrapped_webhook_url = "https://discord.com/api/webhooks/1/test-only"
        self.profile.save()
        self.run_at(datetime(2027, 1, 1, 9, 5, tzinfo=ZoneInfo("Europe/Ljubljana")))
        post.assert_not_called()
        self.assertEqual(len(self.notes()), 1)  # the bell still has it
        self.profile.wrapped_discord_enabled = True
        self.profile.save()
        service.generate(self.profile, "monthly", 2026, 12)
        post.assert_called_once()

    def test_nothing_before_nine_on_the_first_then_one_notification_for_the_year(self):
        lj = ZoneInfo("Europe/Ljubljana")
        self.run_at(datetime(2027, 1, 1, 8, 30, tzinfo=lj))
        self.assertEqual(self.notes(), [])
        self.run_at(datetime(2027, 1, 1, 9, 5, tzinfo=lj))
        # Update came before: December 2026 and 2026 with one notification.
        self.assertEqual(self.notes(), ["Your 2026 is ready. Recaps can be turned off in Settings, Wrapped."])
        from tracker.models import Notification

        note = Notification.objects.get(profile=self.profile, kind=Notification.Kind.WRAPPED_READY)
        self.assertEqual(note.link, "/wrapped/2026/")
        self.assertEqual(note.title, self.movie)  # the number one title (100 min against 80), for its poster
        # Running again (twice in the hour, or every hour after) changes nothing.
        self.run_at(datetime(2027, 1, 1, 10, 5, tzinfo=lj))
        self.run_at(datetime(2027, 1, 1, 10, 5, tzinfo=lj))
        self.assertEqual(len(self.notes()), 1)
        from tracker.models import WrappedReport

        self.assertEqual(WrappedReport.objects.filter(profile=self.profile).count(), 2)
        self.assertFalse(WrappedReport.objects.filter(kind=WrappedReport.Kind.YEAR_IN_REVIEW).exists())

    def test_after_the_update_old_reports_are_made_again_once(self):
        from tracker.models import WrappedReport

        old = timezone.now() - timedelta(days=2)  # made by 0.218.0
        for kind, since, until in (("monthly", date(2026, 12, 1), date(2027, 1, 1)), ("yearly", date(2026, 1, 1), date(2027, 1, 1))):
            r = WrappedReport.objects.create(profile=self.profile, kind=kind, since=since, until=until, status="success", period_label="old")
            WrappedReport.objects.filter(pk=r.pk).update(created_at=old)
        update = timezone.now() - timedelta(minutes=5)  # then 0.219.0 was installed
        self.run_at(datetime(2027, 1, 3, 11, tzinfo=dt_timezone.utc), update=update)
        self.assertEqual(self.notes(), ["Your 2026 is ready. Recaps can be turned off in Settings, Wrapped."])
        self.assertEqual(WrappedReport.objects.filter(profile=self.profile, created_at__gte=update).count(), 2)
        self.run_at(datetime(2027, 1, 3, 12, tzinfo=dt_timezone.utc), update=update)
        self.assertEqual(len(self.notes()), 1)

    def test_no_notifications_for_periods_that_came_due_before_the_update(self):
        lj = ZoneInfo("Europe/Ljubljana")
        self.run_at(datetime(2026, 12, 31, 15, tzinfo=lj))  # November 2026 came due Dec 1
        self.assertEqual(self.notes(), [])

    def test_a_month_without_a_watch_gets_no_notification(self):
        lj = ZoneInfo("Europe/Ljubljana")
        self.run_at(datetime(2027, 2, 1, 9, 30, tzinfo=lj))  # January 2027: nothing watched
        self.assertEqual(self.notes(), [])

    def test_catches_up_after_downtime_and_names_the_month(self):
        lj = ZoneInfo("Europe/Ljubljana")
        self.watch(datetime(2027, 2, 10, 20, tzinfo=lj), title=self.movie)
        self.run_at(datetime(2027, 3, 4, 13, tzinfo=lj))  # the worker was down March 1 to 3
        self.assertEqual(self.notes(), ["Your February is ready. Recaps can be turned off in Settings, Wrapped."])
        self.watch(datetime(2027, 3, 10, 20, tzinfo=lj), title=self.movie)
        self.run_at(datetime(2027, 4, 1, 9, 1, tzinfo=lj))
        self.assertEqual(self.notes()[-1], "Your March is ready.")  # only the first one says where the switch is

    def test_the_hour_is_the_profiles_own(self):
        ny = ZoneInfo("America/New_York")
        self.profile.timezone = "America/New_York"
        self.profile.save()
        self.watch(datetime(2027, 2, 10, 20, tzinfo=ny), title=self.movie)
        self.run_at(datetime(2027, 3, 1, 9, 30, tzinfo=ZoneInfo("Europe/Ljubljana")))  # 03:30 in New York
        self.assertEqual(self.notes(), [])
        self.run_at(datetime(2027, 3, 1, 9, 1, tzinfo=ny))
        self.assertEqual(len(self.notes()), 1)

    def test_the_off_switch_still_works(self):
        self.profile.wrapped_recaps_enabled = False
        self.profile.save()
        self.run_at(datetime(2027, 1, 1, 9, 5, tzinfo=ZoneInfo("Europe/Ljubljana")))
        self.assertEqual(self.notes(), [])

    def test_a_failing_picture_still_announces_and_stops_retrying(self):
        from unittest import mock

        from tracker.models import WrappedReport

        self.render.stop()
        lj = ZoneInfo("Europe/Ljubljana")
        self.watch(datetime(2027, 2, 10, 20, tzinfo=lj), title=self.movie)
        with mock.patch("tracker.wrapped.render.render_png", side_effect=RuntimeError("no browser")):
            for h in range(9, 15):
                self.run_at(datetime(2027, 3, 1, h, 10, tzinfo=lj))
        self.render.start()
        self.assertEqual(WrappedReport.objects.filter(profile=self.profile, status="failed").count(), 3)
        self.assertEqual(len(self.notes()), 1)


    # A picture made from the page doesn't stand in for the recap.

    def test_a_picture_made_before_the_month_ended_does_not_stop_the_recap(self):
        from tracker.models import WrappedReport

        lj = ZoneInfo("Europe/Ljubljana")
        self.watch(datetime(2027, 2, 10, 20, tzinfo=lj), title=self.movie)
        early = WrappedReport.objects.create(profile=self.profile, kind="monthly", since=date(2027, 2, 1), until=date(2027, 3, 1),
                                             status="success", period_label="February 2027", token="m" * 30)
        WrappedReport.objects.filter(pk=early.pk).update(created_at=datetime(2027, 2, 20, 12, tzinfo=lj))
        self.run_at(datetime(2027, 3, 1, 9, 2, tzinfo=lj))
        self.assertEqual(self.notes(), ["Your February is ready. Recaps can be turned off in Settings, Wrapped."])

    def test_a_picture_made_after_the_recap_changes_nothing(self):
        lj = ZoneInfo("Europe/Ljubljana")
        self.watch(datetime(2027, 2, 10, 20, tzinfo=lj), title=self.movie)
        self.run_at(datetime(2027, 3, 1, 9, 2, tzinfo=lj))
        from tracker.wrapped import service

        with __import__("unittest").mock.patch("django.utils.timezone.now", return_value=datetime(2027, 3, 2, 12, tzinfo=dt_timezone.utc)):
            service.generate(self.profile, "monthly", 2027, 2, deliver=False)  # Share > Download on the page
        self.run_at(datetime(2027, 3, 2, 13, tzinfo=lj))
        self.assertEqual(len(self.notes()), 1)

    def test_updated_before_midnight_makes_december_and_2026_at_nine_local(self):
        """A server updated on Dec 31 before midnight: nothing that night; on
        January 1 at 09:00 each person's own time December and 2026 are made
        with everything watched until midnight, announced once."""
        from unittest import mock

        from tracker.models import Notification, WrappedReport
        from tracker.wrapped import service

        lj, ny = ZoneInfo("Europe/Ljubljana"), ZoneInfo("America/New_York")
        self.watch(datetime(2026, 12, 31, 23, 30, tzinfo=lj))  # half an hour before midnight
        self.watch(datetime(2027, 1, 1, 0, 30, tzinfo=lj))  # already January
        nyu = User.objects.create_user("w219ny", password="pw-for-tests-only")
        other = Profile.objects.create(user=nyu, display_name="Bo", timezone="America/New_York")
        for when in (datetime(2026, 12, 10, 20, tzinfo=ny), datetime(2026, 12, 31, 23, 50, tzinfo=ny)):
            WatchEvent.objects.create(profile=other, title=self.movie, watched_at=when)

        counts = {}

        def counted(real):
            def inner(profile, kind, year, month=None, *a, **k):
                result = real(profile, kind, year, month, *a, **k)
                counts[(profile.pk, kind, year, month)] = result[1]
                return result
            return inner

        def counted_year(real):
            def inner(profile, year, *a, **k):
                result = real(profile, year, *a, **k)
                counts[(profile.pk, "yearly", year, None)] = result[1]
                return result
            return inner

        update = datetime(2026, 12, 31, 21, 30, tzinfo=dt_timezone.utc)  # 22:30 in Ljubljana, 16:30 in New York
        first_note = {}
        with mock.patch.object(service, "card_context", counted(service.card_context)), \
                mock.patch.object(service, "year_in_review_context", counted_year(service.year_in_review_context)):
            run = datetime(2026, 12, 31, 22, tzinfo=dt_timezone.utc)
            while run <= datetime(2027, 1, 2, tzinfo=dt_timezone.utc):
                self.run_at(run, update=update)
                for prof in (self.profile, other):
                    if prof.pk not in first_note and Notification.objects.filter(profile=prof, kind=Notification.Kind.WRAPPED_READY).exists():
                        first_note[prof.pk] = run
                run += timedelta(hours=1)

        # Nothing tonight; the first note at 09:00 on January 1, their own time.
        self.assertEqual(first_note[self.profile.pk], datetime(2027, 1, 1, 9, tzinfo=lj))
        self.assertEqual(first_note[other.pk], datetime(2027, 1, 1, 9, tzinfo=ny))
        for prof in (self.profile, other):
            reports = WrappedReport.objects.filter(profile=prof, status=WrappedReport.Status.SUCCESS)
            self.assertEqual(sorted((r.kind, r.since) for r in reports),
                             [("monthly", date(2026, 12, 1)), ("yearly", date(2026, 1, 1))])
            notes = list(Notification.objects.filter(profile=prof, kind=Notification.Kind.WRAPPED_READY).values_list("data", flat=True))
            self.assertEqual(notes, [{"wrapped": "yearly:2026:0"}], prof.display_name)
        # Everything until midnight, nothing after it: Dec 3, Dec 4 and 23:30 on Dec 31.
        self.assertEqual(counts[(self.profile.pk, "monthly", 2026, 12)], 3)
        self.assertEqual(counts[(self.profile.pk, "yearly", 2026, None)], 4)  # and the June movie
        self.assertEqual(counts[(other.pk, "monthly", 2026, 12)], 2)


class YourTimeTests(Base):
    def test_the_busiest_night_hours_run_past_midnight(self):
        from tracker.wrapped import page

        for d in (6, 13, 20):  # Tuesdays in May 2025, around midnight
            for hour in (23, 0, 1):
                self.watch(local(2025, 5, d, hour))
        self.watch(local(2025, 5, 27, 4))  # one late outlier is left out
        data = page.build(self.profile, page.Period(page.MONTH, 2025, 5), date(2025, 12, 31))
        tile = next(t for t in data["stood_out"] if t["label"] == "Your time")
        self.assertEqual(tile["headline"], "Tuesday night")
        self.assertEqual(tile["detail"], "Mostly between 23:00 and 02:00.")
