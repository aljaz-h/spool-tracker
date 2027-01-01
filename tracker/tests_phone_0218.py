"""0.218.0 (phone-prompt.md version 3): History, Lists, Stats and the other
pages on phones. Server-side parts here; what only a browser can show is in
tests_browser.PhoneV3*BrowserTests."""
import re
from datetime import timedelta
from datetime import timezone as dt_timezone
from pathlib import Path

from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .models import Episode, MediaType, Profile, Title, WatchEvent


def read(rel):
    return (Path(django_settings.BASE_DIR) / rel).read_text(encoding="utf-8")


class StatsSectionTests(TestCase):
    """Stats on phones: one section at a time, at its own address (?section=),
    and only that section is worked out. No ?section= is the whole page."""

    SECTIONS = ("overview", "when", "titles", "taste", "household", "badges")

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = User.objects.create_user("stats218", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Aljaz", timezone="UTC", share_activity=True, show_badges=True)
        self.maja = Profile.objects.create(user=User.objects.create_user("maja218", password="pw-for-tests-only"),
                                           display_name="Maja", share_activity=True)
        self.client.force_login(self.user)
        now = timezone.now()
        show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024)
        for i in range(6):
            ep = Episode.objects.create(title=show, season=1, episode=i + 1, runtime_minutes=40)
            WatchEvent.objects.create(profile=self.profile, title=show, episode=ep, watched_at=now - timedelta(days=i))
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Star Harbor", year=2024, runtime_minutes=100)
        WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=now - timedelta(days=2))
        WatchEvent.objects.create(profile=self.maja, title=movie, watched_at=now - timedelta(days=3))

    def sections(self, html):
        return re.findall(r'<section id="st-([a-z]+)" class="st-section"', html)

    def test_without_a_section_the_whole_page_as_before(self):
        html = self.client.get(reverse("stats")).content.decode()
        self.assertEqual(self.sections(html), ["overview", "when", "titles", "taste", "household", "badges"])

    def test_each_section_alone_with_the_whole_menu(self):
        for key in self.SECTIONS:
            with self.subTest(section=key):
                html = self.client.get(reverse("stats"), {"section": key}).content.decode()
                self.assertEqual(self.sections(html), [key])
                # Every section stays in the menu, each with its own address.
                for other in self.SECTIONS:
                    self.assertIn(f'data-phone-href="?section={other}" data-section="{other}"', html)
                self.assertIn(f"x-data=\"{{ at: '{key}' }}\"", html)

    def test_one_section_works_out_less(self):
        with CaptureQueriesContext(connection) as full:
            self.client.get(reverse("stats"))
        for key in ("when", "titles", "badges"):
            with self.subTest(section=key), CaptureQueriesContext(connection) as one:
                self.client.get(reverse("stats"), {"section": key})
            self.assertLess(len(one), len(full))
        ctx = self.client.get(reverse("stats"), {"section": "when"}).context
        self.assertNotIn("watch_time_breakdown", ctx)
        self.assertNotIn("badge_latest", ctx)
        self.assertNotIn("taste_compatibility", ctx)
        self.assertIn("daily_breakdown", ctx)

    def test_the_period_keeps_the_section_and_the_section_keeps_the_period(self):
        resp = self.client.get(reverse("stats"), {"section": "when", "period": "all"})
        self.assertEqual(self.sections(resp.content.decode()), ["when"])
        urls = {p["key"]: p["url"] for p in resp.context["periods"]}
        self.assertIn("section=when", urls["all"])
        self.assertIn("section=when", urls["30d"] if "30d" in urls else next(iter(urls.values())))
        self.assertIn("period=all", resp.context["section_links"]["titles"])
        # The period switch answers with #stats-body only, still one section.
        body = self.client.get(reverse("stats"), {"section": "when", "period": "all"},
                               HTTP_HX_REQUEST="true", HTTP_HX_TARGET="stats-body").content.decode()
        self.assertNotIn("<html", body)
        self.assertEqual(self.sections(body), ["when"])

    def test_an_unknown_or_missing_section_shows_overview(self):
        html = self.client.get(reverse("stats"), {"section": "nope"}).content.decode()
        self.assertEqual(self.sections(html), ["overview"])
        # People needs credits these titles don't carry: Overview instead.
        resp = self.client.get(reverse("stats"), {"section": "people", "period": "all"})
        self.assertRedirects(resp, "/stats/?period=all&section=overview", fetch_redirect_response=False)
        # Maja hides her badges (your own always show): her Badges section isn't there.
        self.maja.show_badges = False
        self.maja.save()
        url = reverse("member_stats", args=[self.maja.pk])
        resp = self.client.get(url, {"section": "badges"})
        self.assertRedirects(resp, f"{url}?section=overview", fetch_redirect_response=False)

    def test_someone_elses_stats_by_section(self):
        html = self.client.get(reverse("member_stats", args=[self.maja.pk]), {"section": "titles"}).content.decode()
        self.assertEqual(self.sections(html), ["titles"])

    def test_phones_get_a_section_address_and_computers_the_whole_page(self):
        page = read("tracker/templates/tracker/stats.html")
        self.assertIn('q.set("section", location.hash.indexOf("#st-") === 0 ? location.hash.slice(4) : "overview");', page)
        self.assertIn('location.replace(location.pathname + (rest ? "?" + rest : "") + "#st-" + section);', page)
        js = read("static/js/phone-rows.js")
        self.assertIn("const STATS_PATH = /^\\/(profile\\/\\d+\\/)?stats\\/$/;", js)
        self.assertIn("url.searchParams.set('section', 'overview');", js)
        self.assertIn("(!item.hasAttribute('@click') || item.hasAttribute('data-phone-href'))", js)


class HistoryPhoneTests(TestCase):
    """History on phones: type, year and search in one row; days in parts
    with Load more (the page numbers stay for computers)."""

    def setUp(self):
        self.user = User.objects.create_user("hist218", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Aljaz", timezone="UTC")
        self.client.force_login(self.user)
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Star Harbor", year=2024, runtime_minutes=100)
        now = timezone.now()
        # 12 days this year and one a year earlier: two pages, two heatmap years.
        for i in range(12):
            WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=now - timedelta(days=i))
        WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=now - timedelta(days=400))

    def test_the_toolbar_row_has_year_and_search(self):
        html = self.client.get(reverse("history")).content.decode()
        self.assertIn('class="hist-toolbar-row', html)
        self.assertIn('class="seg hist-type"', html)
        # The year menu is the heatmap's own, copied when the heatmap loads (no
        # query of its own); a pick is handed back to the heatmap's menu.
        year = re.search(r'<select data-dd="pill" data-dd-label="" class="hist-year lg:hidden"(.*?)></select>', html, re.S)
        self.assertIsNotNone(year)
        self.assertNotIn(" name=", year.group(1))  # not one of the form's filters
        self.assertIn("#heatmap-panel select[name=year]", year.group(1))
        self.assertIn("@htmx:after-settle.window=\"fill()\"", year.group(1))
        self.assertIn('aria-label="Open search"', html)
        self.assertEqual(html.count('aria-label="Search history"'), 1)  # the field only
        heat = self.client.get(reverse("stats_heatmap"), {"variant": "history"}).content.decode()
        this_year = str(timezone.now().year)
        self.assertIn(f'<option value="{int(this_year) - 1}"', heat)
        self.assertIn('name="year"', heat)
        self.assertIn('class="hist-find lg:hidden"', html)
        self.assertIn('x-ref="q"', html)
        # The toolbar sits above the heatmap on phones (a CSS order on this wrapper).
        self.assertIn('<div class="hist-stack">', html)
        self.assertIn('class="hist-stack-rest"', html)

    def test_one_year_only_has_no_year_menu(self):
        # Only this year's days (the profile is on UTC): early in January some
        # of the last 12 days are last year's.
        start = timezone.now().astimezone(dt_timezone.utc).replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        WatchEvent.objects.filter(profile=self.profile, watched_at__lt=start).delete()
        self.assertTrue(WatchEvent.objects.filter(profile=self.profile).exists())
        heat = self.client.get(reverse("stats_heatmap"), {"variant": "history"}).content.decode()
        self.assertNotIn('name="year"', heat)  # nothing to copy...
        css = read("static/src/app.css")
        self.assertIn(".hist-toolbar .dd:has(.hist-year):not(:has(option + option)) { display: none; }", css)  # ...so it hides

    def test_history_asks_nothing_more_than_before(self):
        # The page's own watch-event queries: the 3 of HistoryPaginatesByDateTests.
        from django.core.cache import cache

        cache.clear()
        self.client.get(reverse("history"))
        Profile.objects.update(badges_stale=False, badge_level_seen=1, badges_checked_at=timezone.now())
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(reverse("history"))
        self.assertEqual(len([q for q in ctx.captured_queries if "tracker_watchevent" in q["sql"]]), 3)

    def test_load_more_adds_the_next_days(self):
        html = self.client.get(reverse("history")).content.decode()
        more = re.search(r'<div id="hist-load" class="hist-load" data-page="1">(.*?)</div>', html, re.S)
        self.assertIsNotNone(more)
        self.assertIn("Load more", more.group(1))
        self.assertIn('hx-target="#hist-days"', more.group(1))
        self.assertIn('hx-swap="beforeend"', more.group(1))
        self.assertIn('hx-select-oob="#hist-load"', more.group(1))
        url = re.search(r'hx-get="([^"]+)"', more.group(1)).group(1).replace("&amp;", "&")
        self.assertIn("page=2", url)
        # The page numbers are still there for computers.
        self.assertIn("hist-pager", html)
        page2 = self.client.get(reverse("history") + url, HTTP_HX_REQUEST="true", HTTP_HX_TARGET="hist-days").content.decode()
        self.assertIn('id="hist-days"', page2)
        last = re.search(r'<div id="hist-load" class="hist-load" data-page="2">(.*?)</div>', page2, re.S)
        self.assertIsNotNone(last)
        self.assertNotIn("Load more", last.group(1))  # the last part: no button


class ListsPhoneTests(TestCase):
    """Lists on phones: your Watchlist with its posters on top, then a small
    row for every other list. The computer grid is unchanged."""

    def setUp(self):
        from .models import WatchList, WatchListItem

        self.user = User.objects.create_user("lists218", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Aljaz", timezone="UTC")
        self.client.force_login(self.user)
        self.wl = WatchList.objects.filter(profile=self.profile, is_watchlist=True).first() or \
            WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        self.night = WatchList.objects.create(profile=self.profile, name="Movie night", is_shared=True)
        self.quiet = WatchList.objects.create(profile=self.profile, name="Slow burns")
        for i in range(5):
            t = Title.objects.create(media_type=MediaType.MOVIE, name=f"Film {i}", year=2020 + i, poster_url=f"/p{i}.jpg")
            WatchListItem.objects.create(watchlist=self.wl, title=t)
            WatchListItem.objects.create(watchlist=self.night, title=t)

    def test_watchlist_card_then_rows(self):
        html = self.client.get(reverse("lists")).content.decode()
        phone = html[html.index('<div class="lst-phone">'):]
        wl = re.search(r'<a href="[^"]+" class="lst-wl".*?</a>', phone, re.S).group(0)
        self.assertIn("Watchlist", wl)
        self.assertIn("5 titles", wl)
        self.assertEqual(wl.count("<img "), 4)
        rows = re.findall(r'<a href="[^"]+" class="lst-row".*?</a>', phone, re.S)
        self.assertEqual(len(rows), 2)  # every list but the Watchlist
        by_name = {("Movie night" if "Movie night" in r else "Slow burns"): r for r in rows}
        self.assertEqual(by_name["Movie night"].count("<img "), 3)
        self.assertIn("5 titles", by_name["Movie night"])
        self.assertIn('aria-label="Shared"', by_name["Movie night"])
        self.assertIn("0 titles", by_name["Slow burns"])
        self.assertIn('aria-label="Private"', by_name["Slow burns"])
        self.assertIn(f'data-lst-row="{self.night.pk}"', by_name["Movie night"])
        # The computer grid is still all three cards, and the "Whose lists"
        # buttons become a dropdown on phones.
        self.assertEqual(html.count('class="lst-cell"'), 3)
        self.assertIn('class="seg lst-who"', html)
        self.assertIn(".lst-who", read("static/js/phone-rows.js"))

    def test_phone_parts_are_hidden_on_computers(self):
        css = read("static/src/app.css")
        block = css[css.index("0.218.0, phones (phone-prompt.md version 3)"):]
        self.assertIn(".lst-phone { display: none; }", block.split("@media (max-width: 63.99rem)")[0])
        phone = block.split("@media (max-width: 63.99rem)")[1]
        self.assertIn(".lst-grid { display: none; }", phone)
        self.assertIn(".bdg-side > .row-dd", phone)


class ListFeatureMenuTests(TestCase):
    """The owner's "Feature on Dashboard" is off the phones' Lists rows, so the
    list's own menu has it too: same rule as the Lists cards (the server owner,
    a shared list), and it comes back to the list."""

    def setUp(self):
        from .models import WatchList

        self.owner = Profile.objects.create(user=User.objects.create_superuser("own218", password="pw-for-tests-only"), display_name="Owner")
        self.member = Profile.objects.create(user=User.objects.create_user("mem218", password="pw-for-tests-only"), display_name="Maja")
        self.shared = WatchList.objects.create(profile=self.member, name="Movie night", is_shared=True)
        self.private = WatchList.objects.create(profile=self.owner, name="Mine only")

    def test_the_owner_has_it_in_a_shared_lists_menu_and_comes_back(self):
        self.client.force_login(self.owner.user)
        url = reverse("list_detail", args=[self.shared.pk])
        html = self.client.get(url).content.decode()
        self.assertIn('aria-label="More list actions"', html)  # someone else's list: the menu shows for this
        self.assertIn(f'action="{reverse("toggle_list_featured", args=[self.shared.pk])}"', html)
        self.assertIn("Feature on Dashboard", html)
        self.assertNotIn("Delete list", html)  # not theirs to delete
        resp = self.client.post(reverse("toggle_list_featured", args=[self.shared.pk]), {"next": url})
        self.assertRedirects(resp, url, fetch_redirect_response=False)
        self.shared.refresh_from_db()
        self.assertTrue(self.shared.is_featured)
        self.assertIn("Remove from Dashboard", self.client.get(url).content.decode())
        # From the Lists cards (no next) it still goes to Lists; never off this site.
        self.assertRedirects(self.client.post(reverse("toggle_list_featured", args=[self.shared.pk])), reverse("lists"), fetch_redirect_response=False)
        resp = self.client.post(reverse("toggle_list_featured", args=[self.shared.pk]), {"next": "https://example.com/"})
        self.assertRedirects(resp, reverse("lists"), fetch_redirect_response=False)

    def test_not_on_a_private_list_and_not_for_others(self):
        self.client.force_login(self.owner.user)
        html = self.client.get(reverse("list_detail", args=[self.private.pk])).content.decode()
        self.assertNotIn("Feature on Dashboard", html)
        self.assertIn("Delete list", html)
        self.client.force_login(self.member.user)
        html = self.client.get(reverse("list_detail", args=[self.shared.pk])).content.decode()
        self.assertNotIn("Feature on Dashboard", html)
        self.assertIn("Delete list", html)
