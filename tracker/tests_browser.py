"""Real-browser checks (Chromium through Playwright, against Django's live
server and the built static/dist/app.css) for layout that only a browser can
measure. 0.207.1: the header over hero pages vs plain pages (it used to stay
fixed on plain pages after a boosted move, because hx-boost keeps <body>'s
attributes), and the stats bar charts' geometry.

Skipped, with the reason, only when Playwright, its Chromium or the built CSS
is missing (`npm run build:css`, `playwright install chromium`)."""
import os
import re
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.servers.basehttp import ThreadedWSGIServer
from django.test import override_settings
from django.test.testcases import LiveServerThread
from django.utils import timezone

from .models import Episode, MediaType, Profile, Title, TitleFanartCache, WatchEvent, WatchList, WatchListItem, WatchProgress

CSS = Path(settings.BASE_DIR) / "static" / "dist" / "app.css"


class _OneViewAtATime(ThreadedWSGIServer):
    # The tests' SQLite database lives in memory, on one connection the live
    # server's threads share; Home's lazy tiles asking at once locked it up.
    # Connections still get their own thread (the browser keeps them open),
    # but only one request runs the app at a time. A real server has a
    # database connection per request.
    def set_app(self, application):
        lock = threading.Lock()

        def one_at_a_time(environ, start_response):
            with lock:
                return application(environ, start_response)

        super().set_app(one_at_a_time)


class _LiveServer(LiveServerThread):
    server_class = _OneViewAtATime


def _skip_reason():
    if not CSS.exists():
        return "static/dist/app.css is not built (npm run build:css)"
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "playwright is not installed"
    try:
        with sync_playwright() as p:
            p.chromium.launch(args=["--no-sandbox"]).close()
    except Exception as exc:  # noqa: BLE001 - any launch failure means no browser here
        return f"Chromium is not available: {exc}"
    return None


# The live server serves static files straight from static/dist (finders),
# so {% static %} must name the plain file, not a manifest-hashed copy.
@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class _BrowserCase(StaticLiveServerTestCase):
    """Chromium for the whole class, and a signed-in page per test (self.client's session)."""

    server_thread_class = _LiveServer

    @classmethod
    def setUpClass(cls):
        reason = _skip_reason()
        if reason:
            raise unittest.SkipTest(reason)
        # Playwright's sync API keeps an event loop on this thread; Django would
        # then refuse the tests' own ORM calls. Only for this class.
        cls._async_unsafe = os.environ.get("DJANGO_ALLOW_ASYNC_UNSAFE")
        os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
        super().setUpClass()
        from playwright.sync_api import sync_playwright

        cls._pw = sync_playwright().start()
        cls.browser = cls._pw.chromium.launch(args=["--no-sandbox"])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()
        super().tearDownClass()
        if cls._async_unsafe is None:
            os.environ.pop("DJANGO_ALLOW_ASYNC_UNSAFE", None)
        else:
            os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = cls._async_unsafe

    def _page(self, width=1440, height=900, **options):
        context = self.browser.new_context(viewport={"width": width, "height": height}, **options)
        self.addCleanup(context.close)
        context.add_cookies([{
            "name": settings.SESSION_COOKIE_NAME,
            "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
            "url": self.live_server_url,
        }])
        # No real request leaves this machine (fonts, artwork): only the live
        # server answers, everything else fails at once.
        local = self.live_server_url
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(local) else route.abort())
        page = context.new_page()
        page.set_default_timeout(20000)
        css = []
        page.on("response", lambda r: css.append(r.status) if r.url.endswith("/dist/app.css") else None)
        self._css = css
        return page

    def _assert_css_loaded(self, page):
        self.assertEqual(self._css, [200], "app.css did not load")


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class BrowserLayoutTests(_BrowserCase):
    def setUp(self):
        self.user = User.objects.create_user("browser", password="pass12345")
        self.profile = Profile.objects.create(user=self.user, display_name="Browser")
        self.show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024)
        self.client.force_login(self.user)


    def _boost_to(self, page, path):
        # A real hx-boost click, the way a person moves through the app.
        page.evaluate("""p => { const a = document.createElement('a'); a.href = p; a.textContent = 'go';
            document.querySelector('#main').appendChild(a); htmx.process(a); a.click(); }""", path)
        page.wait_for_function("p => location.pathname === p && !document.querySelector('.htmx-request')", arg=path)
        page.wait_for_timeout(300)

    def _header(self, page):
        return page.evaluate("""() => { const h = document.querySelector('.app-header');
            const r = h.getBoundingClientRect(); const cs = getComputedStyle(h);
            return {position: cs.position, bottom: r.bottom, solid: h.classList.contains('is-solid'),
                    hero: !!document.querySelector('[data-hero-mark]'), bg: cs.backgroundColor}; }""")

    def _first_content_top(self, page):
        # The top of the first visible thing in the page content.
        return page.evaluate("""() => { const m = document.querySelector('#main');
            const el = [...m.querySelectorAll('h1, h2, .page > *')].find(e => e.offsetParent && e.getBoundingClientRect().height > 0);
            return (el || m).getBoundingClientRect().top + scrollY; }""")

    def test_header_floats_only_over_heroes_through_boosted_moves_and_history(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                page = self._page(width=width)
                page.goto(f"{self.live_server_url}/titles/{self.show.pk}/", wait_until="networkidle")
                self._assert_css_loaded(page)
                head = self._header(page)
                self.assertTrue(head["hero"])
                self.assertEqual(head["position"], "fixed")
                self.assertFalse(head["solid"])

                # Hero -> plain page by a boosted click: the header is back in the flow.
                self._boost_to(page, "/history/")
                head = self._header(page)
                self.assertFalse(head["hero"])
                self.assertNotEqual(head["position"], "fixed")
                self.assertGreaterEqual(self._first_content_top(page), head["bottom"] - 1)

                # Back to the hero page, then forward to the plain one again.
                page.go_back(); page.wait_for_function("() => !!document.querySelector('[data-hero-mark]')")
                page.wait_for_timeout(300)
                self.assertEqual(self._header(page)["position"], "fixed")
                page.go_forward(); page.wait_for_function("() => !document.querySelector('[data-hero-mark]')")
                page.wait_for_timeout(300)
                head = self._header(page)
                self.assertNotEqual(head["position"], "fixed")
                self.assertGreaterEqual(self._first_content_top(page), head["bottom"] - 1)

                # Plain -> hero again, then scrolled past the hero: a solid header.
                self._boost_to(page, f"/titles/{self.show.pk}/")
                self.assertEqual(self._header(page)["position"], "fixed")
                page.evaluate("() => { document.body.style.minHeight = '4000px'; window.scrollTo(0, 3000); }")
                page.wait_for_timeout(300)
                head = self._header(page)
                self.assertTrue(head["solid"])
                self.assertNotEqual(head["bg"], "rgba(0, 0, 0, 0)")
                page.evaluate("() => window.scrollTo(0, 0)"); page.wait_for_timeout(300)
                self.assertFalse(self._header(page)["solid"])

    def test_stats_bars_share_a_baseline_scale_with_their_values_and_fill_the_tile(self):
        # Plays spread over hours and days so every chart has bars of different heights.
        now = timezone.now()
        for i in range(40):
            ep, _ = Episode.objects.get_or_create(title=self.show, season=1 + i // 10, episode=1 + i % 10,
                                                  defaults={"runtime_minutes": 20 + (i * 7) % 40})
            WatchEvent.objects.create(profile=self.profile, title=self.show, episode=ep,
                                      watched_at=now - timedelta(days=i % 7, hours=(i * 5) % 24))
        for width in (1440, 390):
            with self.subTest(width=width):
                page = self._page(width=width)
                page.goto(f"{self.live_server_url}/stats/", wait_until="networkidle")
                self._assert_css_loaded(page)
                charts = page.evaluate("""() => [...document.querySelectorAll('.st-bars')].filter(o => o.offsetParent).map(o => {
                    const tile = o.closest('.dash-tile').getBoundingClientRect();
                    const rows = [...o.children].map(li => {
                        const bar = li.querySelector('.st-bar'), track = li.querySelector('.st-bar-track');
                        const val = li.querySelector('.st-bar-value'), lab = li.querySelector('.st-bar-label');
                        const b = bar.getBoundingClientRect(), t = track.getBoundingClientRect();
                        return {pct: parseFloat(bar.style.height) || 0, h: b.height, bottom: b.bottom, top: b.top,
                                trackH: t.height, trackBottom: t.bottom,
                                valBottom: val && val.textContent.trim() ? val.getBoundingClientRect().bottom : null,
                                valLines: val && val.textContent.trim() ? Math.round(val.getBoundingClientRect().height / parseFloat(getComputedStyle(val).lineHeight)) : 0,
                                labTop: lab ? lab.getBoundingClientRect().top : null};
                    });
                    return {cls: o.className, rows, olBottom: o.getBoundingClientRect().bottom, tileBottom: tile.bottom};
                })""")
                self.assertGreaterEqual(len(charts), 3)
                for chart in charts:
                    rows = chart["rows"]
                    bottoms = [r["bottom"] for r in rows]
                    # One baseline, and every bar sits on its own track's bottom.
                    self.assertLess(max(bottoms) - min(bottoms), 1.5, chart["cls"])
                    for r in rows:
                        self.assertLess(abs(r["bottom"] - r["trackBottom"]), 1.5, chart["cls"])
                    # Heights follow the values (3px floor for tiny ones).
                    for r in rows:
                        expected = max(r["trackH"] * r["pct"] / 100, 3 if r["pct"] else 0)
                        self.assertLess(abs(r["h"] - expected), 2, (chart["cls"], r))
                    # Values above their bar on one line; labels on one row below the baseline.
                    for r in rows:
                        if r["valBottom"] is not None:
                            self.assertLessEqual(r["valBottom"], r["top"] + 1, chart["cls"])
                            self.assertEqual(r["valLines"], 1, (chart["cls"], r))
                    tops = [r["labTop"] for r in rows if r["labTop"] is not None]
                    if tops:
                        self.assertLess(max(tops) - min(tops), 1.5, chart["cls"])
                        self.assertGreaterEqual(min(tops), max(bottoms) - 1, chart["cls"])
                    # The chart fills its tile: no empty band under it.
                    self.assertLess(chart["tileBottom"] - chart["olBottom"], 48, chart["cls"])

    def _home(self, page):
        # Some history, so this is the full Home, not the new-profile one.
        page.goto(f"{self.live_server_url}/", wait_until="networkidle")
        self._assert_css_loaded(page)
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(800)
        page.wait_for_function("() => !document.querySelector('.dash-grid [hx-get][hx-trigger]') || !document.querySelector('.htmx-request')")

    def test_home_rows_are_always_a_narrow_tile_and_a_wide_one(self):
        # 0.208.0, mockup 01. Every combination of tiles that can be there or
        # not, in Home's order, through the page's own packing script.
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Old Movie", year=2001)
        WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=timezone.now() - timedelta(days=400))
        page = self._page(width=1440)
        self._home(page)
        bad = page.evaluate("""() => {
            const tiles = [['tonight','dash-narrow'],['watchlist','dash-wide'],['trending','dash-wide'],['upnext','dash-narrow'],
              ['month','dash-narrow'],['because','dash-wide'],['rechome','dash-wide'],['athome','dash-narrow'],
              ['start','dash-wide'],['recent','dash-wide'],['onthisday','dash-narrow'],['featured','']];
            const problems = [];
            for (let mask = 0; mask < (1 << tiles.length); mask++) {
              const grid = document.createElement('div'); grid.className = 'dash-grid';
              tiles.forEach(([name, cls], i) => { if (mask & (1 << i)) { const t = document.createElement('section');
                t.className = ("dash-tile " + cls).trim(); t.dataset.name = name; if (name === "rechome") t.dataset.dashPair = "keep"; if (name === "athome") t.dataset.dashPair = "keep"; if (name === "athome") t.dataset.dashSide = "end"; if (name === "onthisday") t.dataset.dashSide = "start"; t.textContent = name; grid.appendChild(t); } });
              document.querySelector('#main').appendChild(grid);
              window.spoolPackDash(grid);
              const rows = {};
              for (const t of grid.children) { const r = +t.style.getPropertyValue('--dr');
                (rows[r] = rows[r] || []).push({name: t.dataset.name, c: +t.style.getPropertyValue('--dc'), s: +t.style.getPropertyValue('--ds'),
                  narrow: t.classList.contains('dash-narrow')}); }
              for (const row of Object.values(rows)) row.sort((x, y) => x.c - y.c);
              const names = [...grid.children].map(t => t.dataset.name);
              for (const [r, row] of Object.entries(rows)) {
                const total = row.reduce((a, t) => a + t.s, 0);
                const ok = total === 4 && (row.length === 1 || (row.length === 2 && row[0].narrow !== row[1].narrow
                  && row[0].c === 1 && row[1].c === 1 + row[0].s && row.every(t => t.s === (t.narrow ? 1 : 3))));
                if (!ok) problems.push([names.join(','), r, JSON.stringify(row)]);
              }
              // Two tiles of different sizes are never alone on rows one after the other.
              const order = Object.keys(rows).map(Number).sort((x, y) => x - y).map(r => rows[r]);
              for (let k = 1; k < order.length; k++) {
                const p = order[k - 1], q = order[k];
                if (p.length === 1 && q.length === 1 && p[0].name !== 'featured' && q[0].name !== 'featured'
                    && p[0].narrow !== q[0].narrow) problems.push([names.join(','), 'wasted', p[0].name, q[0].name]);
              }
              // Without household recommendations, At home sits on the right with Start watching on its left.
              const a = rows[+[...grid.children].find(t => t.dataset.name === 'athome')?.style.getPropertyValue('--dr')];
              if (names.includes('athome') && names.includes('start') && !names.includes('rechome')
                  && !(a && a.length === 2 && a[0].name === 'start' && a[1].name === 'athome')) problems.push([names.join(','), 'athome']);
              // On this day sits on the left of whatever it pairs with.
              const o = rows[+[...grid.children].find(t => t.dataset.name === 'onthisday')?.style.getPropertyValue('--dr')];
              if (o && o.length === 2 && o[0].name !== 'onthisday') problems.push([names.join(','), 'onthisday']);
              if (names.includes('athome') && names.includes('rechome')
                  && !(a && a.length === 2 && a[0].name === 'rechome' && a[1].name === 'athome')) problems.push([names.join(','), 'rechome']);
              grid.remove();
            }
            return problems.slice(0, 5);
        }""")
        self.assertEqual(bad, [])
        # The real page: every row is full width.
        rows = page.evaluate("""() => { const g = document.querySelector('.dash-grid').getBoundingClientRect();
            const rows = {}; for (const t of document.querySelectorAll('.dash-grid > .dash-tile')) { const r = t.getBoundingClientRect();
              if (!r.height) continue; (rows[Math.round(r.top)] = rows[Math.round(r.top)] || []).push([r.left - g.left, r.right - g.left]); }
            return {width: g.width, rows: Object.values(rows)}; }""")
        for row in rows["rows"]:
            self.assertLess(abs(min(x[0] for x in row)), 1.5, row)
            self.assertLess(abs(max(x[1] for x in row) - rows["width"]), 1.5, row)

    def test_this_months_bars_follow_the_hours(self):
        # 0.208.0: 15.0h, 10.5h and 10.2h used to be the same height.
        now = timezone.localtime()
        for i, (days_ago, count) in enumerate(((0, 3), (7, 1), (14, 2))):
            if now.day - days_ago < 1:
                continue
            for n in range(count):
                movie = Title.objects.create(media_type=MediaType.MOVIE, name=f"Movie {i}-{n}", year=2020, runtime_minutes=90 + 30 * i)
                WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=now - timedelta(days=days_ago, minutes=n))
        page = self._page(width=1440)
        self._home(page)
        bars = page.evaluate("""() => [...document.querySelectorAll('.dash-week')].map(w => ({
            hours: parseFloat(w.querySelector('.dash-week-hours').textContent),
            h: w.querySelector('.dash-week-bar').getBoundingClientRect().height,
            fill: getComputedStyle(w.querySelector('.dash-week-bar')).backgroundColor,
            track: w.querySelector('.dash-week-track').getBoundingClientRect().height,
            valBottom: w.querySelector('.dash-week-hours').getBoundingClientRect().bottom,
            barTop: w.querySelector('.dash-week-bar').getBoundingClientRect().top }))""")
        self.assertGreaterEqual(len([b for b in bars if b["hours"]]), 1)
        peak = max(b["hours"] for b in bars)
        for b in bars:
            expected = max(b["track"] * b["hours"] / peak, 4 if b["hours"] else 0)
            self.assertLess(abs(b["h"] - expected), 2, (b, bars))
            self.assertLessEqual(b["valBottom"], b["barTop"] + 1, b)
            if b["hours"]:  # a bar you can see, not only its label
                self.assertNotIn(b["fill"], ("rgba(0, 0, 0, 0)", "transparent"), b)

    def test_home_poster_rows_are_as_large_as_the_mockups(self):
        # 0.208.0: six posters at 1440, as in mockup 01 (145 px each); a wider
        # screen adds posters only while they stay that large; phones scroll.
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Old Movie", year=2001)
        WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=timezone.now() - timedelta(days=400))
        measure = """() => {
            const tile = document.createElement('section'); tile.className = 'dash-tile dash-wide';
            const row = document.createElement('div'); row.className = 'media-row';
            for (let i = 0; i < 12; i++) { const a = document.createElement('a'); a.style.aspectRatio = '2 / 3'; a.textContent = i; row.appendChild(a); }
            tile.appendChild(row); document.querySelector('.dash-grid').prepend(tile); window.spoolPackDash(document.querySelector('.dash-grid'));
            const box = row.getBoundingClientRect(); const shown = [...row.children].filter(a => { const r = a.getBoundingClientRect(); return r.height > 0 && r.top < box.bottom - 1 && r.right <= box.right + 1; });
            const widths = shown.map(a => a.getBoundingClientRect().width);
            const out = {shown: shown.length, min: Math.min(...widths), scrolls: row.scrollWidth > row.clientWidth + 1};
            tile.remove(); return out; }"""
        for width, posters in ((1440, (6, 6)), (1920, (7, 12)), (390, (1, 12))):
            page = self._page(width=width)
            self._home(page)
            got = page.evaluate(measure)
            if width == 390:
                self.assertTrue(got["scrolls"], got)
                continue
            self.assertGreaterEqual(got["shown"], posters[0], (width, got))
            self.assertLessEqual(got["shown"], posters[1], (width, got))
            self.assertGreaterEqual(got["min"], 145, (width, got))

    def test_a_tap_pins_a_by_type_item_on_a_phone(self):
        # 0.208.0: a tap used to select the item and unselect it at once.
        now = timezone.now()
        for i, kind in enumerate((MediaType.MOVIE, MediaType.TV, MediaType.TV, MediaType.ANIME, MediaType.ANIME, MediaType.ANIME)):
            title = Title.objects.create(media_type=kind, name=f"T{i}", year=2020, runtime_minutes=40)
            WatchEvent.objects.create(profile=self.profile, title=title, watched_at=now - timedelta(hours=i + 1))
        context = self.browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
        self.addCleanup(context.close)
        context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value, "url": self.live_server_url}])
        local = self.live_server_url
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(local) else route.abort())
        page = context.new_page()
        page.goto(f"{self.live_server_url}/stats/?period=all", wait_until="networkidle")
        mid = page.locator(".st-donut-mid span").first
        self.assertEqual(mid.inner_text(), "50%")  # the biggest part, anime
        movies = page.locator(".st-legend button", has_text="Movies")
        movies.scroll_into_view_if_needed()
        movies.tap()
        page.wait_for_timeout(200)
        self.assertEqual(mid.inner_text(), "17%")
        self.assertEqual(movies.get_attribute("aria-pressed"), "true")
        movies.tap()
        page.wait_for_timeout(200)
        self.assertEqual(mid.inner_text(), "50%")

    # 0.210.2: opening a hero menu (Watched, Add to list, Rate) raised the whole
    # hero, and with it the hero's picture, which runs on under the page: the
    # tabs and the first tiles vanished under it. Only the hero's content may
    # come forward.
    _MENU_PROBE = """([btnIndex, heroSel, afterSel]) => {
        const hero = document.querySelector(heroSel);
        const after = document.querySelector(afterSel);
        const btn = btnIndex === null ? null : [...hero.querySelectorAll('[aria-haspopup="true"]')].filter(b => b.offsetParent)[btnIndex];
        const root = btn && btn.closest('[x-data]');
        const panel = root && [...root.querySelectorAll('*')].find(el => !el.contains(btn) && ['fixed', 'absolute'].includes(getComputedStyle(el).position)
            && el.getBoundingClientRect().height > 40 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none');
        const r = after.getBoundingClientRect(), y = r.top + 10, pr = panel && panel.getBoundingClientRect();
        const points = [];
        for (let i = 0; i < 9; i++) {
            const x = r.left + r.width * (i + 0.5) / 9;
            const el = document.elementFromPoint(x, y);
            const underPanel = !!pr && x >= pr.left && x <= pr.right && y >= pr.top && y <= pr.bottom;
            const ok = underPanel ? !!el && panel.contains(el) : !!el && after.contains(el);
            points.push({x: Math.round(x), ok, hit: el ? el.tagName + '.' + String(el.className).slice(0, 40) : null});
        }
        let panelOnTop = null;
        if (pr) { const el = document.elementFromPoint(pr.left + pr.width / 2, pr.top + Math.min(pr.height / 2, 30)); panelOnTop = !!el && panel.contains(el); }
        const b = btn && btn.getBoundingClientRect();
        return {y, inView: y > 0 && y < innerHeight, points, panel: !!panel, panelOnTop,
                expanded: btn && btn.getAttribute('aria-expanded'), btn: b && [b.left, b.top, b.width, b.height].map(Math.round)};
    }"""

    def _check_hero_menus(self, page, path, hero, after, min_menus):
        page.goto(f"{self.live_server_url}{path}", wait_until="networkidle")
        self._assert_css_loaded(page)
        page.wait_for_timeout(300)
        # The band under the hero in view, about two thirds down the screen.
        page.evaluate("""s => { const r = document.querySelector(s).getBoundingClientRect();
            window.scrollTo(0, Math.max(0, r.top + scrollY - innerHeight * 0.65)); }""", after)
        page.wait_for_timeout(300)
        closed = page.evaluate(self._MENU_PROBE, [None, hero, after])
        self.assertTrue(closed["inView"], closed)
        self.assertTrue(all(p["ok"] for p in closed["points"]), ("closed", path, closed["points"]))
        count = page.evaluate("""s => [...document.querySelector(s).querySelectorAll('[aria-haspopup="true"]')].filter(b => b.offsetParent).length""", hero)
        self.assertGreaterEqual(count, min_menus, path)
        # What was opened: each button's name and size (0.210.3: the round list and rating buttons are among them).
        opened = page.evaluate("""s => [...document.querySelector(s).querySelectorAll('[aria-haspopup="true"]')].filter(b => b.offsetParent)
            .map(b => { const r = b.getBoundingClientRect(); return {name: (b.getAttribute('aria-label') || b.textContent).trim().replace(/\\s+/g, ' '),
                round: b.classList.contains('tl-ibtn'), w: Math.round(r.width), h: Math.round(r.height)}; })""", hero)
        for i in range(count):
            with self.subTest(path=path, menu=i):
                before = page.evaluate(self._MENU_PROBE, [i, hero, after])["btn"]
                page.evaluate("""([s, i]) => [...document.querySelector(s).querySelectorAll('[aria-haspopup="true"]')].filter(b => b.offsetParent)[i].click()""", [hero, i])
                page.wait_for_timeout(400)
                got = page.evaluate(self._MENU_PROBE, [i, hero, after])
                self.assertEqual(got["expanded"], "true", got)
                self.assertTrue(got["panel"], got)
                self.assertTrue(got["panelOnTop"], got)
                self.assertTrue(all(p["ok"] for p in got["points"]), got["points"])
                self.assertEqual(got["btn"], before)  # nothing moves when a menu opens
                page.keyboard.press("Escape")
                page.evaluate("""([s, i]) => { const b = [...document.querySelector(s).querySelectorAll('[aria-haspopup="true"]')].filter(b => b.offsetParent)[i];
                    if (b.getAttribute('aria-expanded') === 'true') b.click(); }""", [hero, i])
                page.wait_for_timeout(300)
        return opened

    def test_hero_menus_open_above_the_page_without_hiding_the_tabs(self):
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Harbour Lights", year=2023, runtime_minutes=101)
        WatchEvent.objects.create(profile=self.profile, title=movie, user_rating=7, watched_at=timezone.now() - timedelta(days=3))
        ep1 = Episode.objects.create(title=self.show, season=1, episode=1, runtime_minutes=40)
        Episode.objects.create(title=self.show, season=1, episode=2, runtime_minutes=40)
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=ep1, watched_at=timezone.now() - timedelta(days=1))
        # 0.210.3: the show is on a list (the round list button amber) and not rated (the plain round star).
        watchlist = WatchList.objects.create(profile=self.profile, name="Later")
        WatchListItem.objects.create(watchlist=watchlist, title=self.show)
        expect = {movie.pk: ("Add to list", "Your rating: 7"), self.show.pk: ("On 1 list", "Rate")}
        for width, height in ((1440, 1000), (390, 1400), (360, 1400)):
            for title in (movie, self.show):
                with self.subTest(width=width, title=title.name):
                    page = self._page(width=width, height=height)
                    # Watched (or Watching), Add to list and Rate.
                    opened = self._check_hero_menus(page, f"/titles/{title.pk}/", ".tl-hero", ".tl-body", 3)
                    round_ones = {b["name"]: b for b in opened if b["round"]}
                    self.assertEqual(set(round_ones), set(expect[title.pk]), opened)
                    for b in opened:
                        self.assertEqual(b["h"], 44, b)  # pills and circles, one height
                    unrated = round_ones.get("Rate") or round_ones.get("Add to list") or round_ones.get("On 1 list")
                    self.assertEqual(unrated["w"], 44, unrated)
                    if "Your rating: 7" in round_ones:
                        self.assertGreater(round_ones["Your rating: 7"]["w"], 44)  # the star and the number

    def test_home_hero_never_covers_the_first_tile(self):
        # Home's hero has no menus of its own; its picture must still stay
        # under the first tile, and the posters' menus open above the page.
        ep1 = Episode.objects.create(title=self.show, season=1, episode=1, runtime_minutes=40)
        Episode.objects.create(title=self.show, season=1, episode=2, runtime_minutes=40)
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=ep1, watched_at=timezone.now() - timedelta(days=1))
        TitleFanartCache.objects.create(title=self.show, backdrop_url="https://example.invalid/backdrop.jpg", fetch_attempted=True)
        WatchProgress.objects.create(profile=self.profile, title=self.show, current_episode=ep1, status=WatchProgress.Status.WATCHING,
                                     last_activity_at=timezone.now() - timedelta(days=1))
        for width, height in ((1440, 1000), (390, 1400)):
            with self.subTest(width=width):
                page = self._page(width=width, height=height)
                self._check_hero_menus(page, "/", ".dash-hero", "#dash-top ~ :not(script, style)", 0)

    _ROW = """() => { const row = document.querySelector('.tl-acts .atile-row'); const rr = row.getBoundingClientRect();
        const items = [...row.querySelectorAll('button')].filter(b => b.offsetParent).map(b => { const r = b.getBoundingClientRect();
            return {name: (b.getAttribute('aria-label') || b.innerText).trim().replace(/\\s+/g, ' '), top: Math.round(r.top), left: Math.round(r.left),
                    w: Math.round(r.width), h: Math.round(r.height), main: b.classList.contains('atile-next')}; });
        return {items, rowLeft: Math.round(rr.left), rowWidth: Math.round(rr.width), scroll: document.documentElement.scrollWidth, vw: innerWidth}; }"""

    def test_title_page_buttons_fit_a_phone_and_name_themselves(self):
        # 0.210.3 (mockup 52). A show being watched with a long episode number: the amber button over the full width,
        # the status and the round buttons under it; a movie all in one row; nothing scrolls sideways at 360 px.
        e1095 = Episode.objects.create(title=self.show, season=21, episode=1095, runtime_minutes=24)
        e1096 = Episode.objects.create(title=self.show, season=21, episode=1096, runtime_minutes=24)
        WatchEvent.objects.create(profile=self.profile, title=self.show, episode=e1095, watched_at=timezone.now() - timedelta(hours=2))
        WatchProgress.objects.create(profile=self.profile, title=self.show, current_episode=e1096, status=WatchProgress.Status.WATCHING)
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Glass Harbour", year=2022, runtime_minutes=96)
        WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=timezone.now() - timedelta(days=9))
        WatchEvent.objects.create(profile=self.profile, title=movie, user_rating=9, watched_at=timezone.now() - timedelta(days=2))
        for width in (1440, 390, 360):
            with self.subTest(width=width, title="show"):
                page = self._page(width=width, height=1200)
                page.goto(f"{self.live_server_url}/titles/{self.show.pk}/", wait_until="networkidle")
                self._assert_css_loaded(page)
                # No TMDB here, so no trailer: a stand-in round button where it lands, for the widest row.
                page.evaluate("""() => { const b = document.querySelector('.tl-acts .tl-ibtn').cloneNode(true);
                    b.setAttribute('aria-label', 'Watch trailer'); b.removeAttribute('aria-haspopup');
                    const w = document.createElement('div'); w.className = 'flex-none'; w.appendChild(b);
                    document.getElementById('tl-trailer-tile').appendChild(w); }""")
                got = page.evaluate(self._ROW)
                self.assertLessEqual(got["scroll"], got["vw"], got)
                names = [b["name"] for b in got["items"]]
                self.assertEqual(names[:4], ["Mark S21E1096 watched", "Watching", "Add to list", "Rate"], got)
                main, rest = got["items"][0], got["items"][1:]
                self.assertTrue(main["main"])
                for b in got["items"]:
                    self.assertEqual(b["h"], 44, b)
                if width < 768:
                    self.assertEqual(main["w"], got["rowWidth"], got)  # over the full width
                    self.assertTrue(all(b["top"] > main["top"] for b in rest), got)
                    self.assertEqual(len({b["top"] for b in rest}), 1, got)  # status and icons in one row under it
                else:
                    self.assertEqual(len({b["top"] for b in got["items"]}), 1, got)
            with self.subTest(width=width, title="movie"):
                page = self._page(width=width, height=1200)
                page.goto(f"{self.live_server_url}/titles/{movie.pk}/", wait_until="networkidle")
                got = page.evaluate(self._ROW)
                self.assertLessEqual(got["scroll"], got["vw"], got)
                self.assertEqual(len({b["top"] for b in got["items"]}), 1, got)  # one row
                status = got["items"][0]
                self.assertEqual(status["name"], "Watched" if width < 380 else "Watched 2 times", got)
                self.assertEqual([b["name"] for b in got["items"][1:3]], ["Add to list", "Your rating: 9"], got)

    def test_unmarking_a_movie_not_out_yet_brings_back_add_to_list_without_a_reload(self):
        # 0.210.4: the whole page answer arrives in one HTMX response (the main pill swapped in, the rating removed).
        from . import tests as unit_tests

        details = {**unit_tests.TitleTilesBase.details("movie"),
                   "release_date": (timezone.localdate() + timedelta(days=30)).isoformat()}
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Low Tide", year=2027,
                                     external_ids={"tmdb": "77", "tmdb_kind": "movie"})
        WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=timezone.now() - timedelta(days=1))
        # Nothing here may reach TMDB: the rest of the page gets empty answers.
        for name, default in (("get_director", None), ("get_directors", []), ("get_watch_providers", []), ("get_credits", []),
                              ("get_similar", []), ("get_backdrops", []), ("get_trailer", None), ("get_keywords", []),
                              ("get_recommendations", [])):
            patcher = patch(f"tracker.integrations.tmdb.{name}", return_value=default, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        gallery = patch("tracker.views._media_gallery_context", return_value={"trailer": None, "gallery_items": [], "gallery_image_urls": []})
        gallery.start()
        self.addCleanup(gallery.stop)
        names = """() => [...document.querySelectorAll('.tl-acts .atile-row .atile')].filter(b => b.offsetParent)
            .map(b => b.getAttribute('aria-label') || b.innerText.trim())"""
        with patch("tracker.integrations.tmdb.get_full_details", return_value=details):
            for width in (1440, 390):
                with self.subTest(width=width):
                    WatchEvent.objects.get_or_create(profile=self.profile, title=movie, defaults={"watched_at": timezone.now()})
                    page = self._page(width=width, height=1000)
                    page.goto(f"{self.live_server_url}/titles/{movie.pk}/", wait_until="networkidle")
                    self.assertEqual(page.evaluate(names)[:3], ["Watched", "Add to list", "Rate"])
                    page.locator(f"#watched-popover-detail-{movie.pk} button.tl-status").click()
                    page.get_by_role("menuitem", name="Remove all watched history").or_(
                        page.get_by_role("button", name="Remove all watched history")).first.click()
                    page.locator("#confirm-modal-confirm-btn").click()
                    page.wait_for_selector(f"#watched-btn-detail-{movie.pk}.hidden", state="attached")
                    page.wait_for_function("() => !document.querySelector('.htmx-request')")
                    page.wait_for_timeout(300)
                    self.assertEqual(page.evaluate(names), ["Add to list"])
                    self.assertEqual(page.locator(f"#rating-tile-{movie.pk}").count(), 0)
                    self.assertIn("atile-next", page.locator(".tl-main-list").get_attribute("class"))
                    # The new pill is a working menu, not a dead copy.
                    page.locator(".tl-main-list").click()
                    page.wait_for_timeout(200)
                    self.assertEqual(page.locator(".tl-main-list").get_attribute("aria-expanded"), "true")
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)

    def test_the_badge_sort_menu_changes_only_the_sort_in_the_address(self):
        other = Profile.objects.create(user=User.objects.create_user("housemate", password="pass12345"), display_name="Housemate")
        page = self._page(width=1440)
        page.goto(f"{self.live_server_url}/badges/?profile={other.pk}&filter=locked", wait_until="networkidle")
        select = "select[aria-label='Sort badges']"
        page.evaluate(f"() => {{ const s = document.querySelector(\"{select}\"); s.value = 'name'; s.dispatchEvent(new Event('change')); }}")
        page.wait_for_url(lambda url: "sort=name" in url)
        from urllib.parse import parse_qs, urlsplit

        parts = urlsplit(page.url)
        self.assertEqual(parts.path, "/badges/")
        self.assertEqual(parse_qs(parts.query), {"profile": [str(other.pk)], "filter": ["locked"], "sort": ["name"]})
        self.assertEqual(page.evaluate(f"() => document.querySelector(\"{select}\").value"), "name")
        # A value that isn't a sort name does nothing.
        page.evaluate(f"""() => {{ const s = document.querySelector(\"{select}\"); const o = document.createElement('option');
            o.value = '//evil.example/'; s.appendChild(o); s.value = o.value; s.dispatchEvent(new Event('change')); }}""")
        page.wait_for_timeout(500)
        self.assertEqual(urlsplit(page.url).netloc, urlsplit(self.live_server_url).netloc)
        self.assertIn("sort=name", page.url)

    def test_icon_button_names_show_on_hover_and_keyboard_focus_but_not_after_a_tap(self):
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Night Ferry", year=2020)
        tip = """() => { const b = document.querySelector('.tl-acts .tl-ibtn'); const s = getComputedStyle(b, '::after');
            return {content: s.content, opacity: s.opacity, visibility: s.visibility}; }"""
        page = self._page(width=1440)
        page.goto(f"{self.live_server_url}/titles/{movie.pk}/", wait_until="networkidle")
        self.assertEqual(page.evaluate(tip)["opacity"], "0")
        page.hover(".tl-acts .tl-ibtn")
        page.wait_for_timeout(150)
        got = page.evaluate(tip)
        self.assertEqual((got["content"], got["opacity"], got["visibility"]), ('"Add to list"', "1", "visible"))
        page.mouse.move(5, 5)
        page.keyboard.press("Shift")  # the last input was the keyboard, so focus() is keyboard focus (:focus-visible)
        page.evaluate("() => document.querySelector('.tl-acts .tl-ibtn').focus()")
        page.wait_for_timeout(150)
        self.assertEqual(page.evaluate(tip)["opacity"], "1")
        # A phone: no hover, so a tap shows no tooltip.
        context = self.browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
        self.addCleanup(context.close)
        context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value, "url": self.live_server_url}])
        local = self.live_server_url
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(local) else route.abort())
        phone = context.new_page()
        phone.goto(f"{self.live_server_url}/titles/{movie.pk}/", wait_until="networkidle")
        phone.locator(".tl-acts .tl-ibtn").first.tap()
        phone.wait_for_timeout(200)
        self.assertEqual(phone.evaluate("() => document.querySelector('.tl-acts .tl-ibtn').getAttribute('aria-expanded')"), "true")
        phone.locator(".tl-acts .tl-ibtn").first.tap()  # a second tap closes it, as on a phone
        phone.wait_for_timeout(200)
        self.assertEqual(phone.evaluate("() => document.querySelector('.tl-acts .tl-ibtn').getAttribute('aria-expanded')"), "false")
        self.assertEqual(phone.evaluate(tip)["opacity"], "0")


# 0.211.0: after a change, every block on the page that shows it catches up by itself
# (live.js, tracker/live.py). Each check does the action the way a person would, waits
# for the blocks to refresh, and compares what is on screen with the same page reloaded.
LIVE_STATE = """() => {
  const boxes = (el) => getComputedStyle(el).display === 'contents' ? [...el.children].flatMap(boxes) : [el];
  const shown = (el) => boxes(el).some((b) => b.getClientRects().length > 0);
  const out = {};
  document.querySelectorAll('[data-live][id]').forEach((el) => {
    if (!shown(el)) return;
    const marks = [...el.querySelectorAll('[aria-label],[aria-pressed],[aria-checked]')]
      .filter(shown).map((b) => [b.getAttribute('aria-label'), b.getAttribute('aria-pressed'), b.getAttribute('aria-checked')].join('/'));
    out[el.id] = (el.innerText + ' | ' + marks.join(',')).replace(/\\s+/g, ' ').trim();
  });
  return out;
}"""


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class _LiveCase(_BrowserCase):
    """A show with a play of S1E1, TMDB answered locally, and helpers to act and compare with a refresh."""

    SEASONS, PER_SEASON = 2, 4
    maxDiff = None

    def setUp(self):
        from . import tests as unit_tests

        self.user = User.objects.create_user("livebrowser", password="pass12345")
        self.profile = Profile.objects.create(user=self.user, display_name="Live")
        self.client.force_login(self.user)
        self.show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024,
                                         external_ids={"tmdb": "9", "tmdb_kind": "tv"})
        self.plays = [self._play(1, 1, days=3)]

        details = {**unit_tests.TitleTilesBase.details("tv"), "name": "Kestrel Point",
                   "number_of_seasons": self.SEASONS, "number_of_episodes": self.SEASONS * self.PER_SEASON,
                   "seasons": [(n, self.PER_SEASON) for n in range(1, self.SEASONS + 1)],
                   "last_episode_to_air": {"season_number": self.SEASONS}, "episode_runtime": 40}
        tv = {"number_of_episodes": self.SEASONS * self.PER_SEASON, "episode_run_time": 40,
              "seasons": [{"season_number": n, "episode_count": self.PER_SEASON} for n in range(1, self.SEASONS + 1)]}

        def season(tmdb_id, number, *args, **kwargs):
            return {"episodes": [{"episode_number": n, "name": f"Part {number}.{n}", "runtime": 40, "still_url": None,
                                  "air_date": "2024-01-01", "overview": ""} for n in range(1, self.PER_SEASON + 1)]}

        # Nothing here may reach TMDB or the task broker.
        targets = [(f"tracker.integrations.tmdb.{name}", {"return_value": default, "create": True}) for name, default in (
            ("get_director", None), ("get_directors", []), ("get_watch_providers", []), ("get_credits", []),
            ("get_similar", []), ("get_backdrops", []), ("get_trailer", None), ("get_keywords", []),
            ("get_recommendations", []))]
        targets += [
            ("tracker.integrations.tmdb.get_full_details", {"return_value": details}),
            ("tracker.integrations.tmdb.get_tv_details", {"return_value": tv}),
            ("tracker.integrations.tmdb.get_season_details", {"side_effect": season}),
            ("tracker.completion._backfill_episode_runtimes", {"return_value": None}),
            ("tracker.views._media_gallery_context", {"return_value": {"trailer": None, "gallery_items": [], "gallery_image_urls": []}}),
            ("tracker.views._dispatch_sync_task_safely", {}),
        ]
        for target, kwargs in targets:
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self._reset()

    def _reset(self, *more):
        """Back to one play of S1E1 (plus `more`), with the show's progress worked out as the app does."""
        from . import completion

        WatchEvent.objects.filter(profile=self.profile).exclude(pk=self.plays[0].pk).delete()
        WatchProgress.objects.filter(profile=self.profile).delete()
        for season, number in more:
            self._play(season, number, days=2)
        completion.sync_show_completion(self.profile, self.show, ensure_watching=True)

    def _play(self, season, number, days=0):
        ep, _ = Episode.objects.get_or_create(title=self.show, season=season, episode=number, defaults={"runtime_minutes": 40})
        return WatchEvent.objects.create(profile=self.profile, title=self.show, episode=ep,
                                         watched_at=timezone.now() - timedelta(days=days, minutes=10 - number))

    # -- helpers ---------------------------------------------------------
    def _open(self, path, width=1440, height=900):
        page = self._page(width=width, height=height)
        page.add_init_script("window.__lr = 0; document.addEventListener('spool:live-refreshed', () => { window.__lr += 1; });")
        page.goto(f"{self.live_server_url}{path}", wait_until="networkidle")
        self._assert_css_loaded(page)
        # Set once per document: still there afterwards means nothing reloaded the page.
        page.evaluate("() => { window.__same_document = true; }")
        return page

    def _after(self, page, action):
        """Runs the action, then waits for the blocks that show it to refresh (no fixed wait)."""
        before = page.evaluate("() => window.__lr")
        action()
        page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
        self.assertTrue(page.evaluate("() => window.__same_document === true"), "the page reloaded itself")
        return page.evaluate(LIVE_STATE)

    def _assert_same_as_refresh(self, page, state, ready=None):
        # The episode list keeps the season you were looking at (the live refresh asks for it by
        # its own address); a reload of the page with that season is the same view.
        url = page.evaluate("() => document.querySelector('#episodes-panel')?.dataset.liveUrl || ''")
        season = re.search(r"season=(\d+)", url)
        if season:
            page.goto(f"{self.live_server_url}{page.evaluate('location.pathname')}?season={season[1]}", wait_until="networkidle")
        else:
            page.reload(wait_until="networkidle")
        if ready:
            page.wait_for_selector(ready, state="attached")
        fresh = page.evaluate(LIVE_STATE)
        self.assertTrue(fresh, "no live blocks on the page")
        self.assertEqual(state, fresh)
        page.evaluate("() => { window.__same_document = true; }")

    def _menu(self, page, label):
        return page.locator("[x-ref='panel']:visible").get_by_role("button", name=label, exact=True).first

    def _row(self, page, season, number):
        pk = self.show.pk
        button = page.locator(f"button#ep-watched-btn-{pk}-{season}-{number}, div#ep-watched-btn-{pk}-{season}-{number} > button").first
        # The row's menu closes on scroll: get the row in the middle of the screen first (clear of the
        # sticky tabs), so the click itself never scrolls.
        button.evaluate("(b) => b.scrollIntoView({block: 'center', behavior: 'instant'})")
        page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
        return button

    def _episodes_tab(self, page):
        tab = page.get_by_role("tab", name="Episodes")
        if tab.count() and tab.first.is_visible():
            tab.first.click()
        page.wait_for_selector("#episodes-panel .ep-check", state="visible")


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class LiveUpdateBrowserTests(_LiveCase):
    # -- title page --------------------------------------------------------
    def test_title_page_matches_a_refresh_after_each_episode_action(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset()
                page = self._open(f"/titles/{self.show.pk}/", width=width)
                self._episodes_tab(page)

                def mark_row():
                    self._row(page, 1, 3).click()
                    self._menu(page, "Watched now").click()
                state = self._after(page, mark_row)
                self._assert_same_as_refresh(page, state, "#episodes-panel .ep-check")
                self._episodes_tab(page)

                # The hero's next episode (S1E2) from the buttons under the poster.
                state = self._after(page, lambda: page.locator("#tl-next-ep button.atile-next:visible").first.click())
                self._assert_same_as_refresh(page, state, "#episodes-panel .ep-check")
                self._episodes_tab(page)

                def watch_again():
                    self._row(page, 1, 1).click()
                    self._menu(page, "Watch again").click()
                state = self._after(page, watch_again)
                self._assert_same_as_refresh(page, state, "#episodes-panel .ep-check")
                self._episodes_tab(page)

                def remove_last():
                    self._row(page, 1, 3).click()
                    self._menu(page, "Remove last watched").click()
                state = self._after(page, remove_last)
                self._assert_same_as_refresh(page, state, "#episodes-panel .ep-check")
                page.context.close()

    def test_a_closed_tab_catches_up_when_it_is_opened(self):
        page = self._open(f"/titles/{self.show.pk}/", width=390, height=900)
        page.get_by_role("tab", name="Overview").first.click()
        page.wait_for_selector("#episodes-panel", state="hidden")
        page.evaluate("() => { window.__lr_before = window.__lr; }")
        page.locator("#tl-next-ep button.atile-next:visible").first.click()
        page.wait_for_function("() => !document.querySelector('.htmx-request')")
        page.wait_for_function("() => document.querySelector('#episodes-panel')?.dataset.liveStale === '1'")
        page.get_by_role("tab", name="Episodes").first.click()
        # S1E2 (the hero's episode) shows as watched once the list has caught up.
        page.wait_for_selector(f"button#ep-watched-btn-{self.show.pk}-1-2", state="visible")
        page.wait_for_function("() => !document.querySelector('.htmx-request')")
        state = page.evaluate(LIVE_STATE)
        self.assertIn("episodes-panel", state)
        self._assert_same_as_refresh(page, state, "#episodes-panel .ep-check")

    # -- episode page --------------------------------------------------------
    def test_episode_page_marks_without_a_reload_and_keeps_the_scroll(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset()
                page = self._open(f"/titles/{self.show.pk}/episode/1/2/", width=width)
                page.evaluate("() => window.scrollTo(0, 120)")
                y = page.evaluate("() => scrollY")
                button = page.locator("#ep-hero").get_by_role("button", name="Mark watched").first
                state = self._after(page, button.click)
                self.assertEqual(page.evaluate("() => scrollY"), y)
                self.assertEqual(WatchEvent.objects.filter(profile=self.profile, episode__season=1, episode__episode=2).count(), 1)
                self._assert_same_as_refresh(page, state)
                page.context.close()

    # -- Home --------------------------------------------------------------
    def test_home_hero_mark_matches_a_refresh(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset((1, 2))
                page = self._open("/", width=width)
                def mark():
                    # The card's buttons show on hover (a tap on a phone), the way a person reaches them.
                    card = page.locator("#dash-top .cw-card:visible").first
                    card.scroll_into_view_if_needed()
                    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
                    card.hover()
                    card.locator("button.cw-mark").click()
                    self._menu(page, "Watched now").click()
                state = self._after(page, mark)
                self._assert_same_as_refresh(page, state, "#dash-top")
                page.context.close()

    # -- Search ------------------------------------------------------------
    def test_search_best_match_marks_without_a_reload_and_matches_a_refresh(self):
        # The library answers; TMDB's half of the search stays empty.
        for target, value in (("tracker.integrations.tmdb.search", {"results": []}),
                              ("tracker.integrations.tmdb.search_people", [])):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset((1, 2))
                page = self._open("/search/?q=Kestrel+Point", width=width)
                best = page.locator("#sr-best-tile button[data-opt='mark']")
                self.assertIn("Mark S1E3 watched", " ".join(best.inner_text().split()))
                state = self._after(page, best.click)
                self.assertEqual(WatchEvent.objects.filter(profile=self.profile, episode__season=1, episode__episode=3).count(), 1)
                # Still the same document (checked by _after), now offering the next episode.
                self.assertIn("S1E4", " ".join(page.locator("#sr-best-tile").inner_text().split()))
                self._assert_same_as_refresh(page, state, "#sr-best-tile")
                page.context.close()

    # -- History -----------------------------------------------------------
    def test_history_delete_matches_a_refresh(self):
        for n in (2, 3):
            self._play(1, n, days=3)
        for width in (1440, 390):
            with self.subTest(width=width):
                page = self._open("/history/", width=width)
                page.get_by_role("button", name=f"More for {self.show.name}").first.click()
                page.once("dialog", lambda d: d.accept())

                def remove():
                    page.locator("[aria-label^='Remove S01E03'], [aria-label^='Remove 1x3'], [aria-label^='Remove S1E3']").first.click()
                    confirm = page.locator("#confirm-modal-confirm-btn")
                    confirm.wait_for(state="visible")
                    confirm.click()
                state = self._after(page, remove)
                self._assert_same_as_refresh(page, state)
                self._play(1, 3, days=3)
                page.context.close()

    # -- Notifications -----------------------------------------------------
    def test_notification_read_and_remove_without_a_reload(self):
        from .models import Notification

        for width in (1440, 390):
            with self.subTest(width=width):
                Notification.objects.filter(profile=self.profile).delete()
                Notification.objects.create(profile=self.profile, kind=Notification.Kind.SYNC_FAILED, message="First note")
                Notification.objects.create(profile=self.profile, kind=Notification.Kind.SYNC_FAILED, message="Second note")
                page = self._open("/notifications/all/", width=width)
                state = self._after(page, page.get_by_role("button", name="Mark notification read").first.click)
                self.assertEqual(Notification.objects.filter(profile=self.profile, read=False).count(), 1)
                self._assert_same_as_refresh(page, state)
                state = self._after(page, page.get_by_role("button", name="Remove notification").first.click)
                # Removed rows are kept for the nightly job, out of the page (in_app off).
                self.assertEqual(Notification.objects.filter(profile=self.profile, in_app=True).count(), 1)
                self._assert_same_as_refresh(page, state)
                page.context.close()

    # -- lists -------------------------------------------------------------
    def test_list_remove_and_undo_match_a_refresh(self):
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Low Tide", year=2020)
        watchlist = WatchList.objects.create(profile=self.profile, name="Weekend")
        for width in (1440, 390):
            with self.subTest(width=width):
                WatchListItem.objects.get_or_create(watchlist=watchlist, title=movie)
                WatchListItem.objects.get_or_create(watchlist=watchlist, title=self.show)
                page = self._open(f"/lists/{watchlist.pk}/", width=width)
                item = page.locator("#list-items form[hx-post*='remove']").first
                item.hover()
                state = self._after(page, item.get_by_role("button", name="Remove from list").click)
                self.assertEqual(watchlist.items.count(), 1)
                undo = page.get_by_role("button", name="Undo")
                undo.wait_for(state="visible")
                state = self._after(page, undo.click)
                self.assertEqual(watchlist.items.count(), 2)
                page.get_by_text("Back on the list").wait_for()
                self._assert_same_as_refresh(page, state)
                page.context.close()

    def test_title_page_list_add_and_remove_match_a_refresh(self):
        watchlist = WatchList.objects.create(profile=self.profile, name="Weekend")
        pk = self.show.pk
        for width in (1440, 390):
            with self.subTest(width=width):
                WatchListItem.objects.filter(watchlist=watchlist).delete()
                page = self._open(f"/titles/{pk}/", width=width)

                def toggle():
                    button = page.locator(f"#list-popover-detail-{pk} > button:visible").first
                    button.scroll_into_view_if_needed()
                    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
                    button.click()
                    self._menu(page, "Weekend").click()
                state = self._after(page, toggle)
                self.assertTrue(watchlist.items.filter(title=self.show).exists())
                self._assert_same_as_refresh(page, state)
                state = self._after(page, toggle)
                self.assertFalse(watchlist.items.filter(title=self.show).exists())
                self._assert_same_as_refresh(page, state)
                page.context.close()

    # -- Back ----------------------------------------------------------------
    def test_back_after_a_change_shows_the_change(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset()
                page = self._open(f"/titles/{self.show.pk}/", width=width)
                self._episodes_tab(page)
                # A plain link (no hx-boost) to the episode, a change there, then the browser's Back.
                page.goto(f"{self.live_server_url}/titles/{self.show.pk}/episode/1/2/", wait_until="networkidle")
                page.locator("#ep-hero").get_by_role("button", name="Mark watched").first.click()
                page.wait_for_function("() => !document.querySelector('.htmx-request')")
                page.wait_for_function("() => document.cookie.includes('spool_rev=')")
                page.go_back(wait_until="networkidle")
                self._episodes_tab(page)
                page.wait_for_function("() => !document.querySelector('.htmx-request')")
                page.wait_for_function(f"""() => !!document.querySelector('button#ep-watched-btn-{self.show.pk}-1-2')""")
                state = page.evaluate(LIVE_STATE)
                self._assert_same_as_refresh(page, state, "#episodes-panel .ep-check")
                page.context.close()



# 0.211.0 Part 2: instant buttons. The result shows at the click, before the answer; a failed answer
# puts everything back with a toast and Try again; a double click saves once; answers out of order
# never leave an old state. Answers are held and released by the test (no fixed waits).
@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "instant-browser"}},
)
class InstantActionsBrowserTests(_LiveCase):
    SEASONS, PER_SEASON = 2, 6

    def setUp(self):
        from django.core.cache import cache

        super().setUp()
        cache.clear()

    def _hold(self, page, pattern):
        """Answers to requests matching pattern wait until the test releases them."""
        held = []
        page.route(pattern, lambda route: held.append(route))
        return held

    def _mark_url(self, season, number):
        return f"**/titles/{self.show.pk}/episodes/{season}/{number}/mark-watched/"

    def _state(self, page, season, number):
        return page.evaluate(f"""() => {{ const r = document.querySelector('#episodes-panel [data-episode="{season}-{number}"]');
            const c = document.querySelector('#episodes-panel [data-season-counts]');
            return {{state: r && r.dataset.state, done: !!(r && r.querySelector('.ep-check.is-done')),
                     watched: c && (c.textContent.match(/(\\d+) watched/) || [])[1]}}; }}""")

    def _plays(self, season, number):
        return WatchEvent.objects.filter(profile=self.profile, episode__season=season, episode__episode=number).count()

    def _mark_row(self, page, season, number):
        self._row(page, season, number).click()
        # This row's own menu (another row's may still be fading out).
        page.locator(f"#ep-watched-btn-{self.show.pk}-{season}-{number} [x-ref='panel']").get_by_role(
            "button", name="Watched now", exact=True).click()

    def _menus_closed(self, page):
        page.wait_for_function("() => ![...document.querySelectorAll(\"[x-ref='panel']\")].some((p) => p.getClientRects().length)")

    def test_marking_shows_at_the_click_and_the_slow_answer_brings_the_rest(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset()
                page = self._open(f"/titles/{self.show.pk}/", width=width)
                self._episodes_tab(page)
                self.assertEqual(self._state(page, 1, 3), {"state": "unwatched", "done": False, "watched": "1"})
                held = self._hold(page, self._mark_url(1, 3))
                before = page.evaluate("() => window.__lr")
                self._mark_row(page, 1, 3)
                page.wait_for_function("() => true")
                # Before any answer: the row, its check and the season count.
                self.assertEqual(self._state(page, 1, 3), {"state": "watched", "done": True, "watched": "2"})
                # A first play shows no "×N" count.
                self.assertEqual(page.locator('#episodes-panel [data-episode="1-3"] .ep-check-count').count(), 0)
                self.assertEqual(len(held), 1)
                self.assertEqual(self._plays(1, 3), 0)
                held[0].continue_()
                page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
                self.assertEqual(self._plays(1, 3), 1)
                self._assert_same_as_refresh(page, page.evaluate(LIVE_STATE), "#episodes-panel .ep-check")
                page.context.close()

    def test_an_answer_that_fails_puts_everything_back_and_try_again_saves_once(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset()
                page = self._open(f"/titles/{self.show.pk}/", width=width)
                self._episodes_tab(page)
                start = page.evaluate(LIVE_STATE)
                # The server saves it, but its answer is lost on the way back.
                lost = []

                def lose(route):
                    lost.append(route.fetch())
                    route.fulfill(status=502, body="Bad gateway")
                page.route(self._mark_url(1, 3), lose)
                self._mark_row(page, 1, 3)
                toast = page.get_by_role("alert").filter(has_text="Couldn't save that")
                toast.wait_for()
                self.assertEqual(len(lost), 1)
                self.assertEqual(self._plays(1, 3), 1)
                # Nothing wrong stays on the page.
                page.wait_for_function("() => !document.querySelector('.htmx-request')")
                self._menus_closed(page)
                self.assertEqual(self._state(page, 1, 3), {"state": "unwatched", "done": False, "watched": "1"})
                self.assertEqual(page.evaluate(LIVE_STATE), start)
                page.unroute(self._mark_url(1, 3))
                before = page.evaluate("() => window.__lr")
                toast.get_by_role("button", name="Try again").click()
                page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
                self.assertEqual(self._plays(1, 3), 1, "Try again saved the play a second time")
                toast.wait_for(state="detached")
                self._assert_same_as_refresh(page, page.evaluate(LIVE_STATE), "#episodes-panel .ep-check")
                page.context.close()

    def test_no_connection_puts_it_back_and_try_again_works_once_online(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset()
                page = self._open(f"/titles/{self.show.pk}/", width=width)
                hero = page.locator("#tl-next-ep button.atile-next:visible").first
                self.assertEqual(hero.inner_text().strip(), "Mark S1E2 watched")
                page.context.set_offline(True)
                hero.click()
                toast = page.get_by_role("alert").filter(has_text="Couldn't save that")
                toast.wait_for()
                page.wait_for_function("() => !document.querySelector('.htmx-request')")
                self.assertEqual(hero.inner_text().strip(), "Mark S1E2 watched")
                self.assertTrue(hero.is_enabled())
                self.assertEqual(self._plays(1, 2), 0)
                page.context.set_offline(False)
                before = page.evaluate("() => window.__lr")
                toast.get_by_role("button", name="Try again").click()
                page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
                self.assertEqual(self._plays(1, 2), 1)
                self._assert_same_as_refresh(page, page.evaluate(LIVE_STATE))
                page.context.close()

    def test_a_double_click_saves_one_play(self):
        self._reset()
        page = self._open(f"/titles/{self.show.pk}/")
        before = page.evaluate("() => window.__lr")
        page.locator("#tl-next-ep button.atile-next:visible").first.dblclick()
        page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
        self.assertEqual((self._plays(1, 2), self._plays(1, 3)), (1, 0))
        # The episode page's Mark watched too.
        page = self._open(f"/titles/{self.show.pk}/episode/1/4/")
        before = page.evaluate("() => window.__lr")
        page.locator("#ep-hero").get_by_role("button", name="Mark watched").dblclick()
        page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
        self.assertEqual(self._plays(1, 4), 1)

    def test_five_episodes_clicked_quickly_are_all_saved_and_old_answers_never_win(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset()
                page = self._open(f"/titles/{self.show.pk}/", width=width)
                self._episodes_tab(page)
                held = self._hold(page, f"**/titles/{self.show.pk}/episodes/1/*/mark-watched/")
                for number in range(2, 7):
                    self._mark_row(page, 1, number)
                page.wait_for_function("() => document.querySelectorAll('#episodes-panel [data-state=watched]').length === 6")
                self.assertEqual(self._state(page, 1, 6)["watched"], "6")
                page.wait_for_function("() => true")
                self.assertEqual(len(held), 5)
                before = page.evaluate("() => window.__lr")
                # Newest first: the oldest answer arrives last.
                for route in reversed(held):
                    route.continue_()
                page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
                self._menus_closed(page)
                self.assertEqual([self._plays(1, n) for n in range(1, 7)], [1, 1, 1, 1, 1, 1])
                self._assert_same_as_refresh(page, page.evaluate(LIVE_STATE), "#episodes-panel .ep-check")
                page.context.close()

    def test_undo_after_remove_last_brings_back_the_same_play(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset()
                play = self.plays[0]
                page = self._open(f"/titles/{self.show.pk}/", width=width)
                self._episodes_tab(page)

                def remove_last():
                    self._row(page, 1, 1).click()
                    self._menu(page, "Remove last watched").click()
                self._after(page, remove_last)
                self.assertFalse(WatchEvent.objects.filter(pk=play.pk).exists())
                toast = page.locator("[data-toast]").filter(has_text="Removed the last play of Kestrel Point S1E1")
                state = self._after(page, toast.get_by_role("button", name="Undo").click)
                page.locator("[data-toast]").filter(has_text="Play restored").wait_for()
                back = WatchEvent.objects.get(pk=play.pk)
                self.assertEqual(back.watched_at, play.watched_at)
                self._assert_same_as_refresh(page, state, "#episodes-panel .ep-check")
                page.context.close()

    def test_rating_and_lists_show_at_the_click(self):
        watchlist = WatchList.objects.create(profile=self.profile, name="Weekend")
        pk = self.show.pk
        for width in (1440, 390):
            with self.subTest(width=width):
                self._reset()
                WatchListItem.objects.filter(watchlist=watchlist).delete()
                page = self._open(f"/titles/{pk}/", width=width)
                # Rating: the stars and the number change before the answer.
                held = self._hold(page, f"**/titles/{pk}/rate/")
                tile = page.locator(f"#rating-tile-{pk} > button")
                tile.scroll_into_view_if_needed()
                tile.click()
                panel = page.locator(f"#rating-tile-{pk} [x-ref='panel']")
                panel.get_by_role("button", name="Rate 8 out of 10", exact=True).click()
                page.wait_for_function("() => true")
                self.assertEqual(panel.locator(".text-right > span").first.inner_text().strip(), "8")
                self.assertEqual(panel.locator(".rate-star-fill").count(), 4)
                self.assertEqual(tile.get_attribute("aria-label"), "Your rating: 8")
                before = page.evaluate("() => window.__lr")
                held[0].continue_()
                page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
                # The buttons under the poster follow once the rating menu is closed.
                before = page.evaluate("() => window.__lr")
                page.keyboard.press("Escape")
                page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
                self._menus_closed(page)
                page.unroute(f"**/titles/{pk}/rate/")
                self._assert_same_as_refresh(page, page.evaluate(LIVE_STATE))
                self.assertEqual(page.locator(f"#rating-tile-{pk} > button").get_attribute("aria-label"), "Your rating: 8")
                # Lists: the item turns on before the answer.
                held = self._hold(page, "**/add/")
                button = page.locator(f"#list-popover-detail-{pk} > button:visible").first
                button.scroll_into_view_if_needed()
                button.click()
                item = page.locator("[x-ref='panel']:visible").get_by_role("button", name="Weekend")
                item.click()
                page.wait_for_function("() => true")
                self.assertEqual(item.get_attribute("aria-pressed"), "true")
                self.assertEqual(len(held), 1)
                before = page.evaluate("() => window.__lr")
                held[0].continue_()
                page.wait_for_function("n => window.__lr > n && !document.querySelector('.htmx-request')", arg=before)
                self._menus_closed(page)
                self.assertTrue(watchlist.items.filter(title=self.show).exists())
                self._assert_same_as_refresh(page, page.evaluate(LIVE_STATE))
                page.context.close()






@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class CalmTransitionsBrowserTests(_LiveCase):
    """0.211.0 Part 4: season changes keep the old content, placeholders only after 300ms, and the
    animations switch and reduced motion stop every transition."""

    SEASONS, PER_SEASON = 3, 4

    WATCH_PANEL = """() => { window.__busyAt = null; window.__faded = false;
        new MutationObserver((records) => {
            for (const r of records) {
                const el = r.target;
                if (el.id === 'episodes-panel' && el.classList.contains('is-loading') && window.__busyAt === null)
                    window.__busyAt = performance.now() - window.__t0;
                if (el.classList && el.classList.contains('spool-fade-in')) window.__faded = true;
            }
        }).observe(document.body, {attributes: true, attributeFilter: ['class'], subtree: true}); }"""

    def _season_click(self, page, number):
        page.evaluate("""(n) => { window.__t0 = performance.now();
            [...document.querySelectorAll('.season-tile')].find((t) => t.getAttribute('hx-get').endsWith('season=' + n)).click(); }""", number)

    def _durations(self, page, selector):
        return page.evaluate("""(s) => getComputedStyle(document.querySelector(s)).transitionDuration
            .split(',').map((d) => parseFloat(d) * (d.trim().endsWith('ms') ? 1 : 1000))""", selector)

    def test_a_slow_season_change_keeps_the_old_season_and_greys_it_only_after_300ms(self):
        self.profile.animations_enabled = True
        self.profile.save(update_fields=["animations_enabled"])
        for width, height in ((1440, 900), (390, 844)):
            with self.subTest(width=width):
                page = self._open(f"/titles/{self.show.pk}/", width, height)
                self._episodes_tab(page)
                held = []
                page.route(re.compile(r".*/episodes/\?season=2$"), lambda route: held.append(route))
                page.evaluate(self.WATCH_PANEL)
                self._season_click(page, 2)
                page.wait_for_function("() => window.__busyAt !== null")
                self.assertGreaterEqual(page.evaluate("window.__busyAt"), 290)
                # The old season stays until the new one is there.
                self.assertTrue(page.locator('#episodes-panel [data-episode="1-1"]').count())
                self.assertEqual(page.locator("#episodes-panel").get_attribute("aria-busy"), "true")
                self.assertEqual(len(held), 1)
                held[0].continue_()
                page.wait_for_selector('#episodes-panel [data-episode="2-1"]', state="attached")
                page.wait_for_function("() => !document.querySelector('#episodes-panel.is-loading, #episodes-panel[aria-busy]')")
                self.assertTrue(page.evaluate("window.__faded"), "the new season did not fade in")
                page.close()

    def test_a_quick_season_change_never_shows_the_placeholder(self):
        page = self._open(f"/titles/{self.show.pk}/")
        self._episodes_tab(page)
        page.evaluate(self.WATCH_PANEL)
        self._season_click(page, 3)
        page.wait_for_selector('#episodes-panel [data-episode="3-1"]', state="attached")
        self.assertIsNone(page.evaluate("window.__busyAt"))
        # Animations are off by default: nothing fades.
        self.assertFalse(page.evaluate("window.__faded"))

    def test_the_animations_switch_and_reduced_motion_stop_every_transition(self):
        for animations, reduced, expected in (("off", False, "none"), ("on", False, "180"), ("on", True, "none")):
            with self.subTest(animations=animations, reduced=reduced):
                self.profile.animations_enabled = animations == "on"
                self.profile.save(update_fields=["animations_enabled"])
                page = self._page(width=1440, height=900)
                if reduced:
                    page.emulate_media(reduced_motion="reduce")
                page.goto(f"{self.live_server_url}/titles/{self.show.pk}/", wait_until="networkidle")
                self._assert_css_loaded(page)
                self._episodes_tab(page)
                tile = self._durations(page, ".season-tile")
                tab = self._durations(page, "#episodes-panel .ep-check")
                if expected == "none":
                    self.assertTrue(all(d < 0.1 for d in tile + tab), (tile, tab))
                else:
                    self.assertEqual(tile, [180.0])
                    self.assertTrue(all(d == 120.0 for d in tab), tab)
                page.close()
