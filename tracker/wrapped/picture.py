"""The share picture (0.219.3, wrapped-prompt.md Part 4, mockup 64): the
number one's backdrop, dark, the period very big, few and large texts.
Portrait, square and story, 1080 wide; nothing under 28 px.

Built from the same numbers as the Wrapped page (page.page_data), so the
picture and the page never disagree. Rendered by render.py (Jinja2 ->
headless Chromium); for the PNG every image is inlined, for the live
preview in the Share popup the images load from their own addresses."""

import base64
from functools import lru_cache
from pathlib import Path

from django.conf import settings

from . import page, render

# "Show on it" in the Share popup and in Settings, Wrapped.
SHOW = (
    ("name", "My name"),
    ("hours", "Hours and titles"),
    ("top", "Number one"),
    ("favourites", "Other favourites"),
    ("personality", "Personality"),
    ("streak", "Longest streak"),
)
KEYS = tuple(key for key, _label in SHOW)
TEMPLATE = "share"


# Choices saved for the picture before 0.219.3, read as the nearest new ones
# so nothing that was turned off comes back: the top titles were the number
# one and the favourites, the movies/TV split is now in "Hours and titles".
LEGACY_KEYS = {"top_titles": ("top", "favourites"), "split": ("hours",)}


def hidden_from_profile(profile):
    hidden = set()
    for key in profile.wrapped_hidden_stats or []:
        if key in KEYS:
            hidden.add(key)
        hidden.update(LEGACY_KEYS.get(key, ()))
    return hidden


def saved_as(fmt, hidden):
    """What a made picture records as its template_name: the size, and what
    was left off as a number ("portrait-0", "story-5"), so the popup only
    reuses a picture made with the same choices - and never one of the
    older design, saved as a bare "portrait". Fits the 20 characters."""
    mask = sum(1 << i for i, key in enumerate(KEYS) if key in (hidden or ()))
    return f"{fmt}-{mask}"


def parse_options(query):
    """(format, hidden keys or None): ?fmt=story&hide=name,streak. No `hide`
    at all means the profile's saved choices (None)."""
    fmt = query.get("fmt", "")
    hide = None
    if "hide" in query:
        hide = {k for k in (query.get("hide", "") or "").split(",") if k in KEYS}
    return (fmt if fmt in render.FORMATS else render.DEFAULT_FORMAT), hide


@lru_cache(maxsize=1)
def font_css():
    """The app's own Figtree, inlined so the screenshot needs nothing from outside."""
    rules = []
    for name, ranges in (
        ("figtree-latin-ext-var.woff2", "U+0100-02BA, U+02BD-02C5, U+02C7-02CC, U+02CE-02D7, U+02DD-02FF, U+0304, U+0308, U+0329, U+1D00-1DBF, U+1E00-1E9F, U+1EF2-1EFF, U+2020, U+20A0-20AB, U+20AD-20C0, U+2113, U+2C60-2C7F, U+A720-A7FF"),
        ("figtree-latin-var.woff2", "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD"),
    ):
        path = Path(settings.BASE_DIR) / "static" / "fonts" / name
        try:
            data = base64.b64encode(path.read_bytes()).decode()
        except OSError:
            continue
        rules.append(
            "@font-face { font-family: 'Figtree'; font-style: normal; font-weight: 300 900; "
            f"src: url(data:font/woff2;base64,{data}) format('woff2'); unicode-range: {ranges}; }}"
        )
    return "\n".join(rules)


def _stood(data, label):
    return next((t for t in data.get("stood_out", []) if t["label"] == label), None)


def period_for(kind, year, month=None):
    from tracker.models import WrappedReport

    if kind == WrappedReport.Kind.MONTHLY:
        return page.Period(page.MONTH, year, month)
    if kind == WrappedReport.Kind.ALL_TIME:
        return page.Period(page.ALL)
    return page.Period(page.YEAR, year)


def context(profile, period, fmt=render.DEFAULT_FORMAT, hidden=None, inline=True):
    """(context for cards/share.html, whether the period has any plays)."""
    from .service import inline_image

    data = page.page_data(profile, period)
    hidden = hidden_from_profile(profile) if hidden is None else set(hidden)
    fmt = fmt if fmt in render.FORMATS else render.DEFAULT_FORMAT
    if not data.get("has_plays"):
        return {"fmt": fmt}, False

    def img(url):
        if not url:
            return ""
        return inline_image(url) if inline else url

    top5 = data["hero"].get("top5", [])
    number_one = top5[0] if top5 else None
    show_top = "top" not in hidden and number_one is not None
    posters = []
    if show_top and number_one.get("poster"):
        posters.append({"src": img(number_one["poster"]), "name": number_one["name"]})
    if "favourites" not in hidden:
        for t in top5[1:]:
            if t.get("poster") and len(posters) < 3:
                posters.append({"src": img(t["poster"]), "name": t["name"]})
    posters = [p for p in posters if p["src"]]

    stats = []
    if "hours" not in hidden:
        hours = round(data["minutes"] / 60)
        if hours:
            stats.append((f"{hours:,}", "hours" if hours != 1 else "hour"))
        else:
            stats.append((f"{data['minutes']:,}", "minutes"))
        movies, shows = _title_counts(data)
        if movies:
            stats.append((f"{movies:,}", "movies" if movies != 1 else "movie"))
        if shows:
            stats.append((f"{shows:,}", "shows" if shows != 1 else "show"))

    top_line = None
    if show_top:
        detail = f"{number_one['hours']}, my number one"
        if number_one["type"] == "movie" and number_one["plays"] > 1:
            detail = f"Watched {number_one['plays']} times, my number one"
        top_line = {"name": number_one["name"], "detail": detail}

    personality = None
    if "personality" not in hidden:
        tile = _stood(data, "You were")
        personality = tile["headline"] if tile else None
    streak = None
    if "streak" not in hidden:
        run = next((t for t in data.get("tiles", []) if t["label"] == "days in a row"), None)
        streak = f"{run['value']} days in a row" if run else None

    word = period.name
    ctx = {
        "fmt": fmt,
        "font_css": font_css(),
        "name": profile.display_name if "name" not in hidden else "",
        "word": word,
        "word_size": "long" if len(word) > 6 else "short",
        "sub": str(period.year) if period.kind == page.MONTH else "",
        # The backdrop is the number one's art: with "Number one" off, none.
        "backdrop": img((number_one or {}).get("backdrop") or data["hero"].get("backdrop", "")) if show_top else "",
        "stats": stats,
        "posters": posters,
        "top": top_line,
        "personality": personality,
        "streak": streak,
    }
    return ctx, True


def _title_counts(data):
    """(distinct movies, distinct shows and anime) of the period, from the
    favourites lists the page already has."""
    movies = shows = 0
    for block in data.get("favourites", []):
        if block["key"] == "movies":
            movies = block["total"]
        else:
            shows = block["total"]
    return movies, shows


def render_png(profile, period, fmt, hidden):
    ctx, has = context(profile, period, fmt, hidden, inline=True)
    if not has:
        return None
    return render.render_png(TEMPLATE, ctx, fmt=ctx["fmt"])


def render_preview(profile, period, fmt, hidden):
    ctx, has = context(profile, period, fmt, hidden, inline=False)
    width, height = render.format_size(ctx["fmt"])
    if not has:
        return ""
    return render.render_html(TEMPLATE, {**ctx, "height": height, "width": width})
