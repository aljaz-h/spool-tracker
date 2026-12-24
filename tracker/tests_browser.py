"""Real-browser checks (Chromium through Playwright, against Django's live
server and the built static/dist/app.css) for layout that only a browser can
measure. 0.207.1: the header over hero pages vs plain pages (it used to stay
fixed on plain pages after a boosted move, because hx-boost keeps <body>'s
attributes), and the stats bar charts' geometry.

Skipped, with the reason, only when Playwright, its Chromium or the built CSS
is missing (`npm run build:css`, `playwright install chromium`)."""
import os
import unittest
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.utils import timezone

from .models import Episode, MediaType, Profile, Title, WatchEvent

CSS = Path(settings.BASE_DIR) / "static" / "dist" / "app.css"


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
class BrowserLayoutTests(StaticLiveServerTestCase):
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

    def setUp(self):
        self.user = User.objects.create_user("browser", password="pass12345")
        self.profile = Profile.objects.create(user=self.user, display_name="Browser")
        self.show = Title.objects.create(media_type=MediaType.TV, name="Kestrel Point", year=2024)
        self.client.force_login(self.user)

    def _page(self, width=1440, height=900):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        context.add_cookies([{
            "name": settings.SESSION_COOKIE_NAME,
            "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
            "url": self.live_server_url,
        }])
        page = context.new_page()
        page.set_default_timeout(20000)
        css = []
        page.on("response", lambda r: css.append(r.status) if r.url.endswith("/dist/app.css") else None)
        self._css = css
        return page

    def _assert_css_loaded(self, page):
        self.assertEqual(self._css, [200], "app.css did not load")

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
