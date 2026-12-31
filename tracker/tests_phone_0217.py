"""0.217.0 (phone-prompt.md version 2): Home, the show and movie pages and
Movies/TV/Anime on phones. The server side and the markup that decides it;
what only a browser can show (rows of three, Load more, the count, the dots,
coming back to the same place, the season sheet, the movie page's order) is
in tests_browser.py (PhoneV2BrowserTests)."""

import re
from unittest.mock import patch

from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from . import selectors
from . import tests as T
from .integrations import tmdb
from .models import Episode, MediaType, Profile, Title, WatchEvent, WatchList, WatchProgress

STATIC = django_settings.BASE_DIR / "static"
TEMPLATES = django_settings.BASE_DIR / "tracker" / "templates" / "tracker"


def read(path):
    return (STATIC / path).read_text(encoding="utf-8")


class PhoneBase(TestCase):
    def setUp(self):
        self.me = Profile.objects.create(user=User.objects.create_user("me0217p", password="pw-for-tests-only"), display_name="Aljaz")
        self.client.login(username="me0217p", password="pw-for-tests-only")


class HomeTests(PhoneBase):
    def setUp(self):
        super().setUp()
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Dahlia", year=2026)
        WatchEvent.objects.create(profile=self.me, title=movie, watched_at=timezone.now())

    def test_three_tiles_are_left_out_on_phones_and_load_only_when_seen(self):
        html = self.client.get(reverse("dashboard")).content.decode()
        for url in ("dashboard_because", "dashboard_on_this_day", "dashboard_featured_lists"):
            at = html.index(f'hx-get="{reverse(url)}"')
            tag = html[html.rindex("<div", 0, at):at]
            self.assertIn("dash-desk-only", tag, url)
            self.assertIn("intersect once", html[at:at + 200], url)
        css = read("src/app.css")
        self.assertIn(".dash-desk-only { display: none !important; }", css)
        # Featured lists is no longer in the page itself.
        self.assertNotIn('id="dash-featured-lists"', html)

    def test_featured_lists_tile_on_its_own(self):
        WatchList.objects.create(profile=self.me, name="Sunday picks", is_shared=True, is_featured=True)
        html = self.client.get(reverse("dashboard_featured_lists")).content.decode()
        self.assertIn('id="dash-featured-lists"', html)
        self.assertIn("Sunday picks", html)
        WatchList.objects.update(is_featured=False)
        self.assertEqual(self.client.get(reverse("dashboard_featured_lists")).content.decode().strip(), "")

    def test_continue_watching_has_the_hero_show_only_for_phones(self):
        shows = [Title.objects.create(media_type=MediaType.TV, name=f"Show {i}", year=2024) for i in range(3)]
        for t in shows:
            WatchProgress.objects.create(profile=self.me, title=t, status=WatchProgress.Status.WATCHING)
        items = selectors.continue_watching(self.me, limit=None)
        hero = {"item": items[0], "title": items[0]["title"], "art": None}
        request = RequestFactory().get("/")
        request.user = self.me.user
        html = render_to_string("tracker/partials/dashboard_top.html", {
            "heroes": [hero], "hero": hero, "continue_watching": items, "row_items": items[1:], "profile": self.me,
        }, request=request)
        first = items[0]["title"].pk
        card = html[html.index(f'id="watch-progress-card-{first}"') - 300:html.index(f'id="watch-progress-card-{first}"')]
        self.assertIn("cw-hero-first cw-in-hero", card)
        self.assertIn(f'data-title="{first}"', html)
        self.assertIn('x-effect="i; mark()"', html)
        css = read("src/app.css")
        self.assertIn(".dash-continue > .cw-hero-first { display: none; }", css)  # computers: as before
        self.assertIn(".dash-continue > .cw-in-hero { display: none; }", css)


class ShowPageTests(TestCase):
    # The episode browser's own set-up (tests.TitleEpisodeBrowserTests): three seasons of "Silo".
    setUp = T.TitleEpisodeBrowserTests.setUp
    _details = T.TitleEpisodeBrowserTests._details
    _tv_details = T.TitleEpisodeBrowserTests._tv_details

    def panel(self, season=2):
        season_data = {"episodes": [{"episode_number": e, "name": f"Episode {e} with a long whole name", "still_url": None,
                                     "air_date": "2024-01-01", "vote_average": 7.5, "runtime": 50, "overview": f"Overview {e}."}
                                    for e in range(1, 15)]}
        with patch("tracker.integrations.tmdb.get_full_details", return_value=self._details()), \
             patch("tracker.integrations.tmdb.get_season_details", return_value=season_data):
            resp = self.client.get(reverse("title_episodes", args=[self.title.pk]), {"season": season})
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_seasons_are_a_dropdown_with_poster_name_and_progress(self):
        html = self.panel()
        self.assertIn('class="row-dd season-dd-btn"', html)
        self.assertIn('data-sheet', html)
        self.assertEqual(html.count('class="season-opt"'), 3)
        opt = html.index('season-opt-name">Season 2</span>')
        self.assertIn('aria-pressed="true"', html[html.rindex('class="season-opt"', 0, opt) - 80:opt])
        self.assertNotIn('aria-pressed="true"', html[html.index('season-opt-name">Season 1</span>') - 900:html.index('season-opt-name">Season 1</span>')])
        self.assertIn("0 of 14 watched", html)
        self.assertIn('data-season-short>0 of 14 watched', html)
        css = read("src/app.css")
        self.assertIn(".season-tiles, .season-arrows { display: none !important; }", css)
        self.assertIn(".season-dd, .season-dd-count { display: none; }", css)  # never on computers

    def test_an_episode_without_its_description_and_every_episode_loaded(self):
        html = self.panel()
        source = (TEMPLATES / "partials" / "title_episodes.html").read_text(encoding="utf-8")
        self.assertIn('<p class="ep-row-desc ep-row-overview{% if not ep.watched %} spoiler-text{% endif %}">{{ ep.overview }}</p>', source)
        self.assertEqual(html.count('class="episode-card ep-row"'), 14)
        self.assertIn("matchMedia('(max-width: 63.99rem)').matches) this.all = true;", html)
        self.assertIn(".ep-row-overview, .ep-meta-score { display: none !important; }", read("src/app.css"))
        self.assertIn("[data-season-short]", read("js/actions.js"))


class MoviePageTests(PhoneBase):
    def test_movie_body_can_be_put_in_order_on_phones(self):
        source = (TEMPLATES / "title_detail.html").read_text(encoding="utf-8")
        self.assertIn('<div class="tl-body{% if details.media_type == "movie" %} tl-body-movie{% endif %}">', source)
        self.assertIn('class="tl-stack tl-ov"', source)
        css = read("src/app.css")
        self.assertIn(".tl-body-movie #tl-rate-tile { order: 1; }", css)
        self.assertIn(".tl-body-movie #tl-providers > section { order: 2; }", css)
        self.assertIn(".tl-people-rule { display: none; }", css)


class DiscoverTests(PhoneBase):
    def fake(self, total=214, pages=6):
        calls = []

        def run(*a, **k):
            calls.append(k)
            n = k.get("item_count") or 40
            return {"results": [{"tmdb_id": i, "media_type": "movie", "name": f"T{i}", "year": "2024", "vote_average": 7.5,
                                 "genre_ids": []} for i in range(1, n + 1)], "page": k.get("page", 1), "total_pages": pages,
                    "total_results": total}
        return calls, patch("tracker.integrations.tmdb.discover_by_decades", side_effect=run)

    def count(self, name="movies", total=214, **query):
        calls, p = self.fake(total)
        with p, patch("tracker.integrations.tmdb.genres", return_value=[]):
            resp = self.client.get(reverse(name, args=["popular"]), {"_part": "count", "filters_submitted": "1", **query})
        return calls, resp.json()

    def test_the_filter_sheet_count(self):
        for name, total, count, label in (("movies", 214, 214, "Show 214 movies"), ("movies", 1, 1, "Show 1 movie"),
                                          ("tv", 1000, 1000, "Show 1,000 shows"), ("anime", 3, 3, "Show 3 anime"),
                                          ("movies", 0, 0, "No movies match"),
                                          # Above 1,000 the number doesn't help.
                                          ("tv", 1001, None, "Show shows"), ("movies", 20001, None, "Show movies")):
            calls, data = self.count(name, total, genre="28")
            self.assertEqual(data, {"count": count, "label": label})
            self.assertEqual(calls[0]["item_count"], 20)
            self.assertIn(28, calls[0]["genre_ids"])

    def test_no_number_without_filters(self):
        for name, label in (("movies", "Show movies"), ("tv", "Show shows"), ("anime", "Show anime")):
            calls, data = self.count(name, 214)
            self.assertEqual(data, {"count": None, "label": label})
            self.assertEqual(calls, [])  # TMDB isn't asked at all
        # The sheet always sends its rating slider: at 0 to 10 it isn't a filter.
        calls, data = self.count(rating_from="0", rating_to="10", language="")
        self.assertEqual((data["label"], calls), ("Show movies", []))
        self.assertEqual(self.count(rating_from="7", rating_to="10")[1]["label"], "Show 214 movies")

    def test_no_number_while_hide_is_on(self):
        # TMDB doesn't know what was watched, so its number would be too high.
        for field in ("discover_watched_display", "discover_watchlisted_display"):
            setattr(self.me, field, Profile.DiscoverDisplay.HIDE)
            self.me.save()
            self.assertEqual(self.count(total=214, genre="28")[1], {"count": None, "label": "Show movies"})
            self.assertEqual(self.count(total=0, genre="28")[1], {"count": 0, "label": "No movies match"})
            setattr(self.me, field, Profile.DiscoverDisplay.SHOW)
            self.me.save()
        self.assertEqual(self.count(total=214, genre="28")[1]["label"], "Show 214 movies")

    def test_the_sheet_leaves_the_number_out_while_hide_is_picked(self):
        html = self.client.get(reverse("movies", args=["popular"])).content.decode()
        self.assertIn("input[name=discover_watched_display][value=hide]:checked, input[name=discover_watchlisted_display][value=hide]:checked", html)
        self.assertIn("/^discover_(watched|watchlisted)_display$/.test(e.target.name || '')) count();", html)

    def test_an_untouched_rating_slider_is_no_filter(self):
        # The Filters form always sends the slider; at 0 to 10 it filters nothing:
        # not in the Filters button's number, no "Rating 0-10" chip, not in the phones' count.
        def page(**query):
            calls, p = self.fake()
            with p, patch("tracker.integrations.tmdb.genres", return_value=[]):
                return self.client.get(reverse("movies", args=["popular"]), {"filters_submitted": "1", **query})
        untouched = page(rating_from="0", rating_to="10")
        self.assertEqual(untouched.context["active_filter_count"], 0)
        self.assertFalse(untouched.context["rating_set"])
        self.assertNotContains(untouched, "Rating 0\u201310")
        moved = page(rating_from="7", rating_to="10")
        self.assertEqual(moved.context["active_filter_count"], 1)
        self.assertContains(moved, "Rating 7\u201310")
        self.assertEqual(page(rating_from="0", rating_to="8").context["active_filter_count"], 1)

    def test_load_more_instead_of_pages(self):
        calls, p = self.fake()
        with p, patch("tracker.integrations.tmdb.genres", return_value=[]):
            html = self.client.get(reverse("movies", args=["popular"]), {"_part": "grid", "language": "fr"}).content.decode()
        self.assertIn('id="discover-more" class="discover-more" data-page="1"', html)
        self.assertIn('hx-get="?language=fr&amp;page=2"', html)
        self.assertIn("hx-headers='{\"X-Spool-Grid\": \"1\"}'", html)
        self.assertIn('hx-select="#discover-grid > *" hx-select-oob="#discover-more"', html)
        self.assertIn("discover-pages", html)  # the pages stay for computers
        self.assertNotIn("_part", html)

    def test_load_more_asks_for_the_grid_alone(self):
        calls, p = self.fake()
        with p, patch("tracker.integrations.tmdb.genres", return_value=[]):
            resp = self.client.get(reverse("movies", args=["popular"]), {"page": "2"}, HTTP_X_SPOOL_GRID="1")
        self.assertTemplateUsed(resp, "tracker/partials/discover_grid.html")
        self.assertTemplateNotUsed(resp, "tracker/discover.html")
        self.assertEqual(calls[0]["page"], 2)
        self.assertContains(resp, 'data-page="2"')

    def test_the_last_page_has_no_load_more(self):
        calls, p = self.fake(pages=1)
        with p, patch("tracker.integrations.tmdb.genres", return_value=[]):
            html = self.client.get(reverse("movies", args=["popular"]), {"_part": "grid"}).content.decode()
        self.assertIn('id="discover-more"', html)
        self.assertNotIn(">Load more<", html)

    def test_coming_back_loads_every_page_at_once(self):
        calls, p = self.fake(total=1000)
        with p, patch("tracker.integrations.tmdb.genres", return_value=[]):
            html = self.client.get(reverse("movies", args=["popular"]), {"_part": "grid", "upto": "3"}).content.decode()
        self.assertEqual((calls[0]["page"], calls[0]["item_count"]), (1, 120))
        self.assertIn('data-page="3"', html)
        self.assertIn("page=4", html)
        self.assertEqual(html.count('class="discover-tile media-card'), 120)
        # Never more than 10 pages, and only from the first page.
        calls, p = self.fake(total=1000)
        with p, patch("tracker.integrations.tmdb.genres", return_value=[]):
            self.client.get(reverse("movies", args=["popular"]), {"_part": "grid", "upto": "50"})
        self.assertEqual(calls[0]["item_count"], 400)
        calls, p = self.fake(total=1000)
        with p, patch("tracker.integrations.tmdb.genres", return_value=[]):
            self.client.get(reverse("movies", args=["popular"]), {"_part": "grid", "upto": "3", "page": "2"})
        self.assertEqual((calls[0]["page"], calls[0]["item_count"]), (2, 40))

    def test_under_a_poster_the_year_and_the_score(self):
        calls, p = self.fake()
        with p, patch("tracker.integrations.tmdb.genres", return_value=[]):
            html = self.client.get(reverse("movies", args=["popular"]), {"_part": "grid"}).content.decode()
        self.assertIn('<span class="media-sub tile-phone-meta"><span>2024</span><span title="TMDB score">&#9733; 7.5</span></span><span class="media-sub">', html)
        css = read("src/app.css")
        self.assertIn(".tile-phone-meta + .media-sub { display: none !important; }", css)
        self.assertIn(".dh-dots, .tile-phone-meta, .discover-more { display: none !important; }", css)

    def test_one_row_of_buttons_and_sort_in_the_sheet(self):
        with patch("tracker.integrations.tmdb.genres", return_value=[]):
            html = self.client.get(reverse("movies", args=["popular"])).content.decode()
        start = html.index('class="discover-toolbar-start"')
        self.assertLess(start, html.index('discover-type'))
        self.assertLess(html.index('discover-type'), html.index('class="discover-title"'))
        self.assertIn('x-ref="phoneSort"', html)
        self.assertIn('@formdata="pickSort($event.formData)"', html)
        self.assertIn("Show movies</span>", html)
        js = read("js/phone-rows.js")
        # Always a dropdown (0.218.0 added History's, Lists' and Badges' rows to the list).
        always = re.search(r"const ALWAYS_DD = '([^']+)';", js).group(1).split(", ")
        self.assertIn(".discover-type", always)
        self.assertIn(".discover-tabs", always)
        self.assertIn(":scope > .contents > button", js)  # the title page's later tabs count for More
        base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
        self.assertIn('=== "list" && !matchMedia("(max-width: 63.99rem)").matches', base)  # always the grid on phones

    def test_hero_dots(self):
        hero = [{"tmdb_id": i, "media_type": "movie", "name": f"Hero {i}", "year": "2026", "backdrop_url": f"https://image.tmdb.org/t/p/w1280/b{i}.jpg",
                 "poster_url": f"https://image.tmdb.org/t/p/w500/p{i}.jpg", "vote_average": 7.0, "genre_ids": []} for i in range(1, 6)]
        with patch("tracker.views._discover_hero", return_value=hero), patch("tracker.integrations.tmdb.genres", return_value=[]):
            html = self.client.get(reverse("movies", args=["trending"]), {"_part": "hero"}).content.decode()
        self.assertEqual(html.count('class="dh-dot"'), 5)
        self.assertIn('@click="go(2, true)"', html)


class TmdbTotalsTests(TestCase):
    def test_discover_reports_the_total(self):
        page = {"results": [{"id": i, "title": f"M{i}"} for i in range(20)], "total_pages": 11, "total_results": 214}
        with patch("tracker.integrations.tmdb._list_request", return_value=page), patch("tracker.integrations.tmdb._api_key", return_value="k"):
            self.assertEqual(tmdb.discover("movie", page=1, item_count=40, api_key="k")["total_results"], 214)
            self.assertEqual(tmdb.discover("movie", page=1, api_key="k")["total_results"], 214)
            both = tmdb.discover_by_decades("movie", page=1, decades=[1990, 2000], item_count=40)
        self.assertEqual(both["total_results"], 428)
