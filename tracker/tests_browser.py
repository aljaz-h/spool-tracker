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
from django.test import override_settings, tag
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
        lock = self.view_lock = threading.Lock()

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
# Tagged "browser": scripts/test.ps1 leaves these out of its Docker run (no Chromium there, so they
# would only show up as skipped) and runs them on Windows instead.
@tag("browser")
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

    def _fixture_teardown(self):
        # A request the page still had on its way (a refresh after the last click) shares the tests'
        # one SQLite connection: the flush waits for it instead of failing with "table is locked".
        lock = getattr(getattr(self.server_thread, "httpd", None), "view_lock", None)
        if lock is None:
            return super()._fixture_teardown()
        with lock:
            return super()._fixture_teardown()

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
            const v = document.querySelector('.top-veil');
            return {position: cs.position, bottom: r.bottom, veil: v && !v.classList.contains('is-off') ? parseFloat(v.style.getPropertyValue('--p')) : 0,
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
                self.assertEqual(head["veil"], 0)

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

                # Plain -> hero again, then scrolled past the hero: the blur behind the bar is fully in
                # (0.213.0: the bar itself no longer turns solid).
                self._boost_to(page, f"/titles/{self.show.pk}/")
                self.assertEqual(self._header(page)["position"], "fixed")
                page.evaluate("() => { document.body.style.minHeight = '4000px'; window.scrollTo(0, 3000); }")
                page.wait_for_timeout(300)
                head = self._header(page)
                self.assertEqual(head["veil"], 1)
                page.evaluate("() => window.scrollTo(0, 0)"); page.wait_for_timeout(300)
                self.assertEqual(self._header(page)["veil"], 0)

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
                # 0.218.0: phones show Stats one section at a time; the same charts, by section.
                paths = ["/stats/"] if width > 1023 else ["/stats/?section=overview", "/stats/?section=when", "/stats/?section=taste"]
                charts = []
                for path in paths:
                    self._css.clear()
                    page.goto(f"{self.live_server_url}{path}", wait_until="networkidle")
                    self._assert_css_loaded(page)
                    charts += page.evaluate("""() => [...document.querySelectorAll('.st-bars')].filter(o => o.offsetParent).map(o => {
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

    def test_stats_empty_bars_show_nothing_and_small_ones_keep_their_stub(self):
        # 0.219.4: a bar for 0 had a 3px stub, so an empty hour or day looked like a little watching.
        # Yesterday only (the last 30 days, so it counts on Jan 1 too): 100 plays at 10:00 and one
        # rated play of an older film at 20:00.
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Harbor Lights", year=2021, runtime_minutes=30)
        old = Title.objects.create(media_type=MediaType.MOVIE, name="Old Reel", year=1985, runtime_minutes=30)
        day = timezone.localtime() - timedelta(days=1)
        WatchEvent.objects.bulk_create([WatchEvent(profile=self.profile, title=movie, watched_at=day.replace(hour=10, minute=n % 60, second=n // 60))
                                        for n in range(100)])
        WatchEvent.objects.create(profile=self.profile, title=old, watched_at=day.replace(hour=20, minute=0), user_rating=8)
        measure = """() => [...document.querySelectorAll('.st-bars')].filter(o => o.offsetParent).flatMap(o =>
            [...o.children].map(li => { const bar = li.querySelector('.st-bar');
                return {chart: o.className, zero: bar.classList.contains('is-zero'), pct: parseFloat(bar.style.height) || 0,
                        h: bar.getBoundingClientRect().height, track: li.querySelector('.st-bar-track').getBoundingClientRect().height,
                        label: (li.querySelector('.st-bar-label')?.textContent || '').trim(),
                        sr: (li.querySelector('.sr-only')?.textContent || bar.getAttribute('aria-label') || '').trim()}; }))"""
        for width in (1440, 390):
            with self.subTest(width=width):
                page = self._page(width=width)
                paths = ["/stats/?period=30d"] if width > 1023 else [
                    "/stats/?section=when&period=30d", "/stats/?section=titles&period=30d", "/stats/?section=taste&period=30d"]
                bars = []
                for path in paths:
                    self._css.clear()
                    page.goto(f"{self.live_server_url}{path}", wait_until="networkidle")
                    self._assert_css_loaded(page)
                    bars += page.evaluate(measure)
                    last7 = page.get_by_role("button", name="Last 7 days", exact=True)
                    if last7.count() and last7.first.is_visible():
                        last7.first.click()
                        page.wait_for_function("() => [...document.querySelectorAll('.st-bars-week')].some(o => o.offsetParent && o.querySelector('[role=img]'))")
                        bars += [dict(b, chart=b["chart"] + " last-7") for b in page.evaluate(measure) if "st-bars-week" in b["chart"]]
                charts = {b["chart"] for b in bars}
                # Every bar chart on Stats was measured: hours, weekday average, last 7 days, ratings, decades.
                for name in ("st-bars-hour", "st-bars-week", "last-7", "st-bars-rating", "st-bars-decades"):
                    self.assertTrue(any(name in c for c in charts), (name, charts))
                # Decades only lists decades with titles; the others all have empty bars here.
                for name in ("st-bars-hour", "st-bars-week", "last-7", "st-bars-rating"):
                    self.assertTrue(any(b["zero"] and name in b["chart"] for b in bars), (name, width))
                for b in bars:
                    if b["zero"]:
                        # Nothing drawn, but the bar stays with its label and what a screen reader says.
                        self.assertEqual(b["pct"], 0, b)
                        self.assertLess(b["h"], 0.5, b)
                        self.assertTrue(b["label"] or b["sr"], b)
                    else:
                        self.assertGreaterEqual(b["h"], 2.5, b)  # a value above 0 keeps at least its 3px
                # The one play at 20:00 is tiny next to the hundred at 10:00: under 3px by its value,
                # and it still shows its 3px stub.
                tiny = [b for b in bars if not b["zero"] and b["track"] * b["pct"] / 100 < 3]
                self.assertTrue(tiny, bars)
                for b in tiny:
                    self.assertLess(abs(b["h"] - 3), 0.6, b)
                page.context.close()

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

    def _carousel_day(self):
        # Three shows in Continue watching, newest first: a small 120x40
        # logo, a wide 600x40 logo, and none (the text title).
        shows = []
        for n, (name, logo) in enumerate((("Kestrel Point", "small"), ("Harbour Light", "wide"), ("Crystal Depths", ""))):
            title = self.show if n == 0 else Title.objects.create(media_type=MediaType.TV, name=name, year=2024)
            ep1 = Episode.objects.create(title=title, season=1, episode=1, runtime_minutes=40)
            # The second show's next episode has a very long name (it must not widen the hero on a phone).
            Episode.objects.create(title=title, season=1, episode=2, runtime_minutes=40,
                                   name="The Extraordinarily Long Night Before The Lighthouse Keeper Finally Came Home Again" if n == 1 else "")
            when = timezone.now() - timedelta(days=1 + n)
            WatchEvent.objects.create(profile=self.profile, title=title, episode=ep1, watched_at=when)
            TitleFanartCache.objects.create(
                title=title, backdrop_url=f"https://example.invalid/{n}.jpg", fetch_attempted=True,
                clearlogo_url=f"https://example.invalid/logo-{logo}.svg" if logo else "")
            WatchProgress.objects.create(profile=self.profile, title=title, current_episode=ep1,
                                         status=WatchProgress.Status.WATCHING, last_activity_at=when)
            shows.append(title)
        return shows

    @staticmethod
    def _svg_route(svg):
        return lambda route: route.fulfill(status=200, content_type="image/svg+xml", body=svg)

    def _carousel_page(self, width, height):
        page = self._page(width=width, height=height)
        sizes = {"small": (120, 40), "wide": (600, 40)}
        for key, (w, h) in sizes.items():
            svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}"><rect width="{w}" height="{h}" fill="#e8b64c"/></svg>'
            page.route(f"https://example.invalid/logo-{key}.svg", self._svg_route(svg))
        page.clock.install()
        page.goto(f"{self.live_server_url}/", wait_until="networkidle")
        self._assert_css_loaded(page)
        return page

    _SLIDES = """() => [...document.querySelectorAll('.dash-hero-slide')].map(s => {
        const logo = s.querySelector('.dash-hero-logo'); const box = logo && logo.getBoundingClientRect();
        const cs = logo && getComputedStyle(logo);
        return {active: s.hasAttribute('data-active'), inert: s.inert, opacity: getComputedStyle(s).opacity,
                name: s.querySelector('.dash-hero-title').textContent.trim() || (logo && logo.alt),
                logo: logo ? {w: Math.round(box.width), h: Math.round(box.height), fit: cs.objectFit, loaded: logo.naturalWidth,
                              nw: logo.naturalWidth, nh: logo.naturalHeight} : null}; })"""

    def test_home_hero_turns_through_continue_watching_with_logos_that_fill_one_box(self):
        self._carousel_day()
        for width, height, box_w, box_h in ((1440, 900, 512, 160), (390, 844, 320, 104)):
            with self.subTest(width=width):
                page = self._carousel_page(width, height)
                slides = page.evaluate(self._SLIDES)
                self.assertEqual([s["name"] for s in slides], ["Kestrel Point", "Harbour Light", "Crystal Depths"])
                self.assertEqual([s["active"] for s in slides], [True, False, False])
                self.assertEqual([s["inert"] for s in slides], [False, True, True])
                # Both logos sit in the same fixed box and fill it: the small
                # 120x40 file is drawn three times bigger or more.
                for s in slides[:2]:
                    self.assertEqual((s["logo"]["w"], s["logo"]["h"]), (box_w, box_h), s)
                    self.assertEqual(s["logo"]["fit"], "contain", s)
                small = slides[0]["logo"]
                self.assertEqual((small["nw"], small["nh"]), (120, 40))
                self.assertGreaterEqual(min(box_w / 120, box_h / 40), 2.6)
                self.assertIsNone(slides[2]["logo"])
                hero = page.evaluate("""() => { const h = document.querySelector('.dash-hero').getBoundingClientRect();
                    const dashes = document.querySelector('.dash-hero-dashes').getBoundingClientRect();
                    const btns = [...document.querySelectorAll('.dash-hero-slide[data-active] .dash-hero-actions .btn')].map(b => b.getBoundingClientRect());
                    const hit = btns.some(b => b.left < dashes.right && b.right > dashes.left && b.top < dashes.bottom && b.bottom > dashes.top);
                    const dashBtns = [...document.querySelectorAll('.dash-hero-dashes button')];
                    return {h: Math.round(h.height), hit, dashes: dashBtns.length, dashH: Math.round(dashBtns[0].getBoundingClientRect().height),
                            scroll: document.documentElement.scrollWidth, vw: innerWidth}; }""")
                self.assertGreaterEqual(hero["h"], 800 if width >= 1024 else 688, hero)
                self.assertFalse(hero["hit"], hero)
                self.assertEqual(hero["dashes"], 3)
                self.assertEqual(hero["dashH"], 44)
                self.assertLessEqual(hero["scroll"], hero["vw"])
                # Eight seconds later the next show is shown; Tab can't reach the others.
                page.clock.run_for(8100)
                page.wait_for_timeout(400)
                slides = page.evaluate(self._SLIDES)
                self.assertEqual([s["active"] for s in slides], [False, True, False])
                self.assertEqual([s["inert"] for s in slides], [True, False, True])
                self.assertEqual(slides[1]["opacity"], "1")
                # A dash picks a slide.
                page.click(".dash-hero-dashes button:nth-child(3)")
                page.wait_for_timeout(400)
                self.assertEqual([s["active"] for s in page.evaluate(self._SLIDES)], [False, False, True])
                art = page.evaluate("() => [...document.querySelectorAll('.dash-hero-art img')].map(i => i.getAttribute('src') ? 1 : 0)")
                self.assertEqual(art, [1, 1, 1])
                # The pointer stays on the hero after the dash: it doesn't turn, however long.
                page.clock.run_for(20000)
                page.wait_for_timeout(300)
                self.assertEqual([s["active"] for s in page.evaluate(self._SLIDES)], [False, False, True])
                # Once the pointer and focus have left, it turns again.
                page.mouse.move(width // 2, 2)  # the header, outside the hero (its picture fades on below it)
                page.evaluate("() => document.activeElement && document.activeElement.blur()")
                page.clock.run_for(8100)
                page.wait_for_timeout(400)
                self.assertEqual([s["active"] for s in page.evaluate(self._SLIDES)], [True, False, False])

    def test_a_long_episode_name_never_widens_the_home_hero_on_a_phone(self):
        self._carousel_day()
        for width in (390, 360):
            with self.subTest(width=width):
                page = self._carousel_page(width, 800)
                got = page.evaluate("""() => ({vw: document.documentElement.clientWidth,
                    slides: [...document.querySelectorAll('.dash-hero-slide')].map(s => Math.round(s.getBoundingClientRect().width)),
                    bodies: [...document.querySelectorAll('.dash-hero-body')].map(b => Math.round(b.getBoundingClientRect().right)),
                    ep: document.querySelectorAll('.dash-hero-next-ep')[1].textContent})""")
                self.assertIn("Lighthouse Keeper", got["ep"])
                for w in got["slides"]:
                    self.assertLessEqual(w, got["vw"], got)
                for right in got["bodies"]:
                    self.assertLessEqual(right, got["vw"], got)

    def test_desktop_wordmark_is_smaller(self):
        page = self._page(width=1440, height=900)
        page.goto(f"{self.live_server_url}/", wait_until="networkidle")
        self._assert_css_loaded(page)
        size = page.evaluate("() => getComputedStyle(document.querySelector('.app-wordmark')).fontSize")
        self.assertEqual(size, "36.6px")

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
        # 0.214.0: each category has its own address and the Sort menu is a GET
        # form that swaps only the panel (htmx) and pushes the new address.
        page = self._page(width=1440)
        page.goto(f"{self.live_server_url}/badges/category/movies/?profile={other.pk}", wait_until="networkidle")
        select = "select[aria-label='Sort badges']"
        page.evaluate(f"() => {{ const s = document.querySelector(\"{select}\"); s.value = 'name'; s.dispatchEvent(new Event('change', {{bubbles: true}})); }}")
        page.wait_for_url(lambda url: "sort=name" in url)
        from urllib.parse import parse_qs, urlsplit

        parts = urlsplit(page.url)
        self.assertEqual(parts.path, "/badges/category/movies/")
        self.assertEqual(parse_qs(parts.query), {"profile": [str(other.pk)], "sort": ["name"]})
        page.wait_for_timeout(300)
        self.assertEqual(page.evaluate(f"() => document.querySelector(\"{select}\").value"), "name")
        # A value that isn't a sort name never leaves the page's own address, and the server falls back to Progress.
        page.evaluate(f"""() => {{ const s = document.querySelector(\"{select}\"); const o = document.createElement('option');
            o.value = '//evil.example/'; s.appendChild(o); s.value = o.value; s.dispatchEvent(new Event('change', {{bubbles: true}})); }}""")
        page.wait_for_timeout(800)
        self.assertEqual(urlsplit(page.url).netloc, urlsplit(self.live_server_url).netloc)
        self.assertEqual(urlsplit(page.url).path, "/badges/category/movies/")
        self.assertEqual(page.evaluate(f"() => document.querySelector(\"{select}\").value"), "progress")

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

    def _assert_same_as_refresh(self, page, state, ready=None, lazy=None):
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
        # A tile that loads when it comes into view (`lazy`: its id -> its placeholder) and that the
        # live page showed: on the fresh page it may sit below the fold until a person scrolls to it.
        # Scroll there and wait for it to arrive; the comparison below stays the whole page.
        for block, placeholder in (lazy or {}).items():
            if block in state:
                page.locator(f"#{block}, {placeholder}").first.evaluate("(el) => el.scrollIntoView({block: 'center', behavior: 'instant'})")
                page.wait_for_selector(f"#{block}", state="attached")
                page.wait_for_load_state("networkidle")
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
                # Early in a month "This month" grows with the mark, which can push Recently watched
                # (it loads on scroll) below the fold of the fresh page.
                self._assert_same_as_refresh(page, state, "#dash-top",
                                             lazy={"dash-recent-tile": "[hx-get*='recently-watched']"})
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
                # 0.212.0: the group's episodes are in its panel, and one is removed without a question.
                page.locator("[data-group-toggle]").first.click()
                page.wait_for_selector("#hist-group-panel .hgp-ep", state="visible")

                def remove():
                    page.locator("#hist-group-panel [aria-label^='Remove S1E3']").first.click()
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
        # 0.213.0: the switch decides; on, it wins over the OS's reduced motion (it is off by default).
        for animations, reduced, expected in (("off", False, "none"), ("on", False, "180"), ("on", True, "180"), ("off", True, "none")):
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


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class HistoryGroupsBrowserTests(_LiveCase):
    """0.212.0: History's episode groups (mockup 53) - the panel below its row, one at a time,
    the keyboard, select mode, removing with Undo and a failed save."""

    SEASONS, PER_SEASON = 2, 13

    # Where the open panel sits: below every card of its tile's row, above every card after it.
    PLACED = """() => {
      const p = document.getElementById('hist-group-panel');
      if (!p) return null;
      const grid = p.parentElement;
      const owner = document.querySelector('[data-group-toggle][aria-expanded="true"]').closest('.hist-card');
      const cards = [...grid.children].filter((c) => c.classList.contains('hist-card') && !c.hidden);
      const idx = [...grid.children].indexOf(p);
      const before = cards.filter((c) => [...grid.children].indexOf(c) < idx);
      const after = cards.filter((c) => [...grid.children].indexOf(c) > idx);
      const top = (el) => Math.round(el.getBoundingClientRect().top);
      const ownerRow = top(owner);
      const lastRowBefore = before.length ? Math.max(...before.map(top)) : null;
      return {
        sameRowBefore: lastRowBefore === ownerRow,
        belowOwner: p.getBoundingClientRect().top >= owner.getBoundingClientRect().bottom - 1,
        afterBelowPanel: after.every((c) => c.getBoundingClientRect().top >= p.getBoundingClientRect().bottom - 1),
        nothingLaterInRow: after.every((c) => top(c) !== ownerRow),
        fullWidth: Math.abs(p.getBoundingClientRect().width - grid.getBoundingClientRect().width) < 2,
        cols: new Set([...p.querySelectorAll('.hgp-ep')].filter((e) => !e.hidden).slice(0, 4).map((e) => Math.round(e.getBoundingClientRect().left))).size,
      };
    }"""

    def setUp(self):
        super().setUp()
        self.day = timezone.localtime().replace(hour=21, minute=0, second=0, microsecond=0) - timedelta(days=1)

    step = 10  # minutes between plays

    def _day(self, layout):
        """layout: newest first; an int is a group of that many episodes of the show, "m" a movie.
        Returns the group WatchEvent lists, in layout order."""
        WatchEvent.objects.filter(profile=self.profile).delete()
        groups, at, ep = [], self.day, 1
        for item in layout:
            if item == "m":
                movie = Title.objects.create(media_type=MediaType.MOVIE, name=f"Film {at:%H%M}", year=2020)
                WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=at)
                at -= timedelta(minutes=10)
                continue
            # Watched in episode order: the earliest play is the lowest episode.
            times = [at - timedelta(minutes=self.step * i) for i in range(item)][::-1]
            run = []
            for when in times:
                season, number = divmod(ep - 1, self.PER_SEASON)
                run.append(self._play_at(season + 1, number + 1, when))
                ep += 1
            at -= timedelta(minutes=self.step * item + 10)
            groups.append(run)
        return groups

    def _play_at(self, season, number, at):
        ep, _ = Episode.objects.get_or_create(title=self.show, season=season, episode=number, defaults={"runtime_minutes": 40})
        return WatchEvent.objects.create(profile=self.profile, title=self.show, episode=ep, watched_at=at, source="trakt")

    def _history(self, width=1440, height=900):
        page = self._open("/history/", width=width, height=height)
        page.evaluate("() => { window.__hr = 0; document.addEventListener('spool:history-refreshed', () => { window.__hr += 1; }); }")
        return page

    def _hold(self, page, pattern):
        """Answers to requests matching pattern wait until the test releases them."""
        held = []
        page.route(pattern, lambda route: held.append(route))
        return held

    def _toggle(self, page, n=0):
        return page.locator("[data-group-toggle]").nth(n)

    def _open_group(self, page, n=0):
        self._toggle(page, n).click()
        page.wait_for_selector("#hist-group-panel .hgp-ep", state="visible")

    def _refreshed(self, page, before):
        page.wait_for_function("n => window.__hr > n", arg=before)

    def test_the_panel_opens_below_its_row_at_every_width_and_after_a_resize(self):
        # Group second in the day (first row) and last (last row) of a day with many titles.
        middle = ["m"] * 9 + [4] + ["m"] * 10  # a day with 20 titles, the group in a middle row
        for layout, n in ((["m", 4, "m", "m", "m", "m", "m", "m", "m"], 0), (middle, 0), (["m", "m", "m", "m", "m", "m", "m", "m", 4], 0)):
            self._day(layout)
            for width, cols in ((1440, 4), (820, 3), (390, 1), (360, 1)):
                with self.subTest(layout=layout.index(4), width=width):
                    page = self._history(width=width)
                    self._open_group(page, n)
                    if layout is middle and width == 1440:
                        rows = page.evaluate("() => new Set([...document.querySelectorAll('.hist-card')].map((c) => Math.round(c.getBoundingClientRect().top))).size")
                        self.assertGreaterEqual(rows, 3)
                        self.assertNotEqual(page.locator(".hist-group").evaluate("(g) => g.getBoundingClientRect().top"),
                                            page.locator(".hist-card").last.evaluate("(g) => g.getBoundingClientRect().top"))
                    placed = page.evaluate(self.PLACED)
                    self.assertEqual(placed, {"sameRowBefore": True, "belowOwner": True, "afterBelowPanel": True,
                                              "nothingLaterInRow": True, "fullWidth": True, "cols": cols}, placed)
                    # Another width: the panel follows its row.
                    page.set_viewport_size({"width": 1100 if width < 1100 else 600, "height": 900})
                    page.wait_for_function(f"() => ({self.PLACED})().nothingLaterInRow && ({self.PLACED})().sameRowBefore")
                    page.context.close()

    def test_one_panel_at_a_time_and_the_clicked_button_stays_put(self):
        self._day([3, "m", "m", "m", "m", "m", "m", 5])
        page = self._history(width=1440, height=700)
        self._open_group(page, 0)
        second = self._toggle(page, 1)
        second.evaluate("(b) => b.scrollIntoView({block: 'center', behavior: 'instant'})")
        top = second.evaluate("(b) => b.getBoundingClientRect().top")
        second.click()
        page.wait_for_function("() => document.querySelectorAll('#hist-group-panel .hgp-ep').length === 5")
        self.assertEqual(page.locator("#hist-group-panel").count(), 1)
        self.assertEqual(self._toggle(page, 0).get_attribute("aria-expanded"), "false")
        self.assertEqual(second.get_attribute("aria-expanded"), "true")
        self.assertLess(abs(second.evaluate("(b) => b.getBoundingClientRect().top") - top), 1.5)

    def test_twelve_show_eight_then_four_more_and_reopening_doesnt_load_again(self):
        self._day([12])
        page = self._history()
        loads = []
        page.on("request", lambda r: loads.append(r) if r.url.endswith("/history/group/") else None)
        self._open_group(page)
        self.assertEqual(page.locator("#hist-group-panel .hgp-ep").count(), 8)
        self.assertEqual(page.locator("#hist-group-panel .hgp-ep").first.locator(".hgp-name").inner_text(), "Part 1.1")
        page.get_by_role("button", name="Show 4 more").click()
        page.wait_for_function("() => document.querySelectorAll('#hist-group-panel .hgp-ep').length === 12")
        self.assertEqual(page.locator("[data-more]").count(), 0)
        page.get_by_role("button", name="Close Kestrel Point episodes").click()
        count = len(loads)
        self._toggle(page).click()
        self.assertEqual(page.locator("#hist-group-panel .hgp-ep").count(), 12)
        self.assertEqual(len(loads), count)

    def test_a_whole_show_loads_forty_at_a_time(self):
        self.step = 0  # a whole show marked at once
        self._day([300])
        page = self._history()
        self.assertEqual(self._toggle(page).inner_text().strip(), "300 episodes")
        # The dashes stay inside the tile.
        self.assertTrue(page.evaluate("() => { const s = document.querySelector('.hist-group .hist-strip'); return s.scrollWidth <= s.clientWidth + 1; }"))
        self._open_group(page)
        self.assertEqual(page.locator("#hist-group-panel .hgp-ep").count(), 8)
        page.get_by_role("button", name="Show 40 more").click()
        page.wait_for_function("() => document.querySelectorAll('#hist-group-panel .hgp-ep').length === 48")
        self.assertEqual(page.locator("[data-more]").inner_text(), "Show 40 more")
        page.locator("[data-remove-all]").click()
        page.wait_for_selector("#confirm_modal[open]")
        self.assertIn("can't be undone", page.locator("#confirm_modal").inner_text())
        page.locator("#confirm-modal-cancel-btn").click()
        self.assertEqual(WatchEvent.objects.filter(title=self.show).count(), 300)

    def test_keyboard_escape_names_and_touch_targets(self):
        self._day([4, "m"])
        for width in (1440, 390):
            with self.subTest(width=width):
                page = self._history(width=width)
                toggle = self._toggle(page)
                self.assertEqual(toggle.get_attribute("aria-controls"), "hist-group-panel")
                toggle.focus()
                page.keyboard.press("Enter")
                page.wait_for_selector("#hist-group-panel .hgp-ep", state="visible")
                self.assertEqual(toggle.get_attribute("aria-expanded"), "true")
                page.locator("#hist-group-panel [data-remove]").first.focus()
                self.assertEqual(page.locator("#hist-group-panel [data-remove]").first.get_attribute("aria-label"), "Remove S1E1, Part 1.1")
                sizes = page.evaluate("""() => [...document.querySelectorAll('#hist-group-panel button, #hist-group-panel a')].filter((b) => b.getClientRects().length)
                    .map((b) => { const r = b.getBoundingClientRect(); return [b.className, Math.round(r.width), Math.round(r.height)]; })""")
                for name, w, h in sizes:
                    self.assertGreaterEqual(h, 44, name)
                    if name != "hgp-name":  # the name is as wide as its text, and 44px tall
                        self.assertGreaterEqual(w, 44, name)
                # The small pill's hit area reaches 44px tall.
                reach = toggle.evaluate("""(b) => { const r = b.getBoundingClientRect(); const x = r.left + r.width / 2;
                    return [document.elementFromPoint(x, r.top - 7)?.closest('[data-group-toggle]') === b,
                            document.elementFromPoint(x, r.bottom + 7)?.closest('[data-group-toggle]') === b]; }""")
                self.assertEqual(reach, [True, True])
                page.keyboard.press("Escape")
                page.wait_for_selector("#hist-group-panel", state="detached")
                self.assertTrue(toggle.evaluate("(b) => document.activeElement === b"))
                self.assertEqual(toggle.get_attribute("aria-expanded"), "false")
                page.context.close()

    def test_select_mode_selects_the_group_and_the_button_does_nothing(self):
        (group,) = self._day([4, "m"])
        page = self._history()
        page.get_by_role("button", name="Select", exact=True).first.click()
        self.assertEqual(self._toggle(page).get_attribute("aria-disabled"), "true")
        self._toggle(page).click(force=True)  # a real click; Playwright otherwise waits for it to be enabled
        page.wait_for_timeout(300)
        self.assertEqual(page.locator("#hist-group-panel").count(), 0)
        page.locator(".hist-group .hist-select input").check()
        page.wait_for_function("() => document.querySelector('.hist-bulkbar')?.textContent.includes('4 selected')")

    def test_remove_one_at_once_then_undo_puts_it_back_in_place(self):
        (group,) = self._day([4, "m"])
        page = self._history()
        self._open_group(page)
        held = self._hold(page, "**/history/group/remove/")
        gone = group[1]
        before = page.evaluate("() => window.__hr")
        page.locator(f'#hist-group-panel [data-event-id="{gone.pk}"] [data-remove]').click()
        # At once, before the answer: the row, the dash and the count.
        self.assertFalse(page.locator(f'#hist-group-panel [data-event-id="{gone.pk}"]').is_visible())
        self.assertEqual(self._toggle(page).inner_text().strip(), "3 episodes")
        self.assertEqual(page.locator(".hist-group .hist-strip span:visible").count(), 3)
        self.assertIn("Remove all 3", page.locator("[data-remove-all]").inner_text())
        self.assertTrue(WatchEvent.objects.filter(pk=gone.pk).exists())
        held[0].continue_()
        self._refreshed(page, before)
        self.assertFalse(WatchEvent.objects.filter(pk=gone.pk).exists())
        self.assertIn("3 episodes", page.locator(".hist-day-tile .dash-tile-head").inner_text())
        self.assertTrue(page.locator(".hist-group .hist-group-meta").inner_text().startswith("S1E1, E3, E4, "))
        self.assertEqual(page.locator("#hist-group-panel").count(), 1, "the panel stays open")
        self.assertEqual(self._toggle(page).get_attribute("aria-expanded"), "true")
        toast = page.locator(".spool-toast", has_text="Removed S1E2 from your history")
        self.assertTrue(toast.is_visible())
        before = page.evaluate("() => window.__hr")
        toast.get_by_role("button", name="Undo").click()
        self._refreshed(page, before)
        self.assertTrue(WatchEvent.objects.filter(pk=gone.pk, watched_at=gone.watched_at, source="trakt").exists())
        order = page.evaluate("() => [...document.querySelectorAll('#hist-group-panel .hgp-ep')].filter((e) => !e.hidden).map((e) => +e.dataset.eventId)")
        self.assertEqual(order, [e.pk for e in group])
        self.assertEqual(self._toggle(page).inner_text().strip(), "4 episodes")
        self.assertIn("1 movie, 4 episodes", page.locator(".hist-day-tile .dash-tile-head").inner_text())
        self.assertEqual(self._toggle(page).get_attribute("aria-expanded"), "true")

    def test_down_to_one_becomes_a_single_tile_and_undo_brings_the_group_back(self):
        (group,) = self._day([2, "m"])
        page = self._history()
        self._open_group(page)
        before = page.evaluate("() => window.__hr")
        page.locator(f'#hist-group-panel [data-event-id="{group[0].pk}"] [data-remove]').click()
        page.wait_for_selector("#hist-group-panel", state="detached")
        self._refreshed(page, before)
        self.assertEqual(page.locator("[data-group-toggle]").count(), 0)
        self.assertEqual(page.locator(f"#hist-item-{group[1].pk}").count(), 1)
        before = page.evaluate("() => window.__hr")
        page.locator(".spool-toast").get_by_role("button", name="Undo").click()
        self._refreshed(page, before)
        self.assertEqual(self._toggle(page).inner_text().strip(), "2 episodes")
        page.wait_for_selector("#hist-group-panel .hgp-ep", state="visible")

    def test_remove_all_asks_then_undo_brings_all_of_them_and_the_day_back(self):
        older = self._day([5])
        # A second, older day so the page has something left.
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Older Film", year=2019)
        WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=self.day - timedelta(days=2))
        page = self._history()
        self.assertEqual(page.locator("section.hist-day").count(), 2)
        self._open_group(page)
        page.locator("[data-remove-all]").click()
        page.wait_for_selector("#confirm_modal[open]")
        self.assertNotIn("can't be undone", page.locator("#confirm-modal-message").inner_text() + page.locator("#confirm-modal-title").inner_text())
        before = page.evaluate("() => window.__hr")
        page.locator("#confirm-modal-confirm-btn").click()
        self._refreshed(page, before)
        self.assertEqual(page.locator("section.hist-day").count(), 1)
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile, title=self.show).count(), 0)
        toast = page.locator(".spool-toast", has_text="Removed 5 plays of Kestrel Point")
        before = page.evaluate("() => window.__hr")
        toast.get_by_role("button", name="Undo").click()
        self._refreshed(page, before)
        self.assertEqual(page.locator("section.hist-day").count(), 2)
        self.assertEqual(self._toggle(page).inner_text().strip(), "5 episodes")
        self.assertEqual(sorted(WatchEvent.objects.filter(title=self.show).values_list("pk", flat=True)), sorted(e.pk for e in older[0]))

    HEAT = "() => document.querySelector('#heatmap-panel')?.textContent.replace(/\\s+/g, ' ') || ''"

    def _heat(self, page):
        page.wait_for_selector("#heatmap-panel")
        return re.search(r"(\d+) of your plays", page.evaluate(self.HEAT))[1]

    def test_the_heatmap_and_month_follow_a_remove_and_its_undo(self):
        (group,) = self._day([4, "m"])
        page = self._history()
        if self.day.year != timezone.localdate().year:
            # Early in January yesterday's plays are last year's, and the heatmap opens on the
            # new year: pick their year in its menu, as a person would.
            menu = "#heatmap-panel select[name=year]"
            page.wait_for_selector(menu, state="attached")
            page.evaluate(f"() => {{ const s = document.querySelector('{menu}'); s.value = '{self.day.year}'; s.dispatchEvent(new Event('change', {{ bubbles: true }})); }}")
            page.wait_for_function(f"() => document.querySelector('#heatmap-panel')?.dataset.year === '{self.day.year}'")
        start = self._heat(page)
        self._open_group(page)
        page.locator(f'#hist-group-panel [data-event-id="{group[0].pk}"] [data-remove]').click()
        page.wait_for_function(f"() => !({self.HEAT})().includes('{start} of your plays')")
        self.assertEqual(int(self._heat(page)), int(start) - 1)
        month = page.evaluate(self.HEAT)
        self.assertIn(f"{int(start) - 1} play", month.split("of your plays", 1)[1])
        page.locator(".spool-toast").get_by_role("button", name="Undo").click()
        page.wait_for_function(f"() => ({self.HEAT})().includes('{start} of your plays')")

    def test_two_removes_on_their_way_and_both_failing_put_all_four_back(self):
        (group,) = self._day([4, "m"])
        page = self._history()
        self._open_group(page)
        held = self._hold(page, "**/history/group/remove/")
        for event in (group[1], group[2]):
            page.locator(f'#hist-group-panel [data-event-id="{event.pk}"] [data-remove]').click()
        self.assertEqual(page.locator(".hist-group .hist-strip span:visible").count(), 2)
        self.assertEqual(self._toggle(page).inner_text().strip(), "2 episodes")
        self.assertEqual(len(held), 2)
        for route in held:
            route.abort()
        page.wait_for_selector(".spool-toast:has-text(\"Couldn't save that\")")
        page.wait_for_function("() => document.querySelectorAll('.hist-group .hist-strip span:not([hidden])').length === 4")
        self.assertEqual(self._toggle(page).inner_text().strip(), "4 episodes")
        self.assertEqual(page.locator("#hist-group-panel .hgp-ep:visible").count(), 4)
        self.assertEqual(page.locator(".hist-group [name=event_ids]").get_attribute("value"), ",".join(str(e.pk) for e in group))
        # Try again saves both, once each.
        page.unroute("**/history/group/remove/")
        before = page.evaluate("() => window.__hr")
        page.locator(".spool-toast").get_by_role("button", name="Try again").click()
        self._refreshed(page, before)
        self.assertEqual(sorted(WatchEvent.objects.filter(title=self.show).values_list("pk", flat=True)), [group[0].pk, group[3].pk])
        self.assertEqual(self._toggle(page).inner_text().strip(), "2 episodes")

    def test_failed_remove_all_and_failed_down_to_one_put_everything_back(self):
        (group,) = self._day([2, "m"])
        page = self._history()
        self._open_group(page)
        page.route("**/history/group/remove/", lambda route: route.fulfill(status=502, body="Bad gateway"))
        page.locator(f'#hist-group-panel [data-event-id="{group[0].pk}"] [data-remove]').click()
        page.wait_for_selector(".spool-toast:has-text(\"Couldn't save that\")")
        page.wait_for_selector("#hist-group-panel .hgp-ep", state="visible")  # opened again
        self.assertEqual(page.locator("#hist-group-panel .hgp-ep:visible").count(), 2)
        self.assertEqual(self._toggle(page).inner_text().strip(), "2 episodes")
        page.locator(".spool-toast .toast-close").first.click()
        page.locator("[data-remove-all]").click()
        page.locator("#confirm-modal-confirm-btn").click()
        page.wait_for_selector(".spool-toast:has-text(\"Couldn't save that\")")
        page.wait_for_function("() => !document.querySelector('.hist-group').hidden && !document.querySelector('.hist-day').hidden")
        self.assertEqual(WatchEvent.objects.filter(title=self.show).count(), 2)

    def test_back_from_an_episode_finds_a_working_page(self):
        self._day([4, "m"])
        page = self._history()
        self._open_group(page)
        page.locator("#hist-group-panel .hgp-name").first.click()
        page.wait_for_url(re.compile(r"/titles/\d+/"))
        page.go_back(wait_until="networkidle")
        page.wait_for_selector("[data-group-toggle]")
        if page.locator("#hist-group-panel").count():
            page.locator("[data-panel-close]").click()
            page.wait_for_selector("#hist-group-panel", state="detached")
        self._toggle(page).click()
        page.wait_for_selector("#hist-group-panel .hgp-ep", state="visible")
        self.assertEqual(page.locator("#hist-group-panel").count(), 1)
        # A boosted link away and Back: no panel left over, and the button works.
        page.locator("a[href='/calendar/']").first.click()
        page.wait_for_url(re.compile(r"/calendar/"))
        page.go_back()
        page.wait_for_selector("[data-group-toggle]")
        self.assertEqual(page.locator("#hist-group-panel").count(), 0)
        self._toggle(page).click()
        page.wait_for_selector("#hist-group-panel .hgp-ep", state="visible")
        self.assertEqual(page.locator("#hist-group-panel").count(), 1)

    def test_a_single_tile_that_empties_its_day_brings_up_the_next_date(self):
        WatchEvent.objects.filter(profile=self.profile).delete()
        for d in range(11):
            movie = Title.objects.create(media_type=MediaType.MOVIE, name=f"Film {d}", year=2020)
            WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=self.day - timedelta(days=d))
        page = self._history()
        self.assertEqual(page.locator("section.hist-day").count(), 10)
        before = page.evaluate("() => window.__hr")
        page.locator(".hist-card .hist-more").first.click()
        page.get_by_role("button", name="Remove from history").first.click()
        self._refreshed(page, before)
        self.assertEqual(page.locator("section.hist-day").count(), 10)
        self.assertIn("10 days", page.locator(".hist-pager").inner_text())

    # 0.212.1: single tiles next to a group (mockup 53).
    def _mixed_day(self):
        """A group of 4, a single episode of another show and a movie, newest first; long 12-hour times, rated."""
        (group,) = self._day([4])
        other = Title.objects.create(media_type=MediaType.TV, name="Crystal Depths", year=2024)
        ep = Episode.objects.create(title=other, season=1, episode=9, name="Low Ceiling")
        single = WatchEvent.objects.create(profile=self.profile, title=other, episode=ep,
                                           watched_at=self.day.replace(hour=11, minute=2), source="simkl", user_rating=8)
        movie = Title.objects.create(media_type=MediaType.MOVIE, name="Harbour Light", year=2021, runtime_minutes=107)
        film = WatchEvent.objects.create(profile=self.profile, title=movie, watched_at=self.day.replace(hour=10, minute=48), source="trakt", user_rating=10)
        return group, single, film

    TILES = """() => [...document.querySelectorAll('.hist-card')].map((c) => {
      const box = (sel) => c.querySelector(sel)?.getBoundingClientRect();
      const more = box('.hist-card-foot .hist-more');
      return {
        top: Math.round(c.getBoundingClientRect().top),
        title: Math.round(box('.hist-card-title').top),
        foot: Math.round(box('.hist-card-foot').top),
        moreRightOfTime: more ? more.left >= box('.hist-time').right : null,
        moreInFootRow: more ? Math.abs((more.top + more.bottom) / 2 - (box('.hist-time').top + box('.hist-time').bottom) / 2) < 2 : null,
        moreHit: more ? Math.min(more.width, more.height) : null,
        timeOneLine: !c.querySelector('.hist-time') || box('.hist-time').height < 34,
        fits: !c.querySelector('.hist-time') || box('.hist-time').right <= c.getBoundingClientRect().right,
        // The "..." button's hit area may reach into the gap; its dots stay inside the tile.
        dotsInside: !more || c.querySelector('.hist-more svg').getBoundingClientRect().right <= c.getBoundingClientRect().right + 1,
        ratingOnPoster: !c.querySelector('.hist-poster-rating') || (() => {
          const r = box('.hist-poster-rating'), p = box('.hist-poster');
          return r.left >= p.left && r.right <= p.right && r.bottom <= p.bottom && r.top >= p.top;
        })(),
      };
    })"""

    def test_single_tiles_line_up_with_a_group_and_keep_their_menu_by_the_time(self):
        self._mixed_day()
        for width in (1440, 820, 390, 360):
            with self.subTest(width=width):
                page = self._history(width=width)
                tiles = page.evaluate(self.TILES)
                self.assertEqual(len(tiles), 3)
                rows = {}
                for t in tiles:
                    rows.setdefault(t["top"], []).append(t)
                for row in rows.values():
                    self.assertEqual(len({t["title"] for t in row}), 1, row)
                    self.assertEqual(len({t["foot"] for t in row}), 1, row)
                singles = tiles[1:]
                self.assertTrue(all(t["moreRightOfTime"] and t["moreInFootRow"] for t in singles), singles)
                self.assertTrue(all(t["moreHit"] >= 44 for t in singles), singles)
                # "11:02 AM" (12-hour, the default) stays on one line next to the "...", even at 360 px.
                self.assertTrue(all(t["timeOneLine"] and t["fits"] and t["dotsInside"] and t["ratingOnPoster"] for t in tiles), tiles)
                self.assertEqual(page.locator(".hist-poster-rating").count(), 2)
                if width <= 390:
                    # The movie sits in the left column (or alone): its menu stays on the screen.
                    page.locator(".hist-card", has_text="Harbour Light").locator(".hist-more").click()
                    menu = page.locator(".hist-card", has_text="Harbour Light").locator(".hist-menu")
                    menu.wait_for(state="visible")
                    box = menu.bounding_box()
                    self.assertGreaterEqual(box["x"], 0)
                    self.assertLessEqual(box["x"] + box["width"], width)
                    self.assertGreaterEqual(box["height"], 44)
                self.assertEqual(page.locator(".hist-card .hist-strip.is-blank span").count(), 0)
                page.context.close()

    def test_removing_a_single_tile_asks_nothing_and_undo_brings_the_same_play_back(self):
        group, single, film = self._mixed_day()
        page = self._history()
        for event, message in ((single, "Removed S1E9 from your history"), (film, "Removed Harbour Light from your history")):
            with self.subTest(message=message):
                held = self._hold(page, "**/history/group/remove/")
                before = page.evaluate("() => window.__hr")
                page.locator(f"#hist-item-{event.pk} .hist-more").click()
                page.locator(f"#hist-item-{event.pk}").get_by_role("button", name="Remove from history").click()
                # At once, before the answer, and no question.
                page.wait_for_selector(f"#hist-item-{event.pk}", state="hidden")
                self.assertEqual(page.locator("#confirm_modal[open]").count(), 0)
                self.assertTrue(WatchEvent.objects.filter(pk=event.pk).exists())
                held[0].continue_()
                page.unroute("**/history/group/remove/")
                self._refreshed(page, before)
                self.assertFalse(WatchEvent.objects.filter(pk=event.pk).exists())
                toast = page.locator(".spool-toast", has_text=message)
                before = page.evaluate("() => window.__hr")
                toast.get_by_role("button", name="Undo").click()
                self._refreshed(page, before)
                back = WatchEvent.objects.get(profile=self.profile, title=event.title)
                self.assertEqual((back.pk, back.watched_at, back.source), (event.pk, event.watched_at, event.source))
                self.assertTrue(page.locator(f"#hist-item-{event.pk}").is_visible())
                page.locator(".spool-toast .toast-close").evaluate_all("(xs) => xs.forEach((x) => x.click())")
        self.assertIn("1 movie, 5 episodes", page.locator(".hist-day-tile .dash-tile-head").inner_text())

    def test_a_single_tile_between_two_groups_with_a_panel_open(self):
        # Removing the movie joins the two runs into one group; its Undo splits them again. The open
        # panel follows: its rows always match its head.
        self._day([3, "m", 5])
        movie = WatchEvent.objects.get(profile=self.profile, title__media_type=MediaType.MOVIE)
        page = self._history()
        self._open_group(page, 0)
        rows = "() => [...document.querySelectorAll('#hist-group-panel .hgp-ep')].filter((e) => !e.hidden).length"
        head = "() => +(document.querySelector('#hist-group-panel [data-remove-all]')?.textContent.match(/\\d+/) || [0])[0]"
        before = page.evaluate("() => window.__hr")
        page.locator(f"#hist-item-{movie.pk} .hist-more").click()
        page.locator(f"#hist-item-{movie.pk}").get_by_role("button", name="Remove from history").click()
        self._refreshed(page, before)
        self.assertEqual(page.locator("[data-group-toggle]").count(), 1, "the two runs joined")
        page.wait_for_function(f"() => ({head})() === 8 && document.querySelectorAll('#hist-group-panel .hgp-ep').length > 0")
        self.assertEqual(page.evaluate(head), int(self._toggle(page).inner_text().split()[0]))
        self.assertEqual(page.evaluate(rows), min(8, page.evaluate(head)))
        before = page.evaluate("() => window.__hr")
        page.locator(".spool-toast").get_by_role("button", name="Undo").click()
        self._refreshed(page, before)
        self.assertEqual(page.locator("[data-group-toggle]").count(), 2)
        page.wait_for_function(f"() => ({head})() > 0 && document.querySelectorAll('#hist-group-panel .hgp-ep').length > 0")
        owner = page.locator('[data-group-toggle][aria-expanded="true"]')
        self.assertEqual(owner.count(), 1)
        self.assertEqual(page.evaluate(head), int(owner.inner_text().split()[0]))
        self.assertEqual(page.evaluate(rows), page.evaluate(head))
        self.assertTrue(page.evaluate(self.PLACED)["sameRowBefore"])

    def test_removing_a_tile_low_on_a_long_day_does_not_scroll_the_page(self):
        self._day(["m"] * 20)
        page = self._history(width=1440, height=700)
        last = page.locator(".hist-card").last
        last.evaluate("(c) => c.scrollIntoView({block: 'center', behavior: 'instant'})")
        y = page.evaluate("() => window.scrollY")
        self.assertGreater(y, 200)
        before = page.evaluate("() => window.__hr")
        last.locator(".hist-more").click()
        last.get_by_role("button", name="Remove from history").click()
        self._refreshed(page, before)
        self.assertLess(abs(page.evaluate("() => window.scrollY") - y), 40)
        self.assertEqual(page.evaluate("() => document.activeElement.classList.contains('hist-card-title')"), True)

    def test_a_failed_single_remove_puts_the_tile_back(self):
        group, single, film = self._mixed_day()
        page = self._history()
        page.route("**/history/group/remove/", lambda route: route.abort())
        page.locator(f"#hist-item-{film.pk} .hist-more").click()
        page.locator(f"#hist-item-{film.pk}").get_by_role("button", name="Remove from history").click()
        page.wait_for_selector(".spool-toast:has-text(\"Couldn't save that\")")
        self.assertTrue(page.locator(f"#hist-item-{film.pk}").is_visible())
        self.assertTrue(WatchEvent.objects.filter(pk=film.pk).exists())

    def test_someone_elses_history_has_no_menu_on_single_tiles(self):
        self._mixed_day()
        viewer = User.objects.create_user("singleviewer", password="pass12345")
        Profile.objects.create(user=viewer, display_name="SingleViewer")
        self.profile.share_activity = True
        self.profile.save(update_fields=["share_activity"])
        self.client.force_login(viewer)
        page = self._open(f"/profile/{self.profile.pk}/history/")
        self.assertEqual(page.locator(".hist-card").count(), 3)
        self.assertEqual(page.locator(".hist-more, [data-single-remove]").count(), 0)

    def test_a_failed_remove_puts_everything_back(self):
        (group,) = self._day([4, "m"])
        page = self._history()
        self._open_group(page)
        page.route("**/history/group/remove/", lambda route: route.abort())
        page.locator(f'#hist-group-panel [data-event-id="{group[2].pk}"] [data-remove]').click()
        page.wait_for_selector(".spool-toast:has-text(\"Couldn't save that\")")
        self.assertTrue(page.locator(f'#hist-group-panel [data-event-id="{group[2].pk}"]').is_visible())
        self.assertEqual(self._toggle(page).inner_text().strip(), "4 episodes")
        self.assertEqual(page.locator(".hist-group .hist-strip span:visible").count(), 4)
        self.assertIn("Remove all 4", page.locator("[data-remove-all]").inner_text())
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile, title=self.show).count(), 4)

    def test_someone_elses_history_has_no_remove_buttons(self):
        (group,) = self._day([3])
        viewer = User.objects.create_user("groupviewer", password="pass12345")
        Profile.objects.create(user=viewer, display_name="Viewer")
        self.profile.share_activity = True
        self.profile.save(update_fields=["share_activity"])
        self.client.force_login(viewer)
        page = self._open(f"/profile/{self.profile.pk}/history/")
        self._open_group(page)
        self.assertEqual(page.locator("#hist-group-panel [data-remove], #hist-group-panel [data-remove-all]").count(), 0)
        self.assertEqual(page.locator("#hist-group-panel .hgp-ep").count(), 3)

    def test_opening_fades_in_only_with_animations_on(self):
        self._day([4])
        for on, expected in ((False, "0s"), (True, "0.18s")):
            with self.subTest(animations=on):
                self.profile.animations_enabled = on
                self.profile.save(update_fields=["animations_enabled"])
                page = self._history()
                self._open_group(page)
                self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('hist-group-panel')).transitionDuration"), expected)
                self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('hist-group-panel')).transitionProperty"), "opacity")
                page.context.close()


def _fake_results(n, start=1, prefix="Title"):
    return [
        {"tmdb_id": i, "media_type": "movie", "name": f"{prefix} {i}", "year": "2024", "genre_ids": [],
         "poster_url": f"https://image.tmdb.org/t/p/w500/p{i}.jpg", "backdrop_url": f"https://image.tmdb.org/t/p/w1280/b{i}.jpg",
         "vote_average": 7.0, "overview": f"Overview {i}."}
        for i in range(start, start + n)
    ]


def _poster_svg(light):
    fill = "#f4f1e8" if light else "#0c0c10"
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="500" height="750"><rect width="500" height="750" fill="{fill}"/></svg>'


class _DiscoverCase(_BrowserCase):
    """Movies page with a fake TMDB: discover_by_decades, hero_titles and genres are patched (the live server
    runs in this process, so the patches reach it); every other TMDB call fails at once, as in all tests.
    Poster and backdrop files are served by the page's own route, and their URLs are kept in self.images."""

    results = 40
    hero = 0

    def setUp(self):
        self.user = User.objects.create_user("discoverer", password="pass12345")
        self.profile = Profile.objects.create(user=self.user, display_name="Disco")
        self.client.force_login(self.user)
        self.page_results = _fake_results(self.results)
        self.hero_results = [
            {**r, "runtime_minutes": 100, "trailer_key": "abc"} for r in _fake_results(self.hero, start=901, prefix="Hero")
        ]
        for target, value in (
            ("tracker.integrations.tmdb.discover_by_decades", lambda *a, **k: {"results": [dict(r) for r in self.page_results], "page": k.get("page", 1), "total_pages": 3}),
            ("tracker.integrations.tmdb.hero_titles", lambda *a, **k: [dict(r) for r in self.hero_results]),
            ("tracker.integrations.tmdb.genres", lambda *a, **k: []),
        ):
            patcher = patch(target, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        from django.core.cache import cache
        cache.clear()
        self.images = []

    def _discover(self, width=1440, height=900, path="/movies/trending/", light=False, **options):
        page = self._page(width=width, height=height, **options)

        def serve(route):
            self.images.append(route.request.url)
            route.fulfill(status=200, content_type="image/svg+xml", body=_poster_svg(light))
        page.route("https://image.tmdb.org/**", serve)
        page.goto(f"{self.live_server_url}{path}", wait_until="networkidle")
        self._assert_css_loaded(page)
        page.wait_for_selector(".discover-panel .discover-grid .discover-tile")
        page.wait_for_timeout(300)
        return page


class DiscoverGridBrowserTests(_DiscoverCase):
    """0.213.0 part 1 (mockup 55): up to 8 posters across, every result shown, posters sized to the tile."""

    _COLUMNS = """() => { const g = document.querySelector('.discover-panel .discover-grid');
        const tiles = [...g.querySelectorAll(':scope > .discover-tile')];
        const top = tiles[0].getBoundingClientRect().top;
        const first = tiles.filter(t => Math.abs(t.getBoundingClientRect().top - top) < 2);
        const cs = getComputedStyle(g); const gap = parseFloat(cs.columnGap); const w = g.clientWidth;
        const track = Math.max(148, (w - 7 * gap) / 8); const expect = Math.min(8, Math.floor((w + gap) / (track + gap)));
        return {cols: first.length, expect, tileW: Math.round(first[0].getBoundingClientRect().width), shown: tiles.filter(t => t.offsetParent).length,
                total: tiles.length, gap, rowGap: parseFloat(cs.rowGap), scroll: document.documentElement.scrollWidth, vw: innerWidth,
                title: getComputedStyle(tiles[0].querySelector('.media-title')).fontSize}; }"""

    def test_columns_at_every_width_and_every_result_shown(self):
        # 0.217.0 (phone-prompt.md version 2): below 64rem (where the bottom bar shows)
        # full rows while Load more has more: three across on a phone, as many as
        # fit on a tablet (39 or 36 of 40 here).
        widths = {640: None, 820: None, 1024: None, 1280: None, 1366: None, 1440: 8, 1920: 8, 2560: 8, 390: 3, 360: 3}
        for width, fixed in widths.items():
            with self.subTest(width=width):
                phone = {"is_mobile": True, "has_touch": True} if width < 640 else {}
                page = self._discover(width=width, height=900, **phone)
                got = page.evaluate(self._COLUMNS)
                self.assertEqual(got["cols"], fixed or got["expect"], got)
                self.assertLessEqual(got["cols"], 8)
                if width >= 1024:
                    self.assertEqual((got["shown"], got["total"]), (40, 40), got)  # a short last row stays
                else:
                    self.assertEqual((got["shown"], got["total"]), (40 - 40 % got["cols"], 40), got)  # full rows
                self.assertLessEqual(got["scroll"], got["vw"])
                if width >= 640:
                    self.assertGreaterEqual(got["tileW"], 148, got)
                    self.assertEqual((got["gap"], got["rowGap"]), (14.0, 24.0))
                    self.assertEqual(got["title"], "14px")
                page.context.close()
        # On a 1920 window each poster is about 210-225px.
        page = self._discover(width=1920, height=1000)
        self.assertTrue(200 <= page.evaluate(self._COLUMNS)["tileW"] <= 230)

    def test_the_skeleton_has_the_same_columns_and_tiles(self):
        page = self._page(width=1440, height=900)
        page.route("**/movies/trending/?*_part=grid*", lambda route: None)  # never answers: the skeleton stays
        page.goto(f"{self.live_server_url}/movies/trending/", wait_until="domcontentloaded")
        page.wait_for_selector(".discover-panel .discover-grid[aria-busy]")
        skel = page.evaluate("""() => { const g = document.querySelector('.discover-panel .discover-grid[aria-busy]');
            const tiles = [...g.children].filter(e => e.getAttribute('aria-hidden') === 'true');
            const top = tiles[0].getBoundingClientRect().top;
            return {n: tiles.length, cols: tiles.filter(t => Math.abs(t.getBoundingClientRect().top - top) < 2).length,
                    w: Math.round(tiles[0].getBoundingClientRect().width)}; }""")
        self.assertEqual((skel["n"], skel["cols"]), (40, 8), skel)
        page.unroute("**/movies/trending/?*_part=grid*")
        page2 = self._discover(width=1440, height=900)
        real = page2.evaluate(self._COLUMNS)
        self.assertEqual(skel["w"], real["tileW"])

    def test_first_row_loads_at_once_and_the_poster_file_fits_the_tile(self):
        cases = ((1440, 1, "w185"), (1440, 2, "w342"), (1920, 1, "w342"), (390, 3, "w342"))
        for width, dpr, expect in cases:
            with self.subTest(width=width, dpr=dpr):
                self.images = []
                phone = {"is_mobile": True, "has_touch": True} if width < 640 else {}
                page = self._discover(width=width, height=900, device_scale_factor=dpr, **phone)
                eager = page.evaluate("() => [...document.querySelectorAll('.discover-panel .discover-tile img')].map(i => i.getAttribute('fetchpriority') === 'high' ? 'eager' : i.loading)")
                self.assertEqual(eager[:8], ["eager"] * 8)
                self.assertEqual(set(eager[8:]), {"lazy"})
                posters = [u for u in self.images if "/p1.jpg" in u]
                self.assertTrue(posters, self.images[:5])
                self.assertIn(f"/{expect}/", posters[-1])
                page.context.close()


class PosterButtonsBrowserTests(_DiscoverCase):
    """0.213.0 part 2 (mockup 54): the buttons on a poster follow the poster's own width (a container query on
    .media-card-art). Eight tiles in every state, tracked and not, at widths from a phone's 90px to 250px."""

    results = 9
    # Index in the grid -> what the tile is. Tracked tiles get a Title matched by its TMDB id.
    CASES = [
        "untracked", "on_list", "watched_on_list", "watched_3", "watching", "unreleased", "unreleased_on_list",
        "watched_12", "unreleased_watched",
    ]

    def setUp(self):
        super().setUp()
        future = (timezone.localdate() + timedelta(days=40)).isoformat()
        self.page_results[3]["media_type"] = "movie"
        self.page_results[4]["media_type"] = "tv"
        for i in (5, 6, 8):
            self.page_results[i]["release_date"] = future
        self.page_results[5]["name"] = "A Long Upcoming Film Name"
        lst = WatchList.objects.create(profile=self.profile, name="Weekend")
        lst2 = WatchList.objects.create(profile=self.profile, name="Later")
        now = timezone.now()
        for i, case in enumerate(self.CASES):
            if case in ("untracked", "unreleased"):
                continue
            r = self.page_results[i]
            kind = "tv" if r["media_type"] == "tv" else "movie"
            title = Title.objects.create(
                media_type=MediaType.TV if kind == "tv" else MediaType.MOVIE, name=r["name"], year=2024,
                external_ids={"tmdb": str(r["tmdb_id"]), "tmdb_kind": kind},
            )
            plays = {"watched_on_list": 1, "watched_3": 3, "watching": 1, "watched_12": 12, "unreleased_watched": 1}.get(case, 0)
            for n in range(plays):
                WatchEvent.objects.create(profile=self.profile, title=title, watched_at=now - timedelta(days=n + 1))
            if case in ("on_list", "watched_on_list"):
                WatchListItem.objects.create(watchlist=lst, title=title)
            if case == "unreleased_on_list":
                WatchListItem.objects.create(watchlist=lst, title=title)
                WatchListItem.objects.create(watchlist=lst2, title=title)

    # Every tile's buttons: what shows, their size, whether the text fits, and who owns the points just outside
    # each button (its tap area) - the button itself, never its neighbour.
    _MEASURE = """() => [...document.querySelectorAll('.discover-panel .discover-grid > .discover-tile')].map(tile => {
        tile.classList.add('tile-hover');
        const art = tile.querySelector('.media-card-art').getBoundingClientRect();
        const shown = [...tile.querySelectorAll('.card-actions .pa-btn')].filter(b => b.offsetParent && getComputedStyle(b.parentElement).display !== 'none');
        const buttons = shown.map(b => {
            const r = b.getBoundingClientRect(); const label = b.querySelector('.pa-label');
            const icons = [...b.querySelectorAll('.pa-ico')].filter(i => getComputedStyle(i).display !== 'none');
            const cy = r.top + r.height / 2, cx = r.left + r.width / 2, pad = Math.max(0, (44 - r.height) / 2);
            const owns = (x, y) => { const e = document.elementFromPoint(x, y); return !!e && e.closest('.pa-btn') === b; };
            return {kind: b.classList.contains('pa-watch') ? 'watch' : 'list', w: r.width, h: r.height, left: r.left, right: r.right,
                top: r.top, bottom: r.bottom, inside: r.left >= art.left - 0.5 && r.right <= art.right + 0.5 && r.bottom <= art.bottom + 0.5,
                label: label && getComputedStyle(label).display !== 'none' ? label.textContent.trim() : '',
                // Text never cut or wrapped: every visible part inside the button, the name on one line.
                fits: [...icons, ...(label && getComputedStyle(label).display !== 'none' ? [label] : [])].every(c => { const q = c.getBoundingClientRect();
                    return q.left >= r.left - 0.5 && q.right <= r.right + 0.5 && q.top >= r.top - 0.5 && q.bottom <= r.bottom + 0.5 && c.getClientRects().length === 1; })
                    && (!label || getComputedStyle(label).display === 'none' || label.scrollWidth <= Math.ceil(label.getBoundingClientRect().width) + 0.5),
                icons: icons.length, state: b.dataset.state || b.dataset.on, name: b.getAttribute('aria-label'), tip: b.dataset.tip,
                bg: getComputedStyle(b).backgroundColor, color: getComputedStyle(b).color,
                tap: [owns(r.left - 3, cy), owns(r.right + 3, cy), owns(cx, r.top - pad + 1), owns(cx, r.bottom + pad - 1)]};
        });
        const mark = tile.querySelector('.card-state');
        return {buttons, art: art.width, mark: mark ? getComputedStyle(mark).opacity : null};
    })"""

    def _at(self, page, width):
        page.evaluate("""w => { const g = document.querySelector('.discover-panel .discover-grid');
            g.style.gridTemplateColumns = `repeat(9, ${w}px)`; }""", width)
        page.wait_for_timeout(50)
        return page.evaluate(self._MEASURE)

    def test_every_state_at_every_poster_width(self):
        shots = os.environ.get("SPOOL_SHOTS_DIR")
        for light in (False, True):
            page = self._discover(width=2900, height=1000, light=light)
            page.evaluate("() => document.querySelectorAll('.discover-hero, .discover-shelf').forEach(e => e.remove())")
            for width in (90, 120, 147, 148, 165, 189, 190, 250):
                with self.subTest(light=light, width=width):
                    tiles = self._at(page, width)
                    self.assertEqual(len(tiles), len(self.CASES))
                    for case, tile in zip(self.CASES, tiles):
                        self.assertAlmostEqual(tile["art"], width, delta=1)
                        kinds = [b["kind"] for b in tile["buttons"]]
                        unreleased = case in ("unreleased", "unreleased_on_list")
                        self.assertEqual(kinds, ["list"] if unreleased else ["watch", "list"], case)
                        size = 40 if width >= 190 else 36
                        for b in tile["buttons"]:
                            self.assertAlmostEqual(b["h"], size, delta=0.5, msg=(case, b))
                            self.assertTrue(b["fits"], (case, b))
                            self.assertTrue(b["inside"], (case, b))
                            self.assertTrue(all(b["tap"]), (case, b))
                            self.assertTrue(b["name"], (case, b))
                        if len(tile["buttons"]) == 2:
                            a, b = tile["buttons"]
                            self.assertGreaterEqual(b["left"] - a["right"], 8 - 0.5, case)
                        if width < 148:
                            # Two round icons (or only the list one), bottom right; the names are tooltips.
                            for b in tile["buttons"]:
                                self.assertAlmostEqual(b["w"], 36, delta=0.5, msg=(case, b))
                                self.assertEqual(b["label"], "", case)
                                self.assertEqual(b["tip"], b["name"], case)
                                self.assertEqual(b["icons"], 1, (case, b))
                        watch = tile["buttons"][0]
                        lst = tile["buttons"][-1]
                        expect = {
                            "untracked": ("none", "Mark watched"), "on_list": ("none", "Mark watched"),
                            "watched_on_list": ("watched", "Watched"), "watched_3": ("watched", "Watched 3\u00d7"),
                            "watching": ("watching", "Watching"), "watched_12": ("watched", "Watched 12\u00d7"),
                            "unreleased_watched": ("watched", "Watched"),
                        }.get(case)
                        if expect:
                            self.assertEqual(watch["state"], expect[0], case)
                            self.assertEqual(watch["label"], expect[1] if width >= 148 else "", (case, width))
                            # Mark watched has a check only from 190px; Watched and Watching always show theirs.
                            self.assertEqual(watch["icons"], 0 if expect[0] == "none" and 148 <= width < 190 else 1, (case, width))
                        if case == "watched_3":
                            self.assertEqual(watch["name"], "Watched 3 times")
                        on = {"on_list": 1, "watched_on_list": 1, "unreleased_on_list": 2}.get(case, 0)
                        self.assertEqual(lst["state"], str(on), case)
                        self.assertEqual(lst["name"], f"On {on} list{'s' if on > 1 else ''}" if on else "Add to list", case)
                        if unreleased:
                            self.assertEqual(lst["label"], (lst["name"] if width >= 148 else ""), case)
                            if width >= 148:
                                self.assertGreater(lst["w"], width - 14, case)
                        else:
                            self.assertEqual(lst["label"], "", case)
                            self.assertAlmostEqual(lst["w"], size, delta=0.5, msg=case)
                        if case in ("watched_on_list", "watched_3", "watching"):
                            self.assertEqual(tile["mark"], "0", case)
                    if shots:
                        page.locator(".discover-panel .discover-grid").screenshot(
                            path=str(Path(shots) / f"buttons-{width}px-{'light' if light else 'dark'}.png"))
            page.context.close()

    def test_the_discover_list_layout_keeps_its_buttons(self):
        page = self._discover(width=1440, height=900)
        page.evaluate("() => { document.documentElement.dataset.discoverLayout = 'list'; }")
        page.wait_for_timeout(100)
        tile = page.locator(".discover-panel .discover-grid > .discover-tile").nth(3)
        tile.hover()
        look = page.evaluate("""t => [...t.querySelectorAll('.card-actions .pa-btn')].map(b => {
            const r = b.getBoundingClientRect(); const label = b.querySelector('.pa-label');
            return {h: Math.round(r.height), radius: getComputedStyle(b).borderTopLeftRadius, label: getComputedStyle(label).display,
                    count: b.querySelector('.pa-x') ? getComputedStyle(b.querySelector('.pa-x')).display : null}; })""", tile.element_handle())
        # The old look: 32px (h-8) rounded-md (8px in this theme) cells, no names, the x3 count on the watched one.
        self.assertEqual([(b["h"], b["radius"], b["label"]) for b in look], [(32, "8px", "none"), (32, "8px", "none")])
        self.assertNotIn(look[0]["count"], (None, "none"))
        # Its menus still open whole, over the page.
        tile.locator(".pa-list").click()
        page.wait_for_timeout(250)
        info = page.evaluate(PosterMenusBrowserTests._OPEN_PANEL, tile.locator(".pa-list").element_handle())
        self.assertTrue(info["open"] and info["hit"], info)

    def test_icon_buttons_name_themselves_on_hover_and_keyboard_focus(self):
        page = self._discover(width=1440, height=900)
        page.evaluate("""() => document.querySelector('.discover-panel .discover-grid').style.gridTemplateColumns = 'repeat(9, 120px)'""")
        tile = page.locator(".discover-panel .discover-grid > .discover-tile").nth(3)
        tile.hover()
        button = tile.locator(".pa-watch")
        button.hover()
        page.wait_for_timeout(250)
        tip = lambda: page.evaluate("b => { const s = getComputedStyle(b, '::after'); return [s.content, s.visibility]; }", button.element_handle())
        self.assertEqual(tip(), ['"Watched 3 times"', "visible"])
        page.mouse.move(5, 5)
        page.keyboard.press("Tab")
        button.focus()
        page.wait_for_timeout(100)
        # Focus on the poster's buttons shows them, and the focused one is named.
        self.assertTrue(page.evaluate("b => b.closest('.discover-tile').classList.contains('tile-focus')", button.element_handle()))
        self.assertEqual(page.evaluate("b => getComputedStyle(b.closest('.card-actions')).opacity", button.element_handle()), "1")


class PosterMenusBrowserTests(_DiscoverCase):
    """0.213.0 part 2: the poster buttons open the same menus as before, on Home, Discover, Search and a list.
    Mark, undo and add to a list each show at once and stay after the answer. The menus are top-layer popovers:
    never clipped by a sideways-scrolling row or covered by the next poster, although each poster is a container."""

    results = 6

    def setUp(self):
        super().setUp()
        self.watchlist = WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        self.weekend = WatchList.objects.create(profile=self.profile, name="Weekend")
        self.films = []
        for i in range(1, 9):
            film = Title.objects.create(media_type=MediaType.MOVIE, name=f"Menu Film {i}", year=2020,
                                        external_ids={"tmdb": str(500 + i), "tmdb_kind": "movie"})
            WatchListItem.objects.create(watchlist=self.watchlist, title=film)
            self.films.append(film)
        # Marking a movie watched takes it off the Watchlist: the list page round trip uses a list of its own.
        self.picks = WatchList.objects.create(profile=self.profile, name="Picks")
        WatchListItem.objects.create(watchlist=self.picks, title=self.films[1])
        # Discover: the first tile is a tracked title, the second one isn't (made on the first click, without TMDB).
        self.page_results[0].update(tmdb_id=504, name="Menu Film 4")

        def preview_title(media_type, tmdb_id):
            found = Title.objects.filter(external_ids__tmdb=str(tmdb_id)).first()
            return found or Title.objects.create(media_type=MediaType.MOVIE, name=f"Title {tmdb_id}", year=2024,
                                                 external_ids={"tmdb": str(tmdb_id), "tmdb_kind": "movie"})
        patcher = patch("tracker.views._get_or_create_preview_title", side_effect=preview_title)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_marking_a_watchlist_movie_watched_updates_its_list_button(self):
        # Menu Film 4 is on the Watchlist only; marking it watched takes it off (sync_watchlist_removal).
        page = self._discover(width=1440, height=900)
        tile = page.locator('.discover-panel .discover-grid > .discover-tile[data-title-key="movie:504"]')
        self.assertEqual(tile.locator(".pa-list").get_attribute("aria-label"), "On 1 list")
        self._open(page, tile, "watch")
        self._item(tile, "Watched now").click()
        self._settle(page)
        lists = tile.locator(".pa-list")
        self.assertEqual((lists.get_attribute("aria-label"), lists.get_attribute("data-on")), ("Add to list", "0"))
        self.assertFalse(WatchListItem.objects.filter(watchlist=self.watchlist, title=self.films[3]).exists())
        # Its menu shows it off the Watchlist, and putting it back works.
        page.mouse.move(5, 5)
        self._open(page, tile, "list")
        item = tile.locator(f'[x-ref="panel"] .menu-opt[data-list="{self.watchlist.pk}"]')
        self.assertEqual(item.get_attribute("aria-pressed"), "false")
        item.click()
        self._settle(page)
        self.assertTrue(WatchListItem.objects.filter(watchlist=self.watchlist, title=self.films[3]).exists())
        self.assertEqual(tile.locator(".pa-list").get_attribute("aria-label"), "On 1 list")

    _OPEN_PANEL = """b => { const panel = b.parentElement.querySelector(':scope > [x-ref="panel"]');
        const r = panel.getBoundingClientRect(); const pts = [[r.left + 12, r.top + 12], [r.right - 12, r.bottom - 12], [r.left + r.width / 2, r.top + r.height / 2]];
        return {open: panel.matches(':popover-open'), w: r.width, h: r.height,
                hit: pts.every(([x, y]) => { const e = document.elementFromPoint(x, y); return !!e && panel.contains(e); }),
                onScreen: r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight}; }"""

    def _open(self, page, tile, kind):
        tile.scroll_into_view_if_needed()
        tile.locator(".media-card-art").hover()
        button = tile.locator(f".card-actions .pa-{kind}")
        button.click()
        page.wait_for_timeout(250)
        info = page.evaluate(self._OPEN_PANEL, button.element_handle())
        self.assertTrue(info["open"], info)
        self.assertTrue(info["hit"], info)
        self.assertTrue(info["onScreen"], info)
        return button

    def _item(self, tile, text):
        return tile.locator(f'[x-ref="panel"] .menu-opt:has-text("{text}")').first

    def _settle(self, page):
        page.wait_for_function("() => !document.querySelector('.htmx-request, [aria-busy=\"true\"]')")
        page.wait_for_timeout(200)

    # What the clicked poster's buttons showed when the request left: actions.js has changed them by then
    # (its listener runs first), and the server hasn't answered yet.
    _WATCH_SENDS = """() => { window.__sent = [];
        document.addEventListener('htmx:beforeRequest', e => { const a = e.detail.elt.closest('.card-actions'); if (!a) return;
            window.__sent.push({state: a.querySelector('.pa-watch')?.dataset.state, label: a.querySelector('.pa-watch .pa-label')?.textContent.trim(),
                on: a.querySelector('.pa-list')?.dataset.on, name: a.querySelector('.pa-list')?.getAttribute('aria-label')}); }); }"""

    def _sent(self, page):
        return page.evaluate("() => window.__sent.at(-1)")

    def _round_trip(self, page, tile, title_name):
        page.evaluate(self._WATCH_SENDS)
        # Mark watched: the button says Watched at the click, and still after the answer.
        button = self._open(page, tile, "watch")
        self.assertEqual(button.get_attribute("data-state"), "none")
        self._item(tile, "Watched now").click()
        self.assertEqual(self._sent(page), {**self._sent(page), "state": "watched", "label": "Watched"})
        self._settle(page)
        self.assertEqual(tile.locator(".pa-watch").get_attribute("data-state"), "watched")
        self.assertEqual(tile.locator(".pa-watch .pa-label").text_content().strip(), "Watched")
        title = Title.objects.get(name=title_name)
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile, title=title).count(), 1)
        # Undo: Remove last watched from the watched menu.
        self._open(page, tile, "watch")
        self._item(tile, "Remove last watched").click()
        self.assertEqual(self._sent(page)["state"], "none")
        self._settle(page)
        self.assertEqual(tile.locator(".pa-watch").get_attribute("data-state"), "none")
        self.assertEqual(tile.locator(".pa-watch .pa-label").text_content().strip(), "Mark watched")
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile, title=title).count(), 0)
        # Add to a list: the list button turns amber and is named "On N lists" at once, the same size.
        before = int(tile.locator(".pa-list").get_attribute("data-on"))
        size = tile.locator(".pa-list").bounding_box()
        self._open(page, tile, "list")
        self._item(tile, "Weekend").click()
        sent = self._sent(page)
        self.assertEqual(sent["on"], str(before + 1))
        self.assertEqual(sent["name"], f"On {before + 1} list{'' if before == 0 else 's'}")
        self._settle(page)
        on = WatchListItem.objects.filter(watchlist__profile=self.profile, title=title).count()
        self.assertTrue(WatchListItem.objects.filter(watchlist=self.weekend, title=title).exists())
        lst = tile.locator(".pa-list")
        self.assertEqual(lst.get_attribute("data-on"), str(on))
        self.assertEqual(lst.get_attribute("aria-label"), f"On {on} list{'' if on == 1 else 's'}")
        after = lst.bounding_box()
        self.assertEqual((round(after["width"]), round(after["height"])), (round(size["width"]), round(size["height"])))
        # Amber: the whole round button from 148px, only the icon on a smaller poster (mockup 54).
        look = page.evaluate("""b => { const cs = getComputedStyle(b); return {bg: cs.backgroundColor, color: cs.color,
            art: b.closest('.media-card-art').getBoundingClientRect().width}; }""", lst.element_handle())
        primary = page.evaluate("() => { const d = document.createElement('div'); d.style.background = 'var(--color-primary)'; document.body.appendChild(d); const c = getComputedStyle(d).backgroundColor; d.remove(); return c; }")
        self.assertEqual(look["bg"] if look["art"] >= 148 else look["color"], primary, look)

    def test_mark_undo_and_add_to_a_list_on_every_page(self):
        pages = [
            ("/", ".dash-tile:has(#dash-watchlist) .discover-tile:has-text('Menu Film 1')", "Menu Film 1"),
            (f"/lists/{self.picks.pk}/", ".discover-tile:has-text('Menu Film 2')", "Menu Film 2"),
            ("/search/?q=Menu+Film+3", "#sr-library-tile .discover-tile", "Menu Film 3"),
            ("/movies/trending/", ".discover-panel .discover-grid > .discover-tile:has-text('Menu Film 4')", "Menu Film 4"),
            ("/movies/trending/", ".discover-panel .discover-grid > .discover-tile:has-text('Title 2')", "Title 2"),
        ]
        for path, selector, name in pages:
            with self.subTest(path=path):
                page = self._discover(width=1440, height=900, path=path) if path.startswith("/movies") else self._page(1440, 900)
                if not path.startswith("/movies"):
                    page.goto(f"{self.live_server_url}{path}", wait_until="networkidle")
                tile = page.locator(selector).first
                self.assertIn(name, tile.text_content())
                self._round_trip(page, tile, name)
                page.context.close()

    def test_menus_open_whole_on_the_first_and_last_poster_of_a_row(self):
        for width in (1440, 390):
            with self.subTest(width=width):
                options = {"is_mobile": True, "has_touch": True} if width == 390 else {}
                page = self._page(width, 844 if width == 390 else 900, **options)
                page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                tiles = page.locator(".dash-tile:has(#dash-watchlist) .discover-tile")
                for index in (0, tiles.count() - 1):
                    tile = tiles.nth(index)
                    tile.scroll_into_view_if_needed()
                    if width == 390:
                        tile.locator(".media-card-art .poster").tap()  # the first tap shows the buttons
                        page.wait_for_timeout(200)
                        tile.locator(".pa-list").tap()
                    else:
                        tile.locator(".media-card-art").hover()
                        tile.locator(".pa-list").click()
                    page.wait_for_timeout(250)
                    info = page.evaluate(self._OPEN_PANEL, tile.locator(".pa-list").element_handle())
                    self.assertTrue(info["open"] and info["hit"] and info["onScreen"], (index, info))
                    self.assertGreater(info["h"], 80)
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(250)
                    self.assertFalse(page.evaluate("b => b.parentElement.querySelector(':scope > [x-ref=\"panel\"]').matches(':popover-open')",
                                                   tile.locator(".pa-list").element_handle()))
                page.context.close()


class DiscoverHeroBrowserTests(_DiscoverCase):
    """0.213.0 part 3 (mockup 56): the trending row in the Movies / TV shows / Anime hero. The browser's clock is
    installed, so the 6-second slides and the 220 ms pointing delay run on demand."""

    hero = 10
    results = 8

    def setUp(self):
        super().setUp()
        # The first hero title is also the first tile of the grid: the two share their buttons' state.
        self.page_results[0].update(tmdb_id=901, name="Hero 901")
        self.hero_results[0]["name"] = "Hero 901"

        def preview_title(media_type, tmdb_id):
            found = Title.objects.filter(external_ids__tmdb=str(tmdb_id)).first()
            return found or Title.objects.create(media_type=MediaType.MOVIE, name=f"Hero {tmdb_id}", year=2024,
                                                 external_ids={"tmdb": str(tmdb_id), "tmdb_kind": "movie"})
        patcher = patch("tracker.views._get_or_create_preview_title", side_effect=preview_title)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _hero(self, width=1440, height=900, path="/movies/trending/", animations=False, hold=(), **options):
        """hold: backdrop names ("b905") whose answer waits in self.held until _release."""
        if animations:
            Profile.objects.filter(pk=self.profile.pk).update(animations_enabled=True)
        page = self._page(width=width, height=height, **options)
        page.clock.install()
        self.held = {}

        def serve(route):
            self.images.append(route.request.url)
            name = next((h for h in hold if f"/{h}.jpg" in route.request.url), None)
            if name:
                self.held.setdefault(name, []).append(route)
                return
            route.fulfill(status=200, content_type="image/svg+xml", body=_poster_svg(False))
        page.route("https://image.tmdb.org/**", serve)
        page.goto(f"{self.live_server_url}{path}")
        page.wait_for_selector(".discover-hero .discover-hero-slide")
        page.clock.run_for(500)
        page.wait_for_timeout(200)
        self._assert_css_loaded(page)
        return page

    _STATE = """() => { const h = document.querySelector('.discover-hero'); const d = Alpine.$data(h);
        const slides = [...h.querySelectorAll('.discover-hero-slide')];
        return {i: d.i, big: d.big, active: slides.findIndex(s => s.hasAttribute('data-active')),
                widths: [...h.querySelectorAll('.dh-p')].map(p => p.offsetWidth),  // the layout width (the lift scales on top)
                current: [...h.querySelectorAll('.dh-p')].findIndex(p => p.getAttribute('aria-current') === 'true'),
                scrollY: scrollY}; }"""

    def _state(self, page):
        return page.evaluate(self._STATE)

    def _poster(self, page, k):
        return page.locator(".discover-hero .dh-p").nth(k)

    def test_the_row_replaces_the_old_hero_parts_at_every_width(self):
        sizes = {1024: (44, 84), 1280: (56, 108), 1440: (56, 108), 1920: (64, 124), 2560: (64, 124)}
        for width, (small, big) in sizes.items():
            with self.subTest(width=width):
                page = self._hero(width=width, height=900)
                self.assertEqual(page.locator(".discover-hero .dash-hero-eyebrow, .discover-hero-poster, .discover-hero .discover-hero-dash").count(), 0)
                row = page.locator(".discover-hero .dh-row")
                self.assertEqual(row.get_attribute("aria-label"), "Trending this week")
                self.assertEqual(page.locator(".discover-hero .dh-p").count(), 10)
                self.assertEqual(self._poster(page, 6).get_attribute("aria-label"), "Slide 7 of 10, Hero 907")
                state = self._state(page)
                self.assertEqual(state["widths"], [big] + [small] * 9)
                self.assertEqual(state["current"], 0)
                geo = page.evaluate("""() => { const h = document.querySelector('.discover-hero');
                    const slide = h.querySelector('.discover-hero-slide[data-active]');
                    const row = h.querySelector('.dh-row').getBoundingClientRect();
                    const acts = slide.querySelector('.dh-acts').getBoundingClientRect();
                    const text = [...slide.querySelectorAll('.discover-hero-body > :not(.dh-acts), .dh-acts > *')].map(e => e.getBoundingClientRect());
                    return {rowBottom: row.bottom, actsBottom: acts.bottom, rowLeft: row.left, rowRight: row.right,
                            textRight: Math.max(...text.map(r => r.right)), vw: innerWidth}; }""")
                # The row's foot lines up with the buttons' foot, and never touches the text.
                self.assertAlmostEqual(geo["rowBottom"], geo["actsBottom"], delta=2)
                self.assertGreaterEqual(geo["rowLeft"] - geo["textRight"], 24, geo)
                self.assertLessEqual(geo["rowRight"], geo["vw"])
                page.context.close()

    def test_the_hero_buttons_are_round_and_named(self):
        page = self._hero()
        acts = page.locator(".discover-hero-slide[data-active] .dh-acts")
        names = acts.evaluate("""a => [...a.children].flatMap(c => c.matches('a, button') ? [c] : [...c.querySelectorAll(':scope > button')])
            .map(b => [b.getAttribute('aria-label') || b.textContent.trim(), Math.round(b.getBoundingClientRect().width), Math.round(b.getBoundingClientRect().height)])""")
        self.assertEqual([n[0] for n in names], ["View details", "Mark watched", "Add to list", "Watch trailer"])
        self.assertEqual([n[1:] for n in names[1:]], [[44, 44]] * 3)
        acts.locator(".dh-trailer").hover()
        page.wait_for_timeout(100)
        tip = acts.locator(".dh-trailer").evaluate("b => { const s = getComputedStyle(b, '::after'); return [s.content, s.visibility]; }")
        self.assertEqual(tip, ['"Watch trailer"', "visible"])
        self.assertEqual(acts.locator(".dh-trailer").get_attribute("href"), "https://www.youtube.com/watch?v=abc")

    def test_the_switch_on_wins_over_the_os_reduced_motion(self):
        """0.213.0: with Animations on, the line fills and the posters lift even when the OS asks for reduced motion."""
        page = self._hero(animations=True, reduced_motion="reduce")
        page.mouse.move(5, 890)
        self.assertNotEqual(page.evaluate("() => getComputedStyle(document.querySelector('.dh-p.is-cur .dh-p-line')).display"), "none")
        page.clock.run_for(3000)
        fill = page.evaluate("() => document.querySelector('.dh-p.is-cur .dh-p-line > span').style.transform")
        self.assertRegex(fill, r"scaleX\(0\.(5|6)")
        self.assertNotEqual(page.locator(".dh-p").nth(1).evaluate("e => getComputedStyle(e).transitionDuration"), "0s")

    def test_slides_turn_every_six_seconds_and_stop_while_pointed_at_or_a_menu_is_open(self):
        page = self._hero(animations=True)
        page.mouse.move(5, 890)  # below the hero, over the grid
        page.clock.run_for(3000)
        fill = page.evaluate("() => document.querySelector('.dh-p.is-cur .dh-p-line > span').style.transform")
        # 500 ms went by while the page loaded: 3.5 of 6 seconds.
        self.assertRegex(fill, r"scaleX\(0\.(5|6)")
        page.clock.run_for(3200)
        self.assertEqual(self._state(page)["i"], 1)
        self.assertEqual(self._state(page)["widths"][:2], [56, 108])
        # The pointer in the hero: nothing changes, the line stops.
        page.locator(".discover-hero-slide[data-active] .dash-hero-title").hover()
        line = page.evaluate("() => document.querySelector('.dh-p.is-cur .dh-p-line > span').style.transform")
        page.clock.run_for(9000)
        self.assertEqual(self._state(page)["i"], 1)
        self.assertEqual(page.evaluate("() => document.querySelector('.dh-p.is-cur .dh-p-line > span').style.transform"), line)
        # A menu of the hero open for longer than 6 seconds, the pointer gone: still nothing changes.
        page.locator(".discover-hero-slide[data-active] .dh-acts .pa-list").click()
        page.mouse.move(5, 890)
        page.clock.run_for(9000)
        self.assertEqual(self._state(page)["i"], 1)
        page.keyboard.press("Escape")
        page.mouse.move(5, 890)
        page.clock.run_for(6500)
        why = page.evaluate("() => { const d = Alpine.$data(document.querySelector('.discover-hero')); return {hover: d.hover, focus: d.focus, menu: d.menuOpen(), want: d.want, el: d.elapsed, active: document.activeElement.className}; }")
        self.assertEqual(self._state(page)["i"], 2, why)

    def test_pointing_changes_the_hero_after_a_moment_without_resizing_the_row(self):
        page = self._hero(animations=True)
        self._poster(page, 6).hover()
        page.clock.run_for(100)
        self.assertEqual(self._state(page)["i"], 0)
        page.wait_for_timeout(150)
        label = self._poster(page, 6).locator(".dh-p-label")
        self.assertEqual(label.evaluate("e => getComputedStyle(e).visibility"), "visible")
        self.assertEqual(label.evaluate("e => [...e.children].map(c => c.textContent.trim())"), ["Hero 907", "#7 this week"])
        page.wait_for_timeout(300)  # (the lift is a CSS transition, on real time)
        lifted = self._poster(page, 6).evaluate("e => [getComputedStyle(e).translate, getComputedStyle(e.querySelector('.dh-p-art')).filter]")
        self.assertEqual(lifted[0], "0px -8px")
        self.assertIn(lifted[1], ("none", "brightness(1)"))
        page.clock.run_for(200)
        page.wait_for_timeout(100)
        state = self._state(page)
        self.assertEqual((state["i"], state["active"], state["current"]), (6, 6, 6))
        # No poster changes its width while the pointer is in the row.
        self.assertEqual(state["widths"], [108] + [56] * 9)
        page.mouse.move(5, 890)
        page.wait_for_timeout(400)  # (the grow is a 0.28 s transition)
        self.assertEqual(self._state(page)["widths"], [56] * 6 + [108] + [56] * 3)

    def test_crossing_the_row_quickly_changes_nothing(self):
        page = self._hero()
        for k in range(1, 10):
            self._poster(page, k).hover()
            page.clock.run_for(60)
        page.mouse.move(5, 890)
        page.clock.run_for(500)
        state = self._state(page)
        self.assertEqual((state["i"], state["big"], state["active"]), (0, 0, 0))

    def test_a_click_picks_and_a_click_on_the_current_one_opens_it(self):
        page = self._hero()
        self._poster(page, 3).click()
        page.wait_for_timeout(100)
        state = self._state(page)
        self.assertEqual((state["i"], state["big"]), (3, 3))
        self.assertEqual(state["widths"][3], 108)
        self._poster(page, 3).click()
        page.wait_for_url("**/titles/preview/movie/904/**")

    def test_keyboard_moves_between_posters_and_enter_picks(self):
        page = self._hero()
        self._poster(page, 0).focus()
        page.keyboard.press("ArrowRight")
        page.keyboard.press("ArrowRight")
        focused = page.evaluate("() => document.activeElement.getAttribute('aria-label')")
        self.assertEqual(focused, "Slide 3 of 10, Hero 903")
        self.assertEqual(self._poster(page, 2).locator(".dh-p-label").evaluate("e => getComputedStyle(e).visibility"), "visible")
        self.assertEqual(self._state(page)["i"], 0)
        page.keyboard.press("Enter")
        page.wait_for_timeout(100)
        self.assertEqual(self._state(page)["i"], 2)
        self.assertEqual(self._poster(page, 2).get_attribute("aria-current"), "true")
        page.keyboard.press("Enter")
        page.wait_for_url("**/titles/preview/movie/903/**")

    def test_marking_watched_in_the_hero_shows_in_the_grid_and_back(self):
        page = self._hero()
        page.wait_for_selector(".discover-panel .discover-grid .discover-tile")
        hero = page.locator(".discover-hero-slide[data-active] .dh-acts")
        tile = page.locator('.discover-panel .discover-grid > .discover-tile[data-title-key="movie:901"]')
        hero.locator(".pa-watch").click()
        page.clock.run_for(300)
        hero.locator('[x-ref="panel"] .menu-opt:has-text("Watched now")').click()
        self.assertEqual(tile.locator(".pa-watch").get_attribute("data-state"), "watched")
        page.clock.run_for(500)
        page.wait_for_function("() => !document.querySelector('.htmx-request')")
        page.wait_for_timeout(200)
        self.assertEqual(hero.locator(".pa-watch").get_attribute("data-state"), "watched")
        self.assertEqual(tile.locator(".pa-watch").get_attribute("data-state"), "watched")
        # The grid's copy is the server's own button with its watched menu.
        self.assertEqual(tile.locator('.pa-watch ~ [x-ref="panel"] .menu-opt:has-text("Remove last watched")').count(), 1)
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile).count(), 1)
        # And back: undo from the grid's tile shows in the hero.
        page.mouse.move(5, 5)
        tile.locator(".media-card-art").hover()
        tile.locator(".pa-watch").click()
        page.clock.run_for(300)
        tile.locator('[x-ref="panel"] .menu-opt:has-text("Remove last watched")').click()
        self.assertEqual(hero.locator(".pa-watch").get_attribute("data-state"), "none")
        page.clock.run_for(500)
        page.wait_for_function("() => !document.querySelector('.htmx-request')")
        page.wait_for_timeout(200)
        self.assertEqual(hero.locator(".pa-watch").get_attribute("data-state"), "none")
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile).count(), 0)

    def test_phones_pick_the_slide_with_dots_below_the_buttons(self):
        # 0.217.0 (phone-prompt.md version 2): below 64rem a lower hero with small dots
        # takes the place of the row of posters (computers keep the row, above).
        for width, height in ((820, 1180), (390, 844), (360, 780)):
            with self.subTest(width=width):
                page = self._hero(width=width, height=height, is_mobile=True, has_touch=True)
                geo = page.evaluate("""() => { const h = document.querySelector('.discover-hero');
                    const acts = h.querySelector('.discover-hero-slide[data-active] .dh-acts');
                    const dots = [...h.querySelectorAll('.dh-dot')].map(d => d.getBoundingClientRect());
                    return {row: h.querySelector('.dh-row').getClientRects().length, n: dots.length, actsBottom: acts.getBoundingClientRect().bottom,
                            dotsTop: Math.min(...dots.map(d => d.top)), heroBottom: h.getBoundingClientRect().bottom, heights: dots.map(d => d.height),
                            heroH: h.getBoundingClientRect().height}; }""")
                self.assertEqual(geo["row"], 0, geo)
                self.assertEqual(geo["n"], 10, geo)
                self.assertGreaterEqual(geo["dotsTop"], geo["actsBottom"] - 1, geo)
                self.assertLessEqual(geo["dotsTop"], geo["heroBottom"], geo)
                self.assertTrue(all(hh >= 44 for hh in geo["heights"]), geo)
                self.assertLessEqual(geo["heroH"], 33 * 16 + 1, geo)  # lower than before
                before = self._state(page)["scrollY"]
                # A tap on a dot picks that slide; the page doesn't move.
                page.locator(".discover-hero .dh-dot").nth(8).tap()
                page.clock.run_for(400)
                page.wait_for_timeout(100)
                state = self._state(page)
                self.assertEqual(state["i"], 8)
                self.assertEqual(state["scrollY"], before)
                self.assertEqual(page.locator(".discover-hero .dh-dot").nth(8).get_attribute("aria-current"), "true")
                # A tap leaves nothing behind that stops the slides.
                page.clock.run_for(6500)
                self.assertEqual(self._state(page)["i"], 9)
                page.context.close()

    def _release(self, page, name):
        for route in self.held.pop(name):
            route.fulfill(status=200, content_type="image/svg+xml", body=_poster_svg(True))
        page.wait_for_timeout(150)
        page.clock.run_for(50)

    def test_a_click_leaves_the_slides_running(self):
        page = self._hero()
        self._poster(page, 3).click()
        page.clock.run_for(100)
        self.assertEqual(self._state(page)["i"], 3)
        page.mouse.move(5, 890)
        page.clock.run_for(6500)
        self.assertEqual(self._state(page)["i"], 4)

    def test_only_the_first_backgrounds_load_and_a_pointed_one_starts_at_once(self):
        page = self._hero()
        backdrops = lambda: sorted({m for u in self.images for m in re.findall(r"/(b9\d\d)\.jpg", u)})
        self.assertEqual(backdrops(), ["b901", "b902"])
        self._poster(page, 6).hover()
        page.clock.run_for(50)
        page.wait_for_timeout(100)
        self.assertIn("b907", backdrops())
        self.assertEqual(self._state(page)["i"], 0)

    def test_a_slow_background_keeps_the_old_slide_until_it_is_there(self):
        page = self._hero(hold=("b905", "b907", "b909"))
        # Pointed at, then clicked while its background loads: the old slide stays, then the new one
        # comes, grown (the click asked for it) although the pointer is still in the row.
        self._poster(page, 4).hover()
        page.clock.run_for(300)
        self._poster(page, 4).click()
        page.clock.run_for(300)
        state = self._state(page)
        self.assertEqual((state["i"], state["active"], state["big"]), (0, 0, 0))
        self._release(page, "b905")
        state = self._state(page)
        self.assertEqual((state["i"], state["active"], state["big"]), (4, 4, 4))
        self.assertEqual(state["widths"][4], 108)
        # Pointed at a slow one, then back at the current one: the slow one never comes.
        self._poster(page, 6).hover()
        page.clock.run_for(300)
        self._poster(page, 4).hover()
        page.clock.run_for(300)
        self._release(page, "b907")
        self.assertEqual(self._state(page)["i"], 4)
        # Pointed at a slow one, then a menu opened before it came: nothing changes under the menu.
        self._poster(page, 8).hover()
        page.clock.run_for(300)
        acts = page.locator(".discover-hero-slide[data-active] .dh-acts")
        acts.locator(".pa-list").click()
        page.clock.run_for(100)
        self._release(page, "b909")
        state = self._state(page)
        self.assertEqual((state["i"], state["active"]), (4, 4))
        self.assertEqual(acts.locator(".pa-list").get_attribute("aria-expanded"), "true")
        page.keyboard.press("Escape")

    def test_a_list_in_the_hero_shows_in_the_grid_and_back(self):
        WatchList.objects.create(profile=self.profile, name="Weekend")
        page = self._hero()
        page.wait_for_selector(".discover-panel .discover-grid .discover-tile")
        hero = page.locator(".discover-hero-slide[data-active] .dh-acts")
        tile = page.locator('.discover-panel .discover-grid > .discover-tile[data-title-key="movie:901"]')
        hero.locator(".pa-list").click()
        page.clock.run_for(300)
        hero.locator('[x-ref="panel"] [data-opt="list"]:has-text("Weekend")').click()
        self.assertEqual(tile.locator(".pa-list").get_attribute("aria-label"), "On 1 list")
        page.clock.run_for(500)
        page.wait_for_function("() => !document.querySelector('.htmx-request')")
        page.wait_for_timeout(200)
        page.keyboard.press("Escape")
        self.assertEqual(hero.locator(".pa-list").get_attribute("aria-label"), "On 1 list")
        self.assertEqual(tile.locator(".pa-list").get_attribute("aria-label"), "On 1 list")
        self.assertEqual(WatchListItem.objects.filter(watchlist__name="Weekend").count(), 1)
        # And back: off the list from the grid's tile.
        page.mouse.move(5, 5)
        tile.locator(".media-card-art").hover()
        tile.locator(".pa-list").click()
        page.clock.run_for(300)
        tile.locator('[x-ref="panel"] [data-opt="list"]:has-text("Weekend")').click()
        self.assertEqual(hero.locator(".pa-list").get_attribute("aria-label"), "Add to list")
        page.clock.run_for(500)
        page.wait_for_function("() => !document.querySelector('.htmx-request')")
        page.wait_for_timeout(200)
        self.assertEqual(hero.locator(".pa-list").get_attribute("aria-label"), "Add to list")
        self.assertEqual(WatchListItem.objects.filter(watchlist__name="Weekend").count(), 0)

    def test_tab_goes_from_the_buttons_to_the_row(self):
        page = self._hero()
        page.locator(".discover-hero-slide[data-active] .dh-trailer").focus()
        page.keyboard.press("Tab")
        self.assertEqual(page.evaluate("() => document.activeElement.getAttribute('aria-label')"), "Slide 1 of 10, Hero 901")
        page.keyboard.press("Tab")
        self.assertFalse(page.evaluate("() => !!document.activeElement.closest('.discover-hero')"))

    def test_tv_and_anime_have_the_row_too(self):
        for path in ("/tv/trending/", "/anime/trending/"):
            with self.subTest(path=path):
                page = self._hero(path=path)
                self.assertEqual(page.locator(".discover-hero .dh-p").count(), 10)
                page.context.close()


class DiscoverHeroEdgeBrowserTests(_DiscoverCase):
    """The trending row with 3 slides, with 1 (no row), long texts, a missing poster or background, animations off."""

    hero = 3

    def setUp(self):
        super().setUp()
        self.hero_results[0]["name"] = "An Extraordinarily Long Title That Goes On And On Past Any Reasonable Length"
        self.hero_results[0]["overview"] = "A very long description. " * 30
        self.hero_results[1]["poster_url"] = None
        self.hero_results[2]["backdrop_url"] = "https://image.tmdb.org/t/p/w1280/missing.jpg"

    def _hero(self, width=1440):
        page = self._page(width=width, height=900)
        page.clock.install()

        def serve(route):
            if "missing" in route.request.url:
                route.fulfill(status=404, body="")
            else:
                route.fulfill(status=200, content_type="image/svg+xml", body=_poster_svg(False))
        page.route("https://image.tmdb.org/**", serve)
        page.goto(f"{self.live_server_url}/movies/trending/")
        page.wait_for_selector(".discover-hero .discover-hero-slide")
        page.clock.run_for(500)
        page.wait_for_timeout(200)
        return page

    def test_three_slides_long_texts_and_missing_images(self):
        for width in (1024, 1440):
            with self.subTest(width=width):
                page = self._hero(width)
                self.assertEqual(page.locator(".discover-hero .dh-p").count(), 3)
                # The missing poster keeps its place, with the name.
                self.assertEqual(page.locator(".dh-p").nth(1).locator(".dh-p-missing").count(), 1)
                self.assertEqual(page.locator(".dh-p").nth(1).evaluate("e => Math.round(e.querySelector('.dh-p-art').getBoundingClientRect().height)"),
                                 page.locator(".dh-p").nth(2).evaluate("e => Math.round(e.querySelector('.dh-p-art').getBoundingClientRect().height)"))
                # The label of a long name is cut.
                label = page.locator(".dh-p").nth(0).locator(".dh-p-label b").text_content()
                self.assertLessEqual(len(label), 30)
                spots = []
                for k in range(3):
                    if k:  # (a click on the current one would open it)
                        page.locator(".dh-p").nth(k).click()
                    page.clock.run_for(400)
                    page.wait_for_timeout(100)
                    spots.append(page.evaluate("""() => { const s = document.querySelector('.discover-hero-slide[data-active]');
                        const a = s.querySelector('.dh-acts').getBoundingClientRect(); const r = document.querySelector('.dh-row').getBoundingClientRect();
                        const t = [...s.querySelectorAll('.discover-hero-body > :not(.dh-acts), .dh-acts > *')].map(e => e.getBoundingClientRect());
                        return {acts: Math.round(a.top), row: Math.round(r.top + r.height), top: Math.min(...t.map(x => x.top)),
                                textRight: Math.max(...t.map(x => x.right)), rowLeft: r.left}; }"""))
                # Nothing moves when the slide changes: the buttons and the row stay where they are.
                self.assertEqual({s["acts"] for s in spots}, {spots[0]["acts"]})
                self.assertEqual({s["row"] for s in spots}, {spots[0]["row"]})
                for s in spots:
                    self.assertGreaterEqual(s["top"], 0)
                    self.assertGreaterEqual(s["rowLeft"] - s["textRight"], 24, s)
                # A slide whose background failed still comes up.
                self.assertEqual(page.evaluate("() => Alpine.$data(document.querySelector('.discover-hero')).i"), 2)
                page.context.close()

    def test_animations_off_no_lift_and_no_moving_line(self):
        page = self._hero()
        page.locator(".dh-p").nth(1).hover()
        page.wait_for_timeout(100)
        look = page.locator(".dh-p").nth(1).evaluate("""e => [getComputedStyle(e).translate, getComputedStyle(e).transitionDuration,
            getComputedStyle(document.querySelector('.dh-p-line')).display, getComputedStyle(e.querySelector('.dh-p-label')).visibility]""")
        self.assertEqual(look, ["none", "0s", "none", "visible"])
        page.clock.run_for(400)
        self.assertEqual(page.evaluate("() => Alpine.$data(document.querySelector('.discover-hero')).i"), 1)


class DiscoverHeroOneSlideBrowserTests(_DiscoverCase):
    hero = 1

    def test_one_slide_has_no_row(self):
        page = self._page(width=1440, height=900)
        page.route("https://image.tmdb.org/**", lambda route: route.fulfill(status=200, content_type="image/svg+xml", body=_poster_svg(False)))
        page.goto(f"{self.live_server_url}/movies/trending/", wait_until="networkidle")
        page.wait_for_selector(".discover-hero .discover-hero-slide")
        self.assertEqual(page.locator(".discover-hero .dh-row").count(), 0)
        self.assertEqual(page.locator(".discover-hero .dh-acts .pa-btn").count(), 2)

class PosterTouchBrowserTests(PosterMenusBrowserTests):
    """0.213.0: posters on a phone, with a real touchscreen (no mouse): the first tap shows the buttons, the
    second opens the title; another poster or a tap elsewhere hides them; a button opens its menu, never the
    page, and the buttons stay after it closes; a finger scrolling over a poster changes nothing.
    Home, Movies, Search and a list, at 390 and 360 px, tracked and not tracked titles."""

    # (this class reuses PosterMenusBrowserTests' titles and lists, not its tests)
    test_mark_undo_and_add_to_a_list_on_every_page = None
    test_menus_open_whole_on_the_first_and_last_poster_of_a_row = None
    test_marking_a_watchlist_movie_watched_updates_its_list_button = None

    def setUp(self):
        super().setUp()
        for target, value in (
            ("tracker.integrations.tmdb.discover", lambda *a, **k: {"results": _fake_results(6, start=7001, prefix="Trend"), "page": 1, "total_pages": 1}),
            ("tracker.integrations.tmdb.search", lambda *a, **k: {"results": _fake_results(4, start=8001, prefix="Found"), "corrected_query": None}),
        ):
            patcher = patch(target, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # A second poster on the list, so "another poster takes over" is checked there too.
        WatchListItem.objects.create(watchlist=self.picks, title=self.films[3])

    _SHOWN = """t => { const a = t.querySelector('.card-actions'); return !!a && getComputedStyle(a).opacity === '1'
        && getComputedStyle(a).pointerEvents !== 'none'; }"""

    def _shown(self, tile):
        tile.page.wait_for_timeout(250)
        return tile.evaluate(self._SHOWN)

    # A spot on screen with nothing to tap on (no link, button, field or poster).
    _PLAIN_SPOT = """() => { for (let y = 70; y < innerHeight - 90; y += 13) for (let x = 3; x < innerWidth; x += 17) {
        const e = document.elementFromPoint(x, y);
        if (e && !e.closest('a, button, input, select, textarea, label, summary, [role=button], [tabindex]:not([tabindex^="-"]), [hx-get], [hx-post], [draggable=true], .discover-tile, nav, header, .dash-hero, .discover-hero')) return [x, y]; }
        return null; }"""

    def _tap_poster(self, tile):
        tile.locator(".media-card-art .poster").first.tap()

    def _menu(self, page, tile, kind):
        button = tile.locator(f".card-actions .pa-{kind}")
        url = page.url
        button.tap()
        page.wait_for_timeout(300)
        self.assertEqual(page.url, url)
        info = page.evaluate(self._OPEN_PANEL, button.element_handle())
        self.assertTrue(info["open"] and info["onScreen"], (kind, info))
        page.locator(":popover-open button[aria-label='Close']").first.tap()
        page.wait_for_timeout(300)
        self.assertFalse(page.evaluate("() => !!document.querySelector('[x-ref=\"panel\"]:popover-open')"))
        self.assertTrue(self._shown(tile), f"{kind}: the buttons went away with the menu")

    def _scroll_over(self, page, tile):
        box = tile.locator(".media-card-art").bounding_box()
        cdp = page.context.new_cdp_session(page)
        cdp.send("Input.synthesizeScrollGesture", {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2,
                                                    "yDistance": -160, "xDistance": 0, "gestureSourceType": "touch", "speed": 800})
        cdp.detach()

    PAGES = [
        ("Home", "/", ".dash-tile:has(#dash-watchlist) .discover-tile", "Menu Film 1", ".dash-tile:has(#dash-trending) .discover-tile", "Trend 7001"),
        ("Movies", "/movies/trending/", ".discover-panel .discover-grid > .discover-tile", "Menu Film 4", ".discover-panel .discover-grid > .discover-tile", "Title 2"),
        ("Search", "/search/?q=Menu+Film+3", "#sr-library-tile .discover-tile", "Menu Film 3", "section:has(#sr-tmdb) .discover-tile", "Found 8001"),
        ("List", None, ".discover-tile", "Menu Film 2", None, None),
    ]

    def _open_page(self, width, path):
        page = self._page(width, 844 if width == 390 else 780, is_mobile=True, has_touch=True)
        page.route("https://image.tmdb.org/**", lambda route: route.fulfill(status=200, content_type="image/svg+xml", body=_poster_svg(False)))
        page.goto(f"{self.live_server_url}{path}", wait_until="networkidle")
        page.wait_for_timeout(300)
        return page

    def test_taps_on_posters(self):
        for width in (390, 360):
            for name, path, tracked_sel, tracked_name, other_sel, other_name in self.PAGES:
                path = path or f"/lists/{self.picks.pk}/"
                cases = [(tracked_sel, tracked_name)] + ([(other_sel, other_name)] if other_sel else [])
                for selector, title in cases:
                    with self.subTest(width=width, page=name, title=title):
                        page = self._open_page(width, path)
                        tile = page.locator(f"{selector}:has-text('{title}')").first
                        tile.scroll_into_view_if_needed()
                        url = page.url
                        # A finger scrolling over the poster: nothing shows, nothing opens.
                        self._scroll_over(page, tile)
                        page.wait_for_timeout(300)
                        self.assertEqual(page.url, url)
                        self.assertFalse(self._shown(tile))
                        tile.scroll_into_view_if_needed()
                        # First tap: the buttons, not the page.
                        self._tap_poster(tile)
                        self.assertEqual(page.url, url)
                        self.assertTrue(self._shown(tile))
                        # Another poster takes over; a tap elsewhere hides them.
                        others = page.locator(".discover-tile").filter(has_not_text=title)
                        other = next((others.nth(i) for i in range(others.count()) if others.nth(i).is_visible()
                                      and others.nth(i).locator(".media-card-art .poster").count()), None)
                        self.assertIsNotNone(other, "no second poster on the page")
                        if other is not None:
                            other.scroll_into_view_if_needed()
                            self._tap_poster(other)
                            self.assertEqual(page.url, url)
                            self.assertTrue(self._shown(other))
                            self.assertFalse(self._shown(tile))
                            spot = page.evaluate(self._PLAIN_SPOT)
                            self.assertTrue(spot, "no plain spot to tap")
                            page.touchscreen.tap(*spot)
                            self.assertEqual(page.url, url)
                            self.assertFalse(self._shown(other))
                        tile.scroll_into_view_if_needed()
                        self._tap_poster(tile)
                        self.assertTrue(self._shown(tile))
                        # Each button opens its menu, never the page; the buttons stay after it closes.
                        self._menu(page, tile, "watch")
                        self._menu(page, tile, "list")
                        # The second tap on the same poster opens the title.
                        self._tap_poster(tile)
                        page.wait_for_url(lambda u: u != url, timeout=10000)
                        page.context.close()

class NavPillBrowserTests(_BrowserCase):
    """0.213.0: the top bar's hover fill and current-page fill glide from item to item (Animations on);
    off, they jump. The items' own fills step aside once the script runs."""

    def setUp(self):
        self.user = User.objects.create_user("browser", password="pass12345")
        self.profile = Profile.objects.create(user=self.user, display_name="Browser")
        self.client.force_login(self.user)

    _RECTS = """() => { const p = document.querySelector('.nav-pill'); const g = p.querySelector('.nav-pill-glow');
        const c = p.querySelector('.nav-pill-cur'); const cur = p.querySelector('.nav-pill-item[aria-current="page"]');
        const box = e => { const r = e.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.width)]; };
        return {glow: box(g), glowOn: g.classList.contains('is-on'), cur: box(c), curOn: c.classList.contains('is-on'),
                here: cur && box(cur), hereBg: cur && getComputedStyle(cur).backgroundColor,
                glowTime: getComputedStyle(g).transitionDuration}; }"""

    def _item(self, page, name):
        return page.locator(".nav-pill .nav-pill-item", has_text=name).first

    def _box(self, page, name):
        r = self._item(page, name).bounding_box()
        return [round(r["x"]), round(r["width"])]

    def test_fills_glide_with_animations_on(self):
        Profile.objects.filter(pk=self.profile.pk).update(animations_enabled=True)
        page = self._page(width=1440)
        page.goto(f"{self.live_server_url}/lists/", wait_until="networkidle")
        self._assert_css_loaded(page)
        state = page.evaluate(self._RECTS)
        self.assertTrue(state["curOn"])
        self.assertEqual(state["cur"], state["here"])
        self.assertEqual(state["hereBg"], "rgba(0, 0, 0, 0)")
        self.assertFalse(state["glowOn"])
        # The hover fill follows the pointer from item to item, sliding.
        self._item(page, "Calendar").hover()
        page.wait_for_timeout(400)
        state = page.evaluate(self._RECTS)
        self.assertTrue(state["glowOn"])
        self.assertEqual(state["glow"], self._box(page, "Calendar"))
        self.assertNotEqual(state["glowTime"].split(",")[0], "0s")
        self._item(page, "Lists").hover()
        page.wait_for_timeout(120)
        mid = page.evaluate(self._RECTS)["glow"]
        self.assertNotEqual(mid, self._box(page, "Lists"), "the hover fill jumped instead of sliding")
        page.wait_for_timeout(400)
        self.assertEqual(page.evaluate(self._RECTS)["glow"], self._box(page, "Lists"))
        # Out of the pill: it fades away.
        page.mouse.move(700, 600)
        page.wait_for_timeout(300)
        self.assertFalse(page.evaluate(self._RECTS)["glowOn"])
        # A new page carries on with a slide the old page started 100 ms ago (of 220): same start, same clock.
        lists = self._box(page, "Lists")
        pill_left = page.evaluate("() => { const p = document.querySelector('.nav-pill'); return p.getBoundingClientRect().left + p.clientLeft; }")
        # Date.now() held still: "100 ms ago" stays exact however long the page takes to load.
        page.clock.set_fixed_time(1_800_000_000_000)
        page.evaluate("([x, w]) => sessionStorage.setItem('spool.navFrom', JSON.stringify({x, w, t: Date.now() - 100}))", [lists[0] - pill_left, lists[1]])
        page.goto(f"{self.live_server_url}/calendar/", wait_until="commit")
        page.wait_for_function("() => document.querySelector('.nav-pill-cur')")
        early = page.evaluate("""() => { const c = document.querySelector('.nav-pill-cur');
            return [c.getAnimations().map(a => a.currentTime), Math.round(c.getBoundingClientRect().left)]; }""")
        calendar = self._box(page, "Calendar")
        # Picked up partway (well past the start), between the two items.
        self.assertEqual(len(early[0]), 1, early)
        # Past the midpoint already: it went on from 100 ms in, it didn't start again.
        self.assertLess(early[1], (calendar[0] + lists[0]) / 2, (calendar, early, lists))
        self.assertTrue(calendar[0] <= early[1] < lists[0], (calendar, early, lists))
        page.wait_for_timeout(400)
        state = page.evaluate(self._RECTS)
        self.assertEqual(state["cur"], state["here"])
        self.assertEqual(state["here"], calendar)
        # Too late (the slide is over): it just sits on its item.
        page.evaluate("([x, w]) => sessionStorage.setItem('spool.navFrom', JSON.stringify({x, w, t: Date.now() - 5000}))", [lists[0] - pill_left, lists[1]])
        page.goto(f"{self.live_server_url}/calendar/", wait_until="commit")
        page.wait_for_function("() => document.querySelector('.nav-pill-cur')")
        self.assertEqual(page.evaluate("() => document.querySelector('.nav-pill-cur').getAnimations().length"), 0)

    def test_the_current_fill_starts_moving_at_the_click(self):
        Profile.objects.filter(pk=self.profile.pk).update(animations_enabled=True)
        page = self._page(width=1440)
        page.goto(f"{self.live_server_url}/lists/", wait_until="networkidle")
        lists, calendar = self._box(page, "Lists"), self._box(page, "Calendar")

        # One frame after the click, still on the old page: its fill is already sliding toward Calendar.
        page.evaluate("""() => document.addEventListener('click', () => {
            const c = document.querySelector('.nav-pill-cur');
            requestAnimationFrame(() => { window.__early = [location.pathname, c.isConnected, c.getAnimations().length,
                getComputedStyle(c).getPropertyValue('--x')]; }); })""")
        self._item(page, "Calendar").click()
        page.wait_for_function("() => window.__early !== undefined")
        path, connected, running, x = page.evaluate("window.__early")
        self.assertEqual((path, connected), ("/lists/", True))
        self.assertGreater(running, 0)
        pill_left = page.evaluate("() => { const p = document.querySelector('.nav-pill'); return p.getBoundingClientRect().left + p.clientLeft; }")
        self.assertAlmostEqual(float(x.strip().rstrip("px")) + pill_left, calendar[0], delta=1)
        page.wait_for_function("() => location.pathname === '/calendar/'")
        page.wait_for_timeout(400)
        state = page.evaluate(self._RECTS)
        self.assertEqual(state["cur"], state["here"])
        self.assertEqual(state["here"], self._box(page, "Calendar"))

    def test_the_loading_bar_shows_for_clicks_not_for_hovers_or_parts_loading(self):
        """0.213.0: hovering Discover / Activity (which fetches their menu counts) and a page's own parts
        loading after it arrives don't run the top loading bar; a click to another page does."""
        page = self._page(width=1440)
        page.goto(f"{self.live_server_url}/lists/", wait_until="networkidle")
        watch = """() => { window.__bar = 0; const bar = document.getElementById('spool-progress-bar');
            new MutationObserver(() => { if (bar.classList.contains('opacity-100')) window.__bar += 1; })
                .observe(bar, { attributes: true, attributeFilter: ['class'] }); }"""
        page.evaluate(watch)
        with page.expect_response(lambda r: "/nav-counts" in r.url or "nav_counts" in r.url or "counts" in r.url):
            self._item(page, "Discover").hover()
        self._item(page, "Activity").hover()
        page.wait_for_timeout(400)
        self.assertEqual(page.evaluate("window.__bar"), 0, "hovering the top bar ran the loading bar")
        # A real click to another page: the bar runs.
        self._item(page, "Calendar").click()
        page.wait_for_function("() => location.pathname === '/calendar/' && window.__bar > 0")
        # The calendar's own parts load after it arrives: quiet.
        page.wait_for_load_state("networkidle")
        page.evaluate(watch)
        page.wait_for_timeout(600)
        self.assertEqual(page.evaluate("window.__bar"), 0)

    def test_fills_jump_with_animations_off(self):
        page = self._page(width=1440)
        page.goto(f"{self.live_server_url}/lists/", wait_until="networkidle")
        self._item(page, "Calendar").hover()
        page.wait_for_timeout(50)
        state = page.evaluate(self._RECTS)
        self.assertEqual(state["glowTime"].split(",")[0], "0s")
        self.assertEqual(state["glow"], self._box(page, "Calendar"))
        self.assertEqual(state["cur"], state["here"])


class TopVeilBrowserTests(_BrowserCase):
    """0.213.0 (navbar-blur-prompt.md): the top bar never turns solid; a soft blur behind it comes in with
    the scroll (eased, over 260px on pages with a big picture, 64px elsewhere) and goes the same way.
    The opacity sits on each layer, never on the parent; a row pinned under the bar makes the layer
    taller and sits above it; clicks go through; no blur -> a stronger tint; the system's reduced
    transparency is ignored (0.213.1); short screens -> no layer."""

    def setUp(self):
        self.user = User.objects.create_user("browser", password="pass12345")
        self.profile = Profile.objects.create(user=self.user, display_name="Browser")
        self.show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024)
        self.client.force_login(self.user)

    _STATE = """() => { const v = document.querySelector('.top-veil'); const h = document.querySelector('.app-header');
        const layers = [...v.children].map(i => getComputedStyle(i));
        return {off: v.classList.contains('is-off'), p: parseFloat(v.style.getPropertyValue('--p') || '0'),
                parent: getComputedStyle(v).opacity, layers: layers.map(s => s.opacity), shown: layers.map(s => s.display),
                tint: layers[layers.length - 1].backgroundColor, height: Math.round(v.getBoundingClientRect().height),
                bar: h.offsetHeight, display: getComputedStyle(v).display,
                pinned: parseFloat(v.style.getPropertyValue('--veil-pinned') || '0')}; }"""

    def _veil_page(self, **kw):
        # The test browser follows this machine's own Windows setting ("Transparency
        # effects"); set the plain case explicitly so the result never depends on it.
        # (0.213.1: the setting is ignored anyway, see the test below.)
        page = self._page(**kw)
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-transparency", "value": "no-preference"}]})
        return page

    def _at(self, page, y):
        page.evaluate("y => window.scrollTo(0, y)", y)
        page.wait_for_timeout(120)
        return page.evaluate(self._STATE)

    def _long(self, page):
        page.evaluate("() => { document.body.style.minHeight = '5000px'; }")

    def test_it_comes_in_with_the_scroll_and_goes_the_same_way(self):
        smooth = lambda t: t * t * (3 - 2 * t)
        for width in (1440, 390):
            with self.subTest(width=width):
                page = self._veil_page(width=width)
                page.goto(f"{self.live_server_url}/titles/{self.show.pk}/", wait_until="networkidle")
                self._assert_css_loaded(page)
                self._long(page)
                top = self._at(page, 0)
                self.assertTrue(top["off"])
                self.assertEqual(top["p"], 0)
                seen = []
                for y in (0, 70, 130, 200, 300, 600):
                    s = self._at(page, y)
                    self.assertAlmostEqual(s["p"], smooth(min(1, y / 260)), places=2)
                    # On each layer, never on the parent.
                    self.assertEqual(s["parent"], "1")
                    self.assertTrue(all(abs(float(o) - s["p"]) < 0.002 for o in s["layers"]), s)
                    # (On this short test page the tabs pin under the bar on a phone: the layer
                    # grows by what of them is pinned, checked on its own in the next test.)
                    self.assertEqual(s["height"], s["bar"] + s["pinned"] + 82)
                    seen.append(s["p"])
                self.assertEqual(seen, sorted(seen))
                # Back up: the same way down to nothing.
                self.assertAlmostEqual(self._at(page, 130)["p"], 0.5, places=2)
                self.assertTrue(self._at(page, 0)["off"])
                # Clicks just below the bar reach the page, not the layer.
                self._at(page, 600)
                hit = page.evaluate("""() => { const b = document.querySelector('.app-header').getBoundingClientRect().bottom;
                    const e = document.elementFromPoint(innerWidth / 2, b + 30); return e && !e.closest('.top-veil'); }""")
                self.assertTrue(hit)
                # A plain page: over the first 64px.
                page.goto(f"{self.live_server_url}/history/", wait_until="networkidle")
                self._long(page)
                self.assertAlmostEqual(self._at(page, 32)["p"], 0.5, places=2)
                self.assertEqual(self._at(page, 200)["p"], 1)
                page.close()

    def test_pinned_tabs_sit_above_it_and_make_it_taller(self):
        page = self._veil_page(width=1440)
        page.goto(f"{self.live_server_url}/titles/{self.show.pk}/", wait_until="networkidle")
        # The tabs pin only while their section lasts: make it long.
        page.evaluate("() => { document.querySelector('.title-tabs').parentElement.style.minHeight = '5000px'; }")
        tabs = page.locator(".title-tabs")
        page.evaluate("() => { const t = document.querySelector('.title-tabs'); window.scrollTo(0, t.getBoundingClientRect().top + scrollY + 400); }")
        page.wait_for_timeout(200)
        s = page.evaluate(self._STATE)
        box = tabs.bounding_box()
        self.assertLessEqual(abs(box["y"] - s["bar"]), 1, "the tabs are not pinned under the bar")
        self.assertEqual(s["height"], round(box["y"] + box["height"]) + 82)
        self.assertEqual(tabs.evaluate("e => getComputedStyle(e).backgroundColor"), "rgba(0, 0, 0, 0)")
        self.assertGreater(int(tabs.evaluate("e => getComputedStyle(e).zIndex")), 25)
        # Scrolled back above where they pin: the layer is its own height again.
        page.evaluate("() => window.scrollTo(0, 300)")
        page.wait_for_timeout(200)
        s = page.evaluate(self._STATE)
        self.assertEqual(s["height"], s["bar"] + 82)

    def test_the_system_reduce_transparency_is_ignored_and_short_screens(self):
        # 0.213.1: like reduced motion, the system's "reduce transparency" (Windows:
        # Transparency effects off) no longer turns the bar solid - the blur shows as usual.
        page = self._page(width=1440)
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-transparency", "value": "reduce"}]})
        page.goto(f"{self.live_server_url}/history/", wait_until="networkidle")
        self.assertTrue(page.evaluate("() => matchMedia('(prefers-reduced-transparency: reduce)').matches"))
        self._long(page)
        s = self._at(page, 300)
        self.assertEqual(s["shown"], ["block"] * 3)
        self.assertEqual(s["layers"], ["1"] * 3)
        self.assertEqual(s["tint"], "rgba(17, 17, 18, 0.72)")
        self.assertEqual(s["height"], s["bar"] + 82)
        self.assertNotEqual(page.locator(".top-veil > i").first.evaluate("e => getComputedStyle(e).backdropFilter"), "none")
        page.goto(f"{self.live_server_url}/titles/{self.show.pk}/", wait_until="networkidle")
        self._long(page)
        s = self._at(page, 130)
        self.assertAlmostEqual(s["p"], 0.5, places=2)
        self.assertEqual(s["shown"], ["block"] * 3)
        page.close()
        page = self._page(width=900, height=480)
        page.goto(f"{self.live_server_url}/history/", wait_until="networkidle")
        self._long(page)
        self.assertEqual(self._at(page, 300)["display"], "none")


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class PhoneSheetBrowserTests(_BrowserCase):
    """0.216.0 (phone-prompt.md version 1): below 64rem every menu, dropdown and
    popup opens as the one bottom sheet. Every menu button on every page is
    opened at 390 and 360 and its sheet measured; then the ways to close one,
    the bar, the search screen and the rows that used to scroll sideways."""

    PAGES = ("/", "/movies/trending/", "/search/?q=star", "/lists/", "/lists/{list}/", "/titles/{movie}/", "/titles/{show}/",
             "/titles/{show}/episode/1/2/", "/stats/", "/stats/?section=when", "/stats/?section=titles", "/stats/?section=taste",
             "/stats/?section=household", "/stats/?section=badges", "/profile/{maja}/stats/", "/history/", "/profile/{maja}/history/",
             "/calendar/", "/activity/", "/badges/", "/badges/category/movies/", "/notifications/all/", "/settings/",
             "/settings/?tab=preferences", "/settings/?tab=security", "/settings/?tab=backups", "/settings/?tab=logs")

    # Every button that opens something (the same search as the 8202 menu run).
    FIND = """() => [...document.querySelectorAll('button[aria-haspopup], button[aria-expanded], .dd-btn, .ui-picker-input')]
      .filter(b => { const r = b.getBoundingClientRect(); const s = getComputedStyle(b);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && !b.closest('[aria-hidden=true], .dock-bar, #sq-root, .is-sheet, .rowdd-hidden'); })
      .map((b, i) => { b.dataset.probe = i; return i; })"""

    # Whatever is open now: every sheet, and anything that looks like a menu but is not one.
    OPEN = """() => { const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
        return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none' && +s.opacity > 0.05; };
      const sheets = [...document.querySelectorAll('.is-sheet')].filter(vis).map(e => {
        const box = e.matches('dialog') ? (e.querySelector('.is-sheet-box') || e) : e; const r = box.getBoundingClientRect();
        const tab = document.querySelector('.dock-bar .dock-tab'); const t = tab && tab.getBoundingClientRect();
        const hit = t && document.elementFromPoint(t.left + t.width / 2, t.top + t.height / 2);
        return {cls: String(e.className).slice(0, 50), left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                role: e.getAttribute('role') || (e.matches('dialog') ? 'dialog' : null), handle: !!e.querySelector('.sheet-handle'),
                barCovered: !hit || !hit.closest('.dock-bar')}; });
      const loose = [...document.querySelectorAll(':popover-open, .spool-popover-open, dialog[open], [role=menu], [role=listbox], [x-ref=panel], .menu-surface')]
        .filter(vis).filter(e => !e.closest('.is-sheet') && !e.querySelector('.is-sheet') && !e.closest('.dock-bar, #sq-root, .dd'))
        .map(e => String(e.className).slice(0, 60));
      return {sheets, loose, w: innerWidth, h: innerHeight, sw: document.scrollingElement.scrollWidth,
              locked: document.documentElement.classList.contains('sheet-lock')}; }"""

    def setUp(self):
        from . import tests as unit_tests

        self.user = User.objects.create_user("phone216", password="pass12345")
        self.profile = Profile.objects.create(user=self.user, display_name="Aljaz")
        self.maja = Profile.objects.create(user=User.objects.create_user("maja216", password="pass12345"), display_name="Maja")
        self.client.force_login(self.user)
        now = timezone.now()
        self.movie = Title.objects.create(media_type=MediaType.MOVIE, name="Star Harbor", year=2024, runtime_minutes=101,
                                          external_ids={"tmdb": "11", "tmdb_kind": "movie"})
        self.show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2023,
                                         external_ids={"tmdb": "12", "tmdb_kind": "tv"})
        for i in range(6):
            ep, _ = Episode.objects.get_or_create(title=self.show, season=1, episode=i + 1, defaults={"runtime_minutes": 40})
            WatchEvent.objects.create(profile=self.profile, title=self.show, episode=ep, watched_at=now - timedelta(days=i, hours=2))
        WatchEvent.objects.create(profile=self.profile, title=self.movie, watched_at=now - timedelta(days=9), user_rating=8)
        WatchEvent.objects.create(profile=self.maja, title=self.movie, watched_at=now - timedelta(hours=5), user_rating=9)
        self.list = WatchList.objects.create(profile=self.profile, name="Weekend")
        for t in (self.movie, self.show):
            WatchListItem.objects.create(watchlist=self.list, title=t)

        details = {**unit_tests.TitleTilesBase.details("tv"), "name": "Kestrel Point", "number_of_seasons": 1,
                   "number_of_episodes": 6, "seasons": [(1, 6)], "last_episode_to_air": {"season_number": 1}, "episode_runtime": 40}
        targets = [(f"tracker.integrations.tmdb.{name}", {"return_value": default, "create": True}) for name, default in (
            ("get_director", None), ("get_directors", []), ("get_watch_providers", []), ("get_credits", []),
            ("get_similar", []), ("get_backdrops", []), ("get_trailer", None), ("get_keywords", []),
            ("get_recommendations", []))]
        targets += [
            ("tracker.integrations.tmdb.get_full_details", {"return_value": details}),
            ("tracker.integrations.tmdb.get_tv_details", {"return_value": {"number_of_episodes": 6, "episode_run_time": 40,
                                                                           "seasons": [{"season_number": 1, "episode_count": 6}]}}),
            ("tracker.integrations.tmdb.get_season_details", {"return_value": {"episodes": []}}),
            ("tracker.integrations.tmdb.search", {"return_value": {"results": []}}),
            ("tracker.integrations.tmdb.discover_by_decades", {"side_effect": lambda *a, **k: {"results": _fake_results(24), "page": 1, "total_pages": 1}}),
            ("tracker.integrations.tmdb.hero_titles", {"side_effect": lambda *a, **k: []}),
            ("tracker.integrations.tmdb.genres", {"side_effect": lambda *a, **k: []}),
            ("tracker.completion._backfill_episode_runtimes", {"return_value": None}),
            ("tracker.views._media_gallery_context", {"return_value": {"trailer": None, "gallery_items": [], "gallery_image_urls": []}}),
            ("tracker.views._dispatch_sync_task_safely", {}),
        ]
        for target, kwargs in targets:
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        from django.core.cache import cache
        cache.clear()

    def _path(self, p):
        return p.format(list=self.list.pk, movie=self.movie.pk, show=self.show.pk, maja=self.maja.pk)

    def _phone(self, width=390, height=844):
        return self._page(width=width, height=height, has_touch=True, is_mobile=True)

    def _go(self, page, path):
        page.goto(f"{self.live_server_url}{path}", wait_until="networkidle")
        page.add_style_tag(content="*{animation-duration:1ms!important;transition-duration:1ms!important}")
        page.wait_for_timeout(250)

    def _top_sheets(self, page):
        return page.evaluate(self.OPEN)

    def _menus(self, width, height, reopen=True):
        """Open every menu button on every page, one at a time (page reloaded for each)."""
        from urllib.parse import urlsplit

        page = self._phone(width, height)
        page.route("https://image.tmdb.org/**", lambda r: r.fulfill(status=200, content_type="image/svg+xml", body=_poster_svg(False)))
        opened, kinds = 0, set()
        for raw in self.PAGES:
            path = self._path(raw)
            self._go(page, path)
            if raw == "/":
                self._assert_css_loaded(page)
            for i in page.evaluate(self.FIND):
                with self.subTest(size=(width, height), page=raw, trigger=i):
                    self._go(page, path)
                    page.evaluate(self.FIND)
                    btn = page.locator(f"[data-probe='{i}']")
                    if not btn.count():
                        continue
                    info = btn.evaluate("""b => ({label: (b.getAttribute('aria-label') || b.textContent).trim().replace(/\\s+/g, ' ').slice(0, 40),
                        menu: b.hasAttribute('aria-haspopup') || b.matches('.dd-btn, .ui-picker-input'), poster: !!b.closest('.discover-tile, .poster-card')})""")
                    where = (width, height, raw, info["label"])
                    btn.scroll_into_view_if_needed()
                    if info["poster"]:
                        # A poster's buttons show after a first tap on the poster, as on a phone.
                        tile = btn.locator("xpath=ancestor::*[contains(@class,'discover-tile') or contains(@class,'poster-card')][1]")
                        tile.evaluate("t => t.scrollIntoView({block: 'center'})")
                        page.wait_for_timeout(100)
                        box = tile.bounding_box()
                        page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] * 0.3)
                        page.wait_for_timeout(250)
                        self.assertEqual(urlsplit(page.url).path, path.split("?")[0], ("the first tap on a poster left the page", where))
                        btn.scroll_into_view_if_needed()
                    btn.tap()
                    page.wait_for_timeout(450)
                    state = self._top_sheets(page)
                    # Nothing opens beside its button any more, and the page never scrolls sideways.
                    self.assertEqual(state["loose"], [], where)
                    self.assertLessEqual(state["sw"], width, ("page scrolls sideways", where))
                    if not state["sheets"]:
                        # Only a "See all" or a fold (no aria-haspopup) may open nothing.
                        self.assertFalse(info["menu"], ("a menu button opened no sheet", where))
                        continue
                    opened += 1
                    kinds.add(state["sheets"][-1]["cls"])
                    self._assert_sheet(state, width, height, where)
                    url = page.url
                    for attempt in range(2 if reopen else 1):
                        if attempt:
                            # The same button opens it again (its own open/closed flag was reset).
                            btn.tap()
                            page.wait_for_timeout(450)
                            self.assertEqual(len(self._top_sheets(page)["sheets"]), 1, ("did not open a second time", where))
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(500)
                        after = self._top_sheets(page)
                        self.assertEqual(after["sheets"], [], ("Escape left it open", where))
                        self.assertFalse(after["locked"], where)
                        self.assertEqual(page.url, url, where)
                        self.assertTrue(btn.evaluate("b => b === document.activeElement || b.contains(document.activeElement)"),
                                        ("focus did not come back", where))
        page.close()
        return opened, kinds

    def _assert_sheet(self, state, width, height, where):
        s = state["sheets"][-1]
        self.assertGreaterEqual(s["left"], -0.5, where)
        self.assertLessEqual(s["right"], width + 0.5, where)
        self.assertLessEqual(s["bottom"], height + 0.5, where)
        self.assertGreaterEqual(s["top"], height * 0.15 - 1, ("taller than 85%", where))
        self.assertTrue(s["barCovered"], ("the bar shows over the sheet", where))
        self.assertEqual(s["role"], "dialog", where)
        self.assertTrue(s["handle"], where)
        self.assertTrue(state["locked"], where)

    def test_every_menu_on_every_page_opens_as_a_sheet_inside_the_screen(self):
        for width in (390, 360):
            opened, kinds = self._menus(width, 844 if width == 390 else 780)
            # The pages' menus (sort, filters, Watched, Add to list, Viewing, Compare, dates, row menus...).
            self.assertGreaterEqual(opened, 30, width)
            self.assertTrue(any("dd-pop" in k for k in kinds) and any("row-dd-menu" in k for k in kinds), kinds)

    def test_every_menu_fits_a_phone_on_its_side(self):
        for width, height in ((844, 390), (800, 360)):
            opened, _ = self._menus(width, height, reopen=False)
            self.assertGreaterEqual(opened, 30, (width, height))

    def _open_you(self, page):
        page.locator(".dock-bar button", has_text="You").tap()
        page.wait_for_timeout(450)
        self.assertEqual(len(self._top_sheets(page)["sheets"]), 1)

    def test_back_outside_tap_and_swipe_close_the_sheet_and_stay_on_the_page(self):
        page = self._phone()
        self._go(page, "/lists/")
        url = page.url
        # Back closes the sheet, not the page.
        self._open_you(page)
        page.go_back()
        page.wait_for_timeout(500)
        self.assertEqual(self._top_sheets(page)["sheets"], [])
        self.assertEqual(page.url, url)
        # A tap outside closes it, and does not reach the link under it.
        self._open_you(page)
        page.touchscreen.tap(195, 60)
        page.wait_for_timeout(500)
        self.assertEqual(self._top_sheets(page)["sheets"], [])
        self.assertEqual(page.url, url)
        # A swipe down from the handle.
        self._open_you(page)
        h = page.locator(".is-sheet .sheet-handle").bounding_box()
        x, y = h["x"] + h["width"] / 2, h["y"] + h["height"] / 2
        cdp = page.context.new_cdp_session(page)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        for step in range(1, 9):
            cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y + step * 25}]})
            page.wait_for_timeout(16)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        page.wait_for_timeout(600)
        self.assertEqual(self._top_sheets(page)["sheets"], [])
        self.assertEqual(page.url, url)
        # After all that, one Back still leaves the page as usual (no stale entries left behind).
        self._go(page, "/stats/")
        page.go_back()
        page.wait_for_url(url)
        # And a link inside a sheet goes where it says.
        self._open_you(page)
        page.locator(".is-sheet a.you-tile", has_text="History").tap()
        page.wait_for_url(f"{self.live_server_url}/history/")
        self.assertEqual(self._top_sheets(page)["sheets"], [])

    def test_back_steps_out_of_nested_sheets_one_at_a_time(self):
        quiet = Title.objects.create(media_type=MediaType.MOVIE, name="Quiet Hours", year=2025, runtime_minutes=95,
                                     external_ids={"tmdb": "13", "tmdb_kind": "movie"})
        page = self._phone()
        self._go(page, "/")
        # Household, then a person's popup from it (the sheet hands over to the popup).
        self._go(page, "/lists/")
        url = page.url
        page.locator(".dock-bar button", has_text="Household").tap()
        page.wait_for_selector("#household-sheet-rows .hhs-row")
        page.wait_for_timeout(300)
        page.locator("#household-sheet-rows .hhs-row").first.tap()
        page.wait_for_selector("#profile_popup_modal[open]")
        page.wait_for_timeout(500)
        state = self._top_sheets(page)
        self.assertEqual(len(state["sheets"]), 1, state)
        self._assert_sheet(state, 390, 844, "profile popup")
        page.go_back()
        page.wait_for_timeout(500)
        self.assertEqual(self._top_sheets(page)["sheets"], [])
        self.assertEqual(page.url, url)
        page.go_back()
        page.wait_for_url(f"{self.live_server_url}/")
        # Mark watched, then its date picker on top: Back closes one at a time.
        self._go(page, f"/titles/{quiet.pk}/")
        url = page.url
        page.locator("button[aria-haspopup]:visible", has_text="Mark watched").first.tap()
        page.wait_for_timeout(450)
        self.assertEqual(len(self._top_sheets(page)["sheets"]), 1)
        page.locator(".is-sheet button", has_text="Other date").tap()
        page.wait_for_timeout(300)
        page.locator(".is-sheet .ui-picker-input:visible").first.tap()
        page.wait_for_timeout(450)
        state = self._top_sheets(page)
        self.assertEqual(len(state["sheets"]), 2, state)
        self._assert_sheet(state, 390, 844, "date picker")
        page.go_back()
        page.wait_for_timeout(500)
        self.assertEqual(len(self._top_sheets(page)["sheets"]), 1)
        self.assertEqual(page.url, url)
        page.go_back()
        page.wait_for_timeout(500)
        self.assertEqual(self._top_sheets(page)["sheets"], [])
        self.assertEqual(page.url, url)
        page.go_back()
        page.wait_for_url(f"{self.live_server_url}/")

    def test_the_page_behind_does_not_scroll(self):
        page = self._phone()
        self._go(page, "/stats/")
        self._open_you(page)
        page.mouse.wheel(0, 600)
        page.wait_for_timeout(300)
        self.assertEqual(page.evaluate("scrollY"), 0)

    def _lit(self, page):
        return page.evaluate("() => [...document.querySelectorAll('.dock-bar .dock-tab.is-active')].map(t => t.querySelector('span:last-child').textContent.trim())")

    def test_one_bar_item_lit_also_while_search_or_a_sheet_is_open(self):
        page = self._phone()
        self._go(page, "/lists/")
        self.assertEqual(self._lit(page), ["You"])
        page.locator(".dock-bar button", has_text="Household").tap()
        page.wait_for_timeout(500)
        self.assertEqual(self._lit(page), ["Household"])
        self.assertIn("Maja", page.locator("#household-sheet-rows").inner_text())
        self.assertIn("Rated Star Harbor 9", page.locator("#household-sheet-rows").inner_text())
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
        self.assertEqual(self._lit(page), ["You"])
        page.locator(".dock-bar button", has_text="Search").tap()
        page.wait_for_timeout(400)
        self.assertEqual(self._lit(page), ["Search"])
        # The bell is at the top right now.
        bell = page.locator(".app-header a[href='/notifications/all/']:visible").bounding_box()
        self.assertGreater(bell["x"], 390 / 2)

    def test_search_shows_results_while_typing(self):
        # Before 0.216.0 "star" showed nothing until Enter: the phone bar was a plain form.
        page = self._phone()
        self._go(page, "/")
        page.locator(".dock-bar button", has_text="Search").tap()
        page.keyboard.type("star")
        page.wait_for_selector("#sq-root .sq-row", timeout=5000)
        panel = page.locator("#sq-root .sq-panel")
        self.assertIn("In your library", panel.inner_text())
        self.assertIn("Star Harbor", panel.inner_text())
        box = panel.bounding_box()
        self.assertEqual((box["x"], box["width"]), (0, 390))
        self.assertEqual(page.url, f"{self.live_server_url}/")
        page.go_back()
        page.wait_for_timeout(400)
        self.assertFalse(panel.is_visible())
        self.assertEqual(page.url, f"{self.live_server_url}/")

    def test_named_regressions_person_popup_and_dropdowns_into_the_bar(self):
        # 0.215.3 at 390: the Viewing menu on someone's Stats opened 26px off the left
        # edge; the sort and filter menus on Lists, a list, History, Stats and Activity
        # opened down into the bottom bar.
        page = self._phone()
        for raw, button in (("/profile/{maja}/stats/", ".vh-menu-btn"), ("/lists/", ".dd-btn"), ("/lists/{list}/", ".dd-btn"),
                            ("/history/", ".dd-btn"), ("/stats/?section=household", ".cmp-pill-button"), ("/activity/", ".dd-btn")):
            with self.subTest(page=raw):
                self._go(page, self._path(raw))
                btn = page.locator(f"{button}:visible").first
                if not btn.count():
                    self.fail(f"no {button} on {raw}")
                btn.scroll_into_view_if_needed()
                btn.tap()
                page.wait_for_timeout(450)
                state = self._top_sheets(page)
                self.assertEqual(len(state["sheets"]), 1, state)
                s = state["sheets"][0]
                self.assertGreaterEqual(s["left"], -0.5)
                self.assertTrue(s["barCovered"])

    def test_rows_never_scroll_sideways_and_long_rows_fade(self):
        for width in (390, 360):
            page = self._phone(width)
            for raw in self.PAGES:
                with self.subTest(width=width, page=raw):
                    self._go(page, self._path(raw))
                    bad = page.evaluate("""() => [...document.querySelectorAll('.seg, .tabs-line, .discover-tabs, .st-jump, .bdg-nav, .ntf-cats, .cw-pills, .tl-tabs')]
                        .filter(e => e.offsetParent && !e.closest('.rowdd-hidden') && !e.classList.contains('rowdd-hidden') && e.scrollWidth > e.clientWidth + 1)
                        .map(e => e.className)""")
                    self.assertEqual(bad, [])
                    self.assertLessEqual(page.evaluate("document.scrollingElement.scrollWidth"), width)
            # A row that does scroll (cast, posters) fades at its right end, and not once scrolled to the end.
            self._go(page, self._path("/titles/{show}/"))
            fades = page.evaluate("""() => [...document.querySelectorAll('[data-hfade]')].filter(e => e.offsetParent)
                .map(e => [e.dataset.hfade, getComputedStyle(e).maskImage || getComputedStyle(e).webkitMaskImage])""")
            for value, mask in fades:
                if value:
                    self.assertIn("gradient", mask)
                    self.assertEqual(page.evaluate("() => getComputedStyle(document.querySelector('[data-hfade]')).pointerEvents"), "auto")

    # Everything tappable in view: is a 44x44 box around its middle its own?
    # Probing the hit test counts ::before/::after hit areas, and finds a
    # neighbour that would take the tap. Exempt (WCAG 2.5.8's own exceptions):
    # links inside running text, and the heatmap's day cells.
    AUDIT44 = r"""() => {
      const out = [];
      const sel = 'a[href], button, [role=button], [role=option], [role=tab], input:not([type=hidden]), select, summary, label[for]';
      const skip = (e) => e.closest('.heat-grid, .sr-only, [aria-hidden=true], .rowdd-hidden, .spool-tooltip, [inert], .dock-bar .dock-tab-search-key');
      const inText = (e) => {
        if (e.tagName !== 'A' || !/^inline/.test(getComputedStyle(e).display)) return false;
        const p = e.parentElement;
        return !!p && (p.textContent || '').trim().length > (e.textContent || '').trim().length + 3;
      };
      const head = document.querySelector('.app-header'), dock = document.querySelector('.dock-bar');
      const top = head && getComputedStyle(head).position === 'fixed' ? head.getBoundingClientRect().bottom : 0;
      const bottom = dock && dock.offsetParent ? dock.getBoundingClientRect().top : innerHeight;
      const sheetOpen = !!document.querySelector('.is-sheet');
      for (const e of document.querySelectorAll(sel)) {
        const r = e.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) continue;
        const s = getComputedStyle(e);
        if (s.visibility === 'hidden' || +s.opacity === 0 || s.pointerEvents === 'none') continue;
        if (skip(e) || inText(e)) continue;
        if (e.matches('label[for]')) { const i = document.getElementById(e.htmlFor); if (i && i.getBoundingClientRect().height >= 43.5) continue; }
        if (e.labels && [...e.labels].some(l => l.getBoundingClientRect().height >= 43.5 && l.getBoundingClientRect().width >= 43.5)) continue;
        if (sheetOpen && !e.closest('.is-sheet')) continue;
        const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
        const fixed = !!e.closest('.app-header, .dock-bar, .is-sheet');
        if (!fixed && (cy < top + 24 || cy > bottom - 24)) continue;
        if (cy < 22 || cy > innerHeight - 22 || cx < 0 || cx > innerWidth) continue;
        const mine = (x, y) => { const h = document.elementFromPoint(x, y); return !!h && (e.contains(h) || (e.matches('label, input') && h.closest('label') === e.closest('label') && !!h.closest('label'))); };
        if (!mine(cx, cy)) continue;  // covered here: looked at where it shows
        const okX = r.width >= 43.5 || (mine(cx - 21.5, cy) && mine(cx + 21.5, cy));
        const okY = r.height >= 43.5 || (mine(cx, cy - 21.5) && mine(cx, cy + 21.5));
        if (okX && okY) continue;
        const label = (e.getAttribute('aria-label') || e.textContent || e.getAttribute('placeholder') || e.name || '').trim().replace(/\s+/g, ' ').slice(0, 24);
        out.push(`${e.tagName.toLowerCase()}.${String(e.className).split(' ').filter(c => c && !c.includes(':')).slice(0, 2).join('.')} "${label}" ${Math.round(r.width)}x${Math.round(r.height)}`);
      }
      return out;
    }"""

    def _small_targets(self, page):
        found, y = set(), 0
        height = page.evaluate("document.scrollingElement.scrollHeight")
        while y < height:
            page.evaluate(f"window.scrollTo(0, {y})")
            page.wait_for_timeout(80)
            found.update(page.evaluate(self.AUDIT44))
            y += 500
        return found

    def test_everything_tappable_is_at_least_44px(self):
        report = {}
        for width in (390, 360):
            page = self._phone(width, 844 if width == 390 else 780)
            page.route("https://image.tmdb.org/**", lambda r: r.fulfill(status=200, content_type="image/svg+xml", body=_poster_svg(False)))
            for raw in self.PAGES:
                self._go(page, self._path(raw))
                small = self._small_targets(page)
                # And inside each sheet: the bar's You and Household, and the first row menu.
                if raw in ("/", "/stats/"):
                    for opener in (".dock-bar button:has-text('You')", ".dock-bar button:has-text('Household')", ".row-dd"):
                        loc = page.locator(f"{opener} >> visible=true").first
                        if loc.count():
                            page.evaluate("window.scrollTo(0, 0)")
                            loc.tap()
                            page.wait_for_timeout(500)
                            small.update(page.evaluate(self.AUDIT44))
                            page.keyboard.press("Escape")
                            page.wait_for_timeout(400)
                if small:
                    report[(width, raw)] = sorted(small)
            page.close()
        self.assertEqual(report, {}, "\n".join(f"{k}: {v}" for k, v in report.items()))

    def test_computers_keep_their_menus_beside_the_button(self):
        page = self._page(width=1440)
        self._go(page, "/lists/")
        page.locator(".dd-btn:visible").first.click()
        page.wait_for_timeout(400)
        self.assertEqual(self._top_sheets(page)["sheets"], [])
        self.assertEqual(page.locator(".sheet-handle").count(), 0)
        self.assertEqual(page.locator(".dock-bar:visible").count(), 0)


def _fake_discover_page(*a, **k):
    """214 results in pages of item_count (40 by default), numbered on from page to page."""
    n = k.get("item_count") or 40
    page = k.get("page", 1)
    start = (page - 1) * n + 1
    return {"results": _fake_results(max(0, min(n, 215 - start)), start=start), "page": page, "total_pages": -(-214 // n), "total_results": 214}


class PhoneV2DiscoverBrowserTests(_DiscoverCase):
    """0.217.0 (phone-prompt.md version 2), Movies/TV/Anime on phones: a lower
    hero with dots, one row of buttons, every filter in one sheet with "Show
    214 movies", three across with the year and the score, Load more in full
    rows, and back to the same place. Computers keep their pages."""

    hero = 5

    def setUp(self):
        super().setUp()
        patcher = patch("tracker.integrations.tmdb.discover_by_decades", side_effect=_fake_discover_page)
        patcher.start()
        self.addCleanup(patcher.stop)

    SHOWN = "() => [...document.querySelectorAll('#discover-grid > *')].filter(t => getComputedStyle(t).display !== 'none').length"

    def _phone(self, width=390):
        page = self._discover(width=width, height=844 if width == 390 else 780, is_mobile=True, has_touch=True)
        page.add_style_tag(content="*{animation-duration:1ms!important;transition-duration:1ms!important}")
        return page

    def _more(self, page):
        before = page.evaluate("document.getElementById('discover-more').dataset.page")
        page.locator("#discover-more button").scroll_into_view_if_needed()
        page.locator("#discover-more button").tap()
        page.wait_for_function(f"document.getElementById('discover-more').dataset.page !== '{before}'")
        page.wait_for_timeout(300)

    def test_one_row_of_buttons_and_full_rows_of_three(self):
        for width in (390, 360):
            with self.subTest(width=width):
                page = self._phone(width)
                bar = page.evaluate("""() => [...document.querySelectorAll('.discover-toolbar button')]
                    .filter(b => b.getClientRects().length && getComputedStyle(b).visibility !== 'hidden' && !b.closest('.rowdd-hidden, .menu-surface'))
                    .map(b => { const r = b.getBoundingClientRect(); return {t: (b.innerText.trim() || b.getAttribute('aria-label')), top: r.top, left: r.left, right: r.right, h: r.height}; })""")
                self.assertEqual([b["t"] for b in bar][:2], ["Movies", "Trending"], bar)
                self.assertEqual(len(bar), 3, bar)
                self.assertLess(max(b["top"] for b in bar) - min(b["top"] for b in bar), 2, bar)  # one row
                self.assertLessEqual(max(b["right"] for b in bar), width - 15, bar)
                self.assertTrue(all(b["h"] >= 44 for b in bar), bar)
                self.assertEqual(page.locator(".discover-title").evaluate("e => e.getBoundingClientRect().width"), 1)
                # Three across, rows full while there is more, the year and the score never cut off.
                self.assertEqual(page.evaluate(self.SHOWN), 39)
                lefts = page.evaluate("() => new Set([...document.querySelectorAll('#discover-grid > *')].filter(t => t.offsetParent).map(t => Math.round(t.getBoundingClientRect().left))).size")
                self.assertEqual(lefts, 3)
                metas = page.evaluate("""() => [...document.querySelectorAll('.tile-phone-meta')].filter(m => m.offsetParent)
                    .map(m => [m.innerText.replace(/\\s+/g, ' ').trim(), m.scrollWidth <= m.clientWidth + 0.5])""")
                self.assertTrue(metas and all(ok for _, ok in metas), metas[:3])
                self.assertEqual(metas[0][0], "2024 \u2605 7.0")
                self.assertFalse(page.locator(".discover-pages").is_visible())
                self._more(page)
                self.assertEqual(page.evaluate(self.SHOWN), 78)
                for _ in range(4):
                    self._more(page)
                # The last page: everything shows (214 here) and Load more is gone.
                self.assertEqual(page.evaluate(self.SHOWN), 214)
                self.assertEqual(page.locator("#discover-more button").count(), 0)
                self.assertLessEqual(page.evaluate("document.scrollingElement.scrollWidth"), width)

    def test_back_to_the_same_place(self):
        page = self._phone()
        self._more(page)
        page.locator("#discover-grid > *").nth(60).evaluate("t => t.scrollIntoView({block: 'center'})")
        page.wait_for_timeout(300)
        y = page.evaluate("scrollY")
        page.goto(f"{self.live_server_url}/settings/", wait_until="networkidle")
        page.go_back(wait_until="networkidle")
        page.wait_for_selector("#discover-grid .discover-tile")
        page.wait_for_timeout(600)
        self.assertEqual(page.evaluate(self.SHOWN), 78)
        self.assertEqual(page.evaluate("document.getElementById('discover-more').dataset.page"), "2")
        self.assertLess(abs(page.evaluate("scrollY") - y), 4)
        self.assertEqual(page.locator("#discover-grid > *").nth(60).locator(".media-title").inner_text(), "Title 61")

    def test_every_filter_in_one_sheet_with_the_count(self):
        page = self._phone()
        counts = []
        page.on("request", lambda r: counts.append(r.url) if "_part=count" in r.url else None)
        page.locator(".discover-toolbar .btn-soft").first.tap()
        label = "() => document.querySelector('button[form=discover-filters-form]').innerText.trim()"
        wait = lambda text: page.wait_for_function(f"() => ({label})() === {text!r}")
        pick = lambda q: page.locator(q).evaluate("e => e.closest('label').click()")
        self.assertEqual(len(self._sheets(page)), 1)
        # Without filters a number doesn't help.
        page.wait_for_timeout(600)
        self.assertEqual(page.evaluate(label), "Show movies")
        pick(".is-sheet input[name=runtime_bucket][value=under_90]")
        wait("Show 214 movies")
        # Hide watched: TMDB's number would be too high, so it is left out (no request).
        asked = len(counts)
        pick(".is-sheet input[name=discover_watched_display][value=hide]")
        wait("Show movies")
        self.assertEqual(len(counts), asked)
        pick(".is-sheet input[name=discover_watched_display][value=show]")
        wait("Show 214 movies")
        # Sort is in the sheet; Show applies it with the rest.
        value = page.evaluate("() => { const s = document.querySelector('.discover-sheet-sort select'); s.value = s.options[1].value; s.dispatchEvent(new Event('change', {bubbles: true})); return s.value; }")
        # The sheet first takes its history entry back, then the form is sent.
        page.locator("button[form=discover-filters-form]").tap()
        page.wait_for_url("**sort=**")
        self.assertIn(f"sort={value}", page.url)
        self.assertEqual(page.url.count("sort="), 1)
        self.assertTrue(counts)

    def _sheets(self, page):
        return page.evaluate(PhoneSheetBrowserTests.OPEN)["sheets"]

    def test_a_lower_hero_with_dots(self):
        page = self._phone()
        self.assertFalse(page.locator(".dh-row-wrap").is_visible())
        dots = page.locator(".dh-dot")
        self.assertEqual(dots.count(), 5)
        self.assertTrue(all(dots.nth(i).bounding_box()["height"] >= 44 for i in range(5)))
        self.assertLessEqual(page.locator(".discover-hero").bounding_box()["height"], 844 * 0.6 + 1)
        dots.nth(2).tap()
        page.wait_for_timeout(300)
        self.assertEqual(page.evaluate("[...document.querySelectorAll('.discover-hero-slide')].findIndex(s => s.hasAttribute('data-active'))"), 2)
        self.assertEqual(dots.nth(2).get_attribute("aria-current"), "true")

    def test_tablets_fit_as_many_as_they_can_in_full_rows(self):
        # Tablets keep the phone menus, bar and Load more, with as many posters
        # across as fit at about 150-180px.
        for width, height in ((640, 960), (768, 1024), (820, 1180), (1000, 700)):
            with self.subTest(width=width):
                page = self._discover(width=width, height=height, is_mobile=True, has_touch=True)
                got = page.evaluate(DiscoverGridBrowserTests._COLUMNS)
                self.assertGreaterEqual(got["cols"], 3, got)
                self.assertTrue(148 <= got["tileW"] <= 185, got)
                self.assertEqual(got["shown"], 40 - 40 % got["cols"], got)
                self.assertTrue(page.locator(".dock-bar").is_visible())
                self.assertTrue(page.locator("#discover-more button").is_visible())
                self.assertFalse(page.locator(".discover-pages").is_visible())
                self._more(page)
                self.assertEqual(page.evaluate(self.SHOWN), 80 - 80 % got["cols"])
                self.assertLessEqual(page.evaluate("document.scrollingElement.scrollWidth"), width)
                page.context.close()
        # Turning the tablet: the rows are counted again.
        page = self._discover(width=820, height=1180, is_mobile=True, has_touch=True)
        page.set_viewport_size({"width": 1000, "height": 700})
        page.wait_for_timeout(300)
        got = page.evaluate(DiscoverGridBrowserTests._COLUMNS)
        self.assertEqual(got["shown"], 40 - 40 % got["cols"], got)

    def test_computers_keep_the_pages(self):
        page = self._discover()
        counts = []
        page.on("request", lambda r: counts.append(r.url) if "_part=count" in r.url else None)
        self.assertTrue(page.locator(".discover-pages").is_visible())
        self.assertFalse(page.locator(".discover-more").is_visible())
        self.assertEqual(page.locator(".tile-phone-meta:visible").count(), 0)
        self.assertEqual(page.locator(".dh-dot:visible").count(), 0)
        self.assertTrue(page.locator(".dh-row-wrap").is_visible())
        self.assertTrue(page.locator(".discover-title").is_visible())
        self.assertEqual(page.evaluate(self.SHOWN), 40)
        page.locator(".discover-toolbar .btn-soft").first.click()
        page.wait_for_timeout(500)
        self.assertEqual(page.locator("button[form=discover-filters-form]").inner_text().strip(), "Apply filters")
        self.assertEqual(counts, [])


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class PhoneV2PagesBrowserTests(_BrowserCase):
    """0.217.0 (phone-prompt.md version 2): Home leaves three tiles out on
    phones and never asks for them; the show page's seasons are a sheet and
    every episode is loaded; the movie page has Your rating before the cast."""

    setUp = PhoneSheetBrowserTests.setUp
    _path = PhoneSheetBrowserTests._path
    _phone = PhoneSheetBrowserTests._phone
    _go = PhoneSheetBrowserTests._go
    _top_sheets = PhoneSheetBrowserTests._top_sheets
    _assert_sheet = PhoneSheetBrowserTests._assert_sheet
    OPEN = PhoneSheetBrowserTests.OPEN
    LEFT_OUT = ("/dashboard/because/", "/dashboard/on-this-day/", "/dashboard/featured-lists/")

    def _home_requests(self, page):
        asked = []
        page.on("request", lambda r: asked.append(r.url))
        self._go(page, "/")
        for y in range(0, page.evaluate("document.documentElement.scrollHeight") + 900, 300):
            page.evaluate(f"scrollTo(0, {y})")
            page.wait_for_timeout(60)
        page.wait_for_load_state("networkidle")
        return asked

    def test_home_leaves_three_tiles_out_on_phones_and_never_loads_them(self):
        asked = self._home_requests(self._phone())
        for url in self.LEFT_OUT:
            self.assertFalse(any(url in a for a in asked), url)
        self.assertTrue(any("/dashboard/trending/" in a for a in asked))
        asked = self._home_requests(self._page(width=1440, height=900))
        for url in self.LEFT_OUT:
            self.assertTrue(any(url in a for a in asked), url)

    def test_seasons_open_as_a_sheet_and_every_episode_shows(self):
        season = {"episodes": [{"episode_number": e, "name": f"Episode {e} with a long whole name", "still_url": None, "air_date": "2023-01-01",
                                "vote_average": 7.5, "runtime": 40, "overview": f"Overview {e}."} for e in range(1, 15)]}
        patcher = patch("tracker.integrations.tmdb.get_season_details", return_value=season)
        patcher.start()
        self.addCleanup(patcher.stop)
        for width in (390, 360):
            with self.subTest(width=width):
                height = 844 if width == 390 else 780
                page = self._phone(width, height)
                self._go(page, self._path("/titles/{show}/"))
                rows = page.evaluate("() => [...document.querySelectorAll('.ep-row')].map(r => !!r.offsetParent)")
                self.assertTrue(rows and all(rows), rows)
                self.assertFalse(page.locator(".season-tiles").is_visible())
                self.assertEqual(page.locator(".ep-row-overview:visible, .ep-meta-score:visible").count(), 0)
                checks = page.evaluate("[...document.querySelectorAll('.ep-row .ep-check')].filter(c => c.offsetParent).map(c => c.getBoundingClientRect().width)")
                self.assertTrue(checks and min(checks) >= 48, checks)
                page.locator(".season-dd-btn").tap()
                page.wait_for_timeout(450)
                state = self._top_sheets(page)
                self.assertEqual(len(state["sheets"]), 1)
                self._assert_sheet(state, width, height, "seasons")
                self.assertGreaterEqual(page.locator(".is-sheet .season-opt").count(), 1)
                self.assertEqual(page.locator(".is-sheet .season-opt[aria-pressed=true]").count(), 1)
                page.keyboard.press("Escape")
                page.wait_for_timeout(400)
                self.assertEqual(self._top_sheets(page)["sheets"], [])
                self.assertLessEqual(page.evaluate("document.scrollingElement.scrollWidth"), width)
        # Computers: the row of season tiles, no dropdown.
        page = self._page(width=1440, height=900)
        self._go(page, self._path("/titles/{show}/"))
        self.assertTrue(page.locator(".season-tiles").is_visible())
        self.assertFalse(page.locator(".season-dd-btn").is_visible())

    def test_movie_rating_before_the_cast(self):
        from . import tests as unit_tests

        # This setUp serves the show's details for every title: the movie needs its own.
        patcher = patch("tracker.integrations.tmdb.get_full_details", return_value={**unit_tests.TitleTilesBase.details("movie"), "name": "Star Harbor"})
        patcher.start()
        self.addCleanup(patcher.stop)
        page = self._phone()
        self._go(page, self._path("/titles/{movie}/"))
        tabs = page.locator(".tl-tabs").bounding_box()
        rate = page.locator("#tl-rate-tile").bounding_box()
        later = page.evaluate("""() => [...document.querySelectorAll('.tl-ov > *, #tl-household-rail')].filter(e => e.getClientRects().length && e.getBoundingClientRect().height > 1)
            .map(e => e.getBoundingClientRect().top)""")
        self.assertGreater(rate["y"], tabs["y"] + tabs["height"] - 1)
        self.assertTrue(later and all(top > rate["y"] + rate["height"] for top in later), (rate, later))
        self.assertLessEqual(page.evaluate("document.scrollingElement.scrollWidth"), 390)
        # Computers: the side column on the left, as before.
        page = self._page(width=1440, height=900)
        self._go(page, self._path("/titles/{movie}/"))
        self.assertLess(page.locator("#tl-rate-tile").bounding_box()["x"], page.locator(".tl-tabs").bounding_box()["x"])


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class PhoneV3BrowserTests(_BrowserCase):
    """0.218.0 (phone-prompt.md version 3): Stats one section at a time with
    its own address, History's one row and Load more, Lists' small rows and
    Badges' category dropdown. Computers keep their pages. Every menu on these
    pages is opened by PhoneSheetBrowserTests."""

    setUp = PhoneSheetBrowserTests.setUp
    _path = PhoneSheetBrowserTests._path
    _phone = PhoneSheetBrowserTests._phone
    _go = PhoneSheetBrowserTests._go
    _top_sheets = PhoneSheetBrowserTests._top_sheets
    _assert_sheet = PhoneSheetBrowserTests._assert_sheet
    OPEN = PhoneSheetBrowserTests.OPEN
    SECTIONS = "[...document.querySelectorAll('.st-section')].map(s => s.id)"

    def _pick(self, page, text):
        page.locator(".is-sheet .dd-opt", has_text=text).first.tap()

    def test_stats_one_section_with_its_own_address_and_back(self):
        page = self._phone()
        self._go(page, "/stats/")
        self.assertIn("section=overview", page.url)
        self.assertEqual(page.evaluate(self.SECTIONS), ["st-overview"])
        page.locator(".row-dd:visible").last.tap()
        page.wait_for_timeout(400)
        self._assert_sheet(self._top_sheets(page), 390, 844, "stats sections")
        self._pick(page, "When")
        page.wait_for_url("**section=when**")
        page.wait_for_load_state("networkidle")
        self.assertEqual(page.evaluate(self.SECTIONS), ["st-when"])
        self.assertEqual(self._top_sheets(page)["sheets"], [])
        page.locator(".st-period a", has_text="All time").tap()
        page.wait_for_url("**period=all**")
        page.wait_for_load_state("networkidle")
        self.assertIn("section=when", page.url)
        self.assertEqual(page.evaluate(self.SECTIONS), ["st-when"])
        page.go_back()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self.assertNotIn("period=all", page.url)
        self.assertIn("section=when", page.url)
        page.go_back()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self.assertIn("section=overview", page.url)
        self.assertEqual(page.evaluate(self.SECTIONS), ["st-overview"])
        # A section address on a computer: the whole page, at that section.
        page = self._page(width=1440, height=900)
        self._go(page, "/stats/?section=when")
        self.assertNotIn("section=", page.url)
        self.assertTrue(page.url.endswith("#st-when"), page.url)
        self.assertGreater(len(page.evaluate(self.SECTIONS)), 1)

    def test_history_one_row_toolbar_above_the_heatmap_and_load_more(self):
        now = timezone.now()
        # 14 days with plays, one last year. Two hours back like setUp's plays, so that between 01:00 and
        # 02:00 day 6 doesn't land on the same date as setUp's day 5 (14 days instead of 15).
        for i in range(6, 14):
            WatchEvent.objects.create(profile=self.profile, title=self.movie, watched_at=now - timedelta(days=i, hours=2))
        WatchEvent.objects.create(profile=self.profile, title=self.movie, watched_at=now - timedelta(days=400))
        for width, height in ((390, 844), (360, 780)):
            with self.subTest(width=width):
                page = self._phone(width, height)
                self._go(page, "/history/")
                page.wait_for_selector("#heatmap-panel")
                row = page.evaluate("""() => ['.hist-toolbar-row > .row-dd', '.hist-toolbar .dd:has(.hist-year)', '.hist-find'].map(s => {
                    const r = document.querySelector(s).getBoundingClientRect(); return [Math.round(r.top), Math.round(r.right)]; })""")
                self.assertEqual(len({top for top, _ in row}), 1, row)  # one row
                self.assertLessEqual(max(right for _, right in row), width)
                heat_top = page.evaluate("document.querySelector('.hist-heat').getBoundingClientRect().top")
                self.assertLess(row[0][0], heat_top)  # above the heatmap
                self.assertFalse(page.locator(".hist-search").is_visible())
                self.assertFalse(page.locator(".hist-pager").is_visible())
                self.assertEqual(page.locator("#hist-days > .hist-day").count(), 10)
                page.locator("#hist-load button").scroll_into_view_if_needed()
                page.locator("#hist-load button").tap()
                page.wait_for_function("document.querySelectorAll('#hist-days > .hist-day').length > 10")
                self.assertEqual(page.locator("#hist-days > .hist-day").count(), 15)
                self.assertEqual(page.locator("#hist-load button").count(), 0)  # the last part
                page.evaluate("scrollTo(0, 0)")
                page.locator(".hist-find").tap()
                self.assertTrue(page.locator(".hist-search").is_visible())
                page.wait_for_function("document.activeElement && document.activeElement.name === 'q'")
                # The year menu loads that year's heatmap.
                last_year = str(now.year - 1)
                page.locator(".hist-toolbar .dd:has(.hist-year) .dd-btn").tap()
                page.wait_for_timeout(400)
                self._assert_sheet(self._top_sheets(page), width, height, "history year")
                self._pick(page, last_year)
                page.wait_for_function(f"document.getElementById('heatmap-panel').dataset.year === '{last_year}'")
                scroll = page.evaluate("(() => { const s = document.querySelector('.hist-heat .heat-scroll'); return [s.scrollLeft, s.scrollWidth - s.clientWidth]; })()")
                self.assertGreaterEqual(scroll[0], scroll[1] - 2, scroll)  # a past year opens at December
                self.assertLessEqual(page.evaluate("document.scrollingElement.scrollWidth"), width)
        page = self._page(width=1440, height=900)
        self._go(page, "/history/")
        self.assertFalse(page.locator(".hist-find").is_visible())
        self.assertFalse(page.locator("#hist-load").is_visible())
        self.assertTrue(page.locator(".hist-search").is_visible())

    def test_lists_watchlist_then_small_rows(self):
        wl = WatchList.objects.filter(profile=self.profile, is_watchlist=True).first() or \
            WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        WatchListItem.objects.create(watchlist=wl, title=self.movie)
        WatchList.objects.create(profile=self.profile, name="Cosy", is_shared=True)
        page = self._phone()
        self._go(page, "/lists/")
        self.assertFalse(page.locator(".lst-grid").is_visible())
        self.assertTrue(page.locator(".lst-wl").is_visible())
        self.assertEqual(page.locator(".lst-row:visible").count(), 2)
        heights = page.evaluate("[...document.querySelectorAll('.lst-row')].map(r => r.getBoundingClientRect().height)")
        self.assertTrue(all(h <= 90 for h in heights), heights)
        filters = page.evaluate("""() => ['.lst-filters > div > .row-dd', '.lst-filters > .dd'].map(s => Math.round(document.querySelector(s).getBoundingClientRect().top))""")
        self.assertEqual(len(set(filters)), 1, filters)
        page.locator(".lst-filters .row-dd").tap()
        page.wait_for_timeout(400)
        self._assert_sheet(self._top_sheets(page), 390, 844, "whose lists")
        self._pick(page, "Shared")
        page.wait_for_timeout(300)
        self.assertEqual(page.locator(".lst-row:visible").count(), 1)
        self.assertIn("Cosy", page.locator(".lst-row:visible").inner_text())
        self.assertLessEqual(page.evaluate("document.scrollingElement.scrollWidth"), 390)
        page = self._page(width=1440, height=900)
        self._go(page, "/lists/")
        self.assertTrue(page.locator(".lst-grid").is_visible())
        self.assertFalse(page.locator(".lst-phone").is_visible())

    def test_badges_level_almost_there_then_a_category_dropdown_that_stays(self):
        page = self._phone()
        self._go(page, "/badges/")
        tops = page.evaluate("""() => ['.bdg-level', '.bdg-side > .row-dd', '.bdg-panel'].map(s => document.querySelector(s).getBoundingClientRect().top)""")
        self.assertEqual(tops, sorted(tops))
        almost = page.locator(".bdg-almost")
        if almost.count():
            top = almost.evaluate("e => e.getBoundingClientRect().top")
            self.assertTrue(tops[0] < top < tops[1])
        self.assertFalse(page.locator(".bdg-nav").is_visible())
        cols = page.evaluate("getComputedStyle(document.querySelector('.bdg-panel .bdg-grid, .bdg-panel .bdg-ms-grid')).gridTemplateColumns.split(' ').length")
        self.assertEqual(cols, 2)
        page.evaluate("scrollTo(0, document.querySelector('.bdg-panel').offsetTop + 300)")
        page.wait_for_timeout(200)
        stuck = page.evaluate("document.querySelector('.bdg-side > .row-dd').getBoundingClientRect().top")
        self.assertTrue(0 <= stuck < 140, stuck)  # stays at the top
        page.locator(".bdg-side > .row-dd").tap()
        page.wait_for_timeout(400)
        self._assert_sheet(self._top_sheets(page), 390, 844, "badge categories")
        self._pick(page, "TV")
        page.wait_for_url("**/badges/category/tv/**")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self.assertEqual(page.locator(".bdg-side > .row-dd").count(), 1)  # the old one is gone
        self.assertIn("TV", page.locator(".bdg-side > .row-dd").inner_text())
        self.assertLessEqual(page.evaluate("document.scrollingElement.scrollWidth"), 390)
        page = self._page(width=1440, height=900)
        self._go(page, "/badges/")
        self.assertTrue(page.locator(".bdg-nav").is_visible())
        self.assertEqual(page.locator(".row-dd").count(), 0)
