"""README and review screenshots of a running Spool, in parallel.

    .venv\\Scripts\\python.exe scripts\\screenshots.py --changed          # only pages whose files changed
    .venv\\Scripts\\python.exe scripts\\screenshots.py dashboard stats    # just these
    .venv\\Scripts\\python.exe scripts\\screenshots.py --all --sizes desktop,phone

Signs in once and keeps that sign-in in .screenshots/signin.json (git- and
docker-ignored; never commit it). The first run, or one after the sign-in
expired, reads SPOOL_SHOT_USERNAME and SPOOL_SHOT_PASSWORD from the
environment; they are never written anywhere or printed. Use a demo account
only, so the pictures hold demo data.

Pages are shot in parallel tabs of one browser (--workers, default 4). With
--changed, a page is shot when a file it uses differs from master (or --base);
a change to shared files (base layout, styles, scripts, template tags) shoots
every page.
"""
import argparse
import asyncio
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".screenshots" / "signin.json"  # replaced by --state

# name -> (path, words in changed file names that mean this page changed)
PAGES = {
    "dashboard": ("/", ("dashboard", "home", "continue_watching", "up_next")),
    "discover": ("/movies/popular/", ("discover", "poster_card", "tmdb")),
    "title-detail": (None, ("title_", "season", "episode", "watched_button", "watched_menu", "viewing")),
    "stats": ("/stats/", ("stats", "badge", "heatmap")),
    "history": ("/history/", ("history",)),
    "activity": ("/activity/", ("activity", "leaderboard", "social")),
    "calendar": ("/calendar/?tab=releases", ("calendar", "schedule", "release")),  # the README caption is Releases
    "lists": ("/lists/", ("list", "watchlist", "roulette")),
    "backups": ("/settings/?tab=data#backups", ("settings", "backup")),
}
SHARED = ("tracker/templates/tracker/base.html", "tracker/templates/tracker/partials/topbar.html",
          "tracker/templates/tracker/ui/", "tracker/templatetags/", "static/src/", "static/js/")
SIZES = {
    "desktop": {"viewport": {"width": 1280, "height": 720}, "device_scale_factor": 2},
    "phone": {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 3, "is_mobile": True, "has_touch": True},
}


def changed_pages(base):
    def git(*args):
        out = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout
        return [line.strip() for line in out.splitlines() if line.strip()]

    files = git("diff", "--name-only", base) + git("ls-files", "--others", "--exclude-standard")
    files = [f for f in files if f.startswith(("tracker/", "static/")) and not f.startswith("tracker/tests")]
    if any(f.startswith(SHARED) for f in files):
        return list(PAGES)
    return [name for name, (_, words) in PAGES.items() if any(w in Path(f).name for f in files for w in words)]


async def signed_in_state(browser, base_url):
    """The saved sign-in if it still works, otherwise a fresh one from the environment."""
    if STATE.exists():
        context = await browser.new_context(storage_state=str(STATE))
        page = await context.new_page()
        await page.goto(base_url + "/")
        ok = "/accounts/login" not in page.url
        await context.close()
        if ok:
            return str(STATE)
    username, password = os.environ.get("SPOOL_SHOT_USERNAME"), os.environ.get("SPOOL_SHOT_PASSWORD")
    if not (username and password):
        sys.exit("No saved sign-in. Set SPOOL_SHOT_USERNAME and SPOOL_SHOT_PASSWORD (a demo account) once.")
    context = await browser.new_context()
    page = await context.new_page()
    await page.goto(base_url + "/accounts/login/")
    await page.fill("#id_username", username)
    await page.fill("#id_password", password)
    await page.click("button[type=submit]")
    await page.wait_for_load_state("networkidle")
    if "/accounts/login" in page.url:
        sys.exit("Sign-in failed (or the account asks for a 2FA code); use a demo account without 2FA.")
    STATE.parent.mkdir(exist_ok=True)
    await context.storage_state(path=str(STATE))
    await context.close()
    return str(STATE)


async def first_title_path(browser, base_url, state):
    context = await browser.new_context(storage_state=state)
    page = await context.new_page()
    await page.goto(base_url + "/history/", wait_until="networkidle")
    href = await page.get_attribute("a[href^='/titles/']", "href")
    await context.close()
    if not href:
        sys.exit("No title found on History for the title-detail shot; pass --title /titles/<id>/.")
    return href


async def shoot(browser, state, base_url, name, path, size, out, limit):
    async with limit:
        context = await browser.new_context(storage_state=state, **SIZES[size])
        page = await context.new_page()
        await page.goto(base_url + path, wait_until="networkidle")
        await page.wait_for_timeout(600)  # lazy parts and fonts settle
        # No scrollbar strip in the pictures, and start at the top (Releases
        # scrolls itself to today) unless the path asks for an anchor.
        await page.add_style_tag(content="html, body { scrollbar-width: none !important; }")
        if "#" not in path:
            await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(150)
        suffix = "" if size == "desktop" else f"-{size}"
        target = out / f"{name}{suffix}.png"
        await page.screenshot(path=str(target))
        await context.close()
        print(target)


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pages", nargs="*", help=f"any of: {', '.join(PAGES)}")
    parser.add_argument("--all", action="store_true", help="every page")
    parser.add_argument("--changed", action="store_true", help="pages whose files differ from --base")
    parser.add_argument("--base", default="master")
    parser.add_argument("--url", default="http://localhost:8202")
    parser.add_argument("--out", default=str(ROOT / ".screenshots" / "out"))
    parser.add_argument("--sizes", default="desktop", help="desktop,phone")
    parser.add_argument("--title", help="path for title-detail, e.g. /titles/12/ (default: first title on History)")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--state", help="saved sign-in file (default .screenshots/signin.json; keep it out of git)")
    args = parser.parse_args()
    if args.state:
        global STATE
        STATE = Path(args.state)

    names = list(PAGES) if args.all else changed_pages(args.base) if args.changed else args.pages
    unknown = [n for n in names if n not in PAGES]
    if unknown:
        sys.exit(f"Unknown page(s): {', '.join(unknown)}")
    if not names:
        print("Nothing to shoot: no page's files changed.")
        return
    sizes = [s.strip() for s in args.sizes.split(",") if s.strip()]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        state = await signed_in_state(browser, args.url)
        paths = {n: PAGES[n][0] for n in names}
        if "title-detail" in paths:
            paths["title-detail"] = args.title or await first_title_path(browser, args.url, state)
        limit = asyncio.Semaphore(max(1, args.workers))
        await asyncio.gather(*(shoot(browser, state, args.url, n, paths[n], s, out, limit) for n in names for s in sizes))
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
