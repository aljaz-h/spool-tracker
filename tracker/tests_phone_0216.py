"""0.216.0 (phone-prompt.md version 1): menus, the bottom bar and the shared
parts on phones. The behaviour of the sheets themselves (edges, swipe, back,
focus, every menu on every page) is checked in a real browser in
tests_browser.py (PhoneSheetBrowserTests); these are the server side and the
markup that decides it."""

import re
from datetime import timedelta

from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import MediaType, Profile, Title, WatchEvent, WatchList, WatchListItem

STATIC = django_settings.BASE_DIR / "static"


def read(path):
    return (STATIC / path).read_text(encoding="utf-8")


class PhoneBase(TestCase):
    def setUp(self):
        self.me = Profile.objects.create(user=User.objects.create_user("me0216", password="pw-for-tests-only"), display_name="Aljaz")
        self.client.login(username="me0216", password="pw-for-tests-only")

    def friend(self, name, **extra):
        return Profile.objects.create(user=User.objects.create_user(name.lower(), password="pw-for-tests-only"), display_name=name, **extra)

    def page(self, name="dashboard", *args):
        return self.client.get(reverse(name, args=args)).content.decode()


class HouseholdSheetTests(PhoneBase):
    def setUp(self):
        super().setUp()
        self.movie = Title.objects.create(media_type=MediaType.MOVIE, name="Dahlia", year=2026)

    def rows(self):
        resp = self.client.get(reverse("household_sheet"))
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_everyone_else_with_what_they_did_last_and_their_level(self):
        maja = self.friend("Maja")
        WatchEvent.objects.create(profile=maja, title=self.movie, watched_at=timezone.now() - timedelta(minutes=18), user_rating=9)
        html = self.rows()
        self.assertIn("Maja", html)
        self.assertIn("Rated Dahlia 9, 18 minutes ago", html)
        self.assertIn("Level 1", html)
        self.assertNotIn("Aljaz", html)  # you are in the You sheet, not here

    def test_watched_and_added_to_a_list(self):
        nik = self.friend("Nik")
        eva = self.friend("Eva")
        WatchEvent.objects.create(profile=nik, title=self.movie, watched_at=timezone.now() - timedelta(hours=3))
        lst = WatchList.objects.create(profile=eva, name="Movie night", is_shared=True)
        WatchListItem.objects.create(watchlist=lst, title=self.movie)
        html = self.rows()
        self.assertIn("Watched Dahlia, 3 hours ago", html)
        self.assertIn("Added Dahlia to Movie night", html)

    def test_watching_now_comes_first(self):
        nik = self.friend("Nik")
        WatchEvent.objects.create(profile=nik, title=self.movie, watched_at=timezone.now() - timedelta(days=2))
        Profile.objects.filter(pk=nik.pk).update(watching_title=self.movie, is_watching=True, watching_changed_at=timezone.now())
        html = self.rows()
        self.assertIn("Watching Dahlia now", html)
        self.assertNotIn("Watched Dahlia", html)

    def test_someone_who_doesnt_share_their_activity_shows_none_of_it(self):
        maja = self.friend("Maja", share_activity=False)
        WatchEvent.objects.create(profile=maja, title=self.movie, watched_at=timezone.now(), user_rating=9)
        html = self.rows()
        self.assertIn("Maja", html)
        self.assertNotIn("Dahlia", html)

    def test_no_level_for_someone_who_turned_badges_off(self):
        self.friend("Maja", show_badges=False)
        self.assertNotIn("Level ", self.rows())

    def test_a_household_of_one(self):
        self.assertIn("No one else is in the household yet.", self.rows())
        html = self.page()
        self.assertNotIn('id="household-sheet-rows"', html)
        self.assertNotIn('aria-label="Household"', html)

    def test_loaded_only_when_the_sheet_opens(self):
        self.friend("Maja")
        html = self.page()
        self.assertIn(f'hx-get="{reverse("household_sheet")}" hx-trigger="spool:household-open from:window"', html)
        self.assertIn('data-sheet-close="householdOpen = false"', html)

    def test_signed_out(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("household_sheet")).status_code, 302)


class BottomBarTests(PhoneBase):
    def bar(self, html):
        return re.search(r'<nav\s+aria-label="Primary"\s+hx-boost="true" data-prefetch\s+class="dock-bar.*?</nav>', html, re.S).group(0)

    def lit(self, html):
        return re.findall(r'class="dock-tab is-active"[^>]*>.*?<span>(\w+)</span>', self.bar(html), re.S)

    def test_home_browse_search_household_you(self):
        self.friend("Maja")
        bar = self.bar(self.page())
        labels = re.findall(r"<span>(\w+)</span>", bar)
        self.assertEqual(labels, ["Home", "Browse", "Search", "Household", "You"])
        self.assertNotIn("Alerts", bar)

    def test_exactly_one_item_lit_per_page(self):
        self.friend("Maja")
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Dahlia", year=2026)
        for name, args, want in (("dashboard", (), "Home"), ("lists", (), "You"), ("stats", (), "You"),
                                 ("history", (), "You"), ("title_detail", (movie.pk,), "Browse"),
                                 ("activity", (), "Household"), ("search", (), "Search")):
            with self.subTest(page=name):
                self.assertEqual(self.lit(self.page(name, *args)), [want])

    def test_an_open_sheet_or_search_lights_only_itself(self):
        self.friend("Maja")
        bar = self.bar(self.page("lists"))
        both = "(mobileSearchOpen || householdOpen || bottomSheetOpen)"
        self.assertEqual(bar.count(both), 5)
        # Object syntax: Alpine then also takes off the is-active the server put there.
        self.assertIn(f":class=\"{{ 'is-active': ({both} ? householdOpen : false) }}\"", bar)
        self.assertIn(f":class=\"{{ 'is-active': ({both} ? bottomSheetOpen : true) }}\"", bar)
        css = read("src/app.css")
        self.assertIn('.dock-tab[aria-current="page"]:not(.is-active) { background: transparent;', css)

    def test_the_bell_moved_to_the_top_right(self):
        self.friend("Maja")
        html = self.page()
        bell = re.search(r'<a href="%s" hx-boost="true" class="nav-icon lg:hidden"[^>]*>' % reverse("notifications_list"), html)
        self.assertIsNotNone(bell)
        # The household button in the top bar is for computers only now.
        self.assertIn('<div class="relative max-lg:hidden" @click.outside="open = false"', html)
        self.assertEqual(html.count('id="notifications-badge"'), 1)

    def test_the_bar_is_more_solid(self):
        css = read("src/app.css")
        self.assertIn(".dock-bar { background: rgb(var(--surface-rgb) / 0.97); }", css)


class YouSheetTests(PhoneBase):
    def sheet(self):
        html = self.page()
        return re.search(r'data-sheet-close="bottomSheetOpen = false".*?</div>\s*$', html, re.S | re.M).group(0)

    def test_profile_level_six_buttons_settings_sign_out(self):
        self.friend("Maja")
        html = self.page()
        start = html.index('data-sheet-close="bottomSheetOpen = false"')
        sheet = html[start:html.index("</nav>", html.index('aria-label="Account"', start))]
        self.assertIn("Aljaz", sheet)
        self.assertIn("Level 1,", sheet)
        tiles = re.findall(r'class="you-tile">.*?<span>(\w+)</span>', sheet, re.S)
        self.assertEqual(tiles, ["Calendar", "Lists", "History", "Stats", "Badges", "Wrapped"])
        self.assertIn("Settings", sheet)
        self.assertIn("Sign out", sheet)
        self.assertNotIn("Household", sheet)

    def test_my_schedule_is_still_reachable_from_calendar(self):
        self.assertIn("My schedule", self.page("calendar"))


class SearchScreenTests(PhoneBase):
    def test_more_titles_on_phones_not_in_your_library_on_computers(self):
        tpl = (django_settings.BASE_DIR / "tracker" / "templates" / "tracker" / "partials" / "search_quick_results.html").read_text(encoding="utf-8")
        self.assertIn('<span class="max-lg:hidden">Not in your library</span><span class="lg:hidden">More titles</span>', tpl)

    def test_its_own_screen_that_back_and_escape_close(self):
        html = self.page()
        self.assertIn('data-sheet="screen" data-sheet-close="escape({ preventDefault() {} })"', html)
        self.assertIn('@spool:search-hide.window="hide()"', html)
        self.assertIn("window.dispatchEvent(new CustomEvent('spool:search-state', { detail: { open: true } }));", html)

    def test_why_star_showed_nothing(self):
        # The old phone bar under the header was a plain GET form: nothing
        # was asked for while typing. The phone now uses the search screen,
        # whose box asks views.search_quick 300 ms after the last key.
        html = self.page()
        self.assertNotIn("mobileSearchInput", html)
        self.assertIn('@input.debounce.300ms="load()"', html)


class SharedPartsTests(PhoneBase):
    def test_one_phone_width_for_every_sheet(self):
        self.assertIn("matchMedia('(max-width: 63.99rem)')", read("js/sheets.js"))
        self.assertIn("matchMedia('(max-width: 63.99rem)')", read("js/ui-controls.js"))
        self.assertIn("matchMedia('(max-width: 63.99rem)')", read("js/phone-rows.js"))
        self.assertNotIn("47.99rem)')", read("js/ui-controls.js"))
        css = read("src/app.css")
        self.assertIn("@media (max-width: 63.99rem) {\n  #profile_popup_modal.modal {", css.replace("\r\n", "\n"))

    def test_menus_are_not_placed_beside_their_button_on_phones(self):
        html = self.page()
        body = html.split("window.positionPopover = (button, panel, width, preferAbove = false, align = 'left') => {", 1)[1]
        self.assertLess(body.index("if (window.spoolSheets && window.spoolSheets.phone()) return;"), body.index("const margin = 8;"))

    def test_scripts_are_on_every_page(self):
        html = self.page()
        self.assertIn("js/sheets.", html)
        self.assertIn("js/phone-rows.", html)

    def test_sheet_limits(self):
        css = read("src/app.css")
        self.assertIn("max-height: min(85dvh, calc(var(--sheet-vh, 100dvh) - 1rem)) !important;", css)
        self.assertIn("padding: 0 0.75rem calc(1rem + env(safe-area-inset-bottom)) !important;", css)

    def test_fade_stops(self):
        css = read("src/app.css")
        self.assertIn("#000 76%, rgb(0 0 0 / 0.55) 89%, rgb(0 0 0 / 0.12) 100%", css)
        self.assertIn("rgb(0 0 0 / 0.12) 0, rgb(0 0 0 / 0.55) 11%, #000 24%", css)

    def test_ui_controls_menus_can_be_closed_by_the_sheet(self):
        self.assertEqual(read("js/ui-controls.js").count("pop._uiClose = "), 3)

    def test_the_keyboard_doesnt_close_a_menu(self):
        js = read("js/ui-controls.js")
        self.assertIn("if (current && !(PHONE.matches && sameWidth)) current.close(false);", js)

    def test_taking_a_sheet_entry_back_doesnt_move_the_page(self):
        # The browser would restore an old scroll position and close the next
        # menu, which closes on window scroll; its own setting comes back after.
        js = read("js/sheets.js")
        self.assertIn("history.scrollRestoration = 'manual';", js)
        self.assertIn("history.scrollRestoration = savedRestoration;", js)

    def test_a_dropdown_row_follows_its_chosen_item(self):
        # Alpine or a live update can change the chosen item or a count
        # without the row changing size; its own class never counts.
        js = read("js/phone-rows.js")
        self.assertIn("if (recs.some((r) => r.target !== el || r.type !== 'attributes')) schedule(el);", js)
        self.assertIn("attributeFilter: ['class', 'aria-current', 'aria-selected', 'aria-pressed']", js)
