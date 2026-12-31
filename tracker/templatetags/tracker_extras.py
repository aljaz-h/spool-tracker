import datetime
import re

from django import template
from django.urls import reverse
from django.utils import timezone
from django.utils.dateformat import format as date_format
from django.utils.safestring import mark_safe

from ..models import Notification

register = template.Library()


@register.simple_tag
def nav_counts(profile):
    """The navbar menus' small figures (selectors.nav_counts), or {} when
    nobody is signed in."""
    if profile is None:
        return {}
    from .. import selectors

    return selectors.nav_counts(profile)


@register.simple_tag
def episode_detail_url(title_pk, season, episode_number):
    """title_detail's own URL, deep-linked to a specific episode via
    ?season=N (which views._episode_panel_context already reads off
    request.GET) and a #episode-N-M fragment - base.html's own
    scrollToEpisodeAnchor() reads this on page load and jumps straight to
    (and briefly highlights) that episode's own card in
    title_episodes.html, matched by its data-episode="N-M" attribute
    (see that template's own comment for why a data attribute, not an
    id). Used wherever a specific episode is shown with a link to its
    title (poster_card.html's Continue Watching/Social Activity rows) -
    falls back to the plain title_detail URL when there's no specific
    episode to jump to (a movie, or a show with no current episode
    resolved yet)."""
    base = reverse("title_detail", args=[title_pk])
    if not season or not episode_number:
        return base
    return f"{base}?season={season}#episode-{season}-{episode_number}"


@register.filter
def eq(value, other):
    """Django's `with` tag only accepts filter expressions, not `==`
    comparisons — this fills that gap for one-line nav-item includes."""
    return value == other


@register.filter
def animated_swap(base_swap, animations_enabled):
    """hx-swap="{{ "outerHTML"|animated_swap:active_profile.animations_enabled }}" -
    the one place the animation system's swap:/settle: timing is decided,
    so every opted-in hx-swap in the app goes through here instead of
    repeating the same {% if %} at each call site (see static/src/app.css's
    "Animation system" section for the actual transition rules these
    classes/timings drive - htmx only adds its .htmx-swapping/.htmx-settling
    classes when a swap has an explicit delay, which is exactly what this
    appends).

    Deliberately keyed on the profile flag alone, not prefers-reduced-motion -
    that's a client-only signal Django can't see, so it's left entirely to
    the CSS media query on the *visual* side. The tradeoff: someone with
    the profile toggle on and OS-level reduced motion on gets a still-
    instant swap with a brief invisible pause (the delay fires, the fade
    the CSS would have shown doesn't) rather than a truly instant one -
    judged an acceptable, narrow edge case rather than reaching for a
    client-side reduced-motion check per element, which is exactly the
    scattered-JS-toggle pattern this system is trying to avoid."""
    # 0.211.0: no swap or settle delay in either state. A click never waits
    # for a fade: the old content stays until the answer is there and is
    # replaced at once. Season and tab changes fade the new content in
    # afterwards (static/js/actions.js, .spool-fade-in in app.css).
    return base_swap


@register.filter
def in_list(value, arg):
    """Same gap as eq (see its own docstring), for "is this one of
    several route names" - arg is a comma-separated string, e.g.
    url_name|in_list:"movies,tv,anime"."""
    return str(value) in arg.split(",")


@register.filter
def poster_size(url, width):
    """Re-points a stored TMDB poster URL at a smaller size than the w500
    tmdb.py always fetches/stores (IMAGE_BASE) - grid/carousel tiles
    render at ~110-190px CSS width (discover_tile.html's own grid-cols
    minmax), so downloading the full w500 wastes bandwidth for the
    smallest, highest-volume contexts (a browse grid can be dozens of
    tiles). TMDB's image path is just a fixed-width path segment
    (/t/p/{size}/...), so this is a URL string swap, not a second fetch
    or a stored-data change. No-ops (returns url unchanged) for anything
    that isn't a recognized w500 TMDB URL, so a None/blank/already-
    resized url never raises or breaks."""
    if not url or "/t/p/w500/" not in url:
        return url
    return url.replace("/t/p/w500/", f"/t/p/{width}/", 1)


_TMDB_SIZE_RE = re.compile(r"/t/p/(?:w\d+|original)/")


@register.filter
def tmdb_size(url, width):
    """Re-points any TMDB image URL (/t/p/<size>/...) at `width` ("w45",
    "w185", ...). Unlike poster_size this doesn't care which size is stored,
    so it also serves provider logos (stored at w185) that are shown at
    18-28px. Anything that isn't a TMDB image URL is returned unchanged."""
    if not url or not _TMDB_SIZE_RE.search(url):
        return url
    return _TMDB_SIZE_RE.sub(f"/t/p/{width}/", url, count=1)


@register.filter
def poster_srcset(url):
    """srcset for a poster grid tile (shown ~115-175px wide): the w185 file
    for normal screens, the w342 one for 2x and up. The stored URL is the
    w500 one, so this is the same render-time swap as poster_size (no data
    migration, existing titles pick it up without a re-sync). Empty for a
    URL it doesn't recognise, which makes the browser fall back to src."""
    if not url or "/t/p/w500/" not in url:
        return ""
    return f"{url.replace('/t/p/w500/', '/t/p/w185/', 1)} 1x, {url.replace('/t/p/w500/', '/t/p/w342/', 1)} 2x"


@register.filter
def poster_srcset_w(url):
    """Width-described poster srcset (w185, w342, w500) for a grid whose
    tile width varies a lot with the window (the Discover grid, 100 to
    ~225px): with the grid's own `sizes`, the browser picks the smallest
    file that is still sharp at the tile's real width and screen density.
    Empty for a URL it doesn't recognise (falls back to src)."""
    if not url or "/t/p/w500/" not in url:
        return ""
    return ", ".join(f"{url.replace('/t/p/w500/', f'/t/p/w{w}/', 1)} {w}w" for w in (185, 342, 500))


# Full-width hero art (Dashboard, Discover, title and episode pages). Phones
# (below 48rem) say 260px so that even a 3x screen takes w780: the art sits
# under a dark scrim, where w780 looks the same as w1280 and is about a third
# of the download. Up to 1920px wide the page asks for 1280px (w1280, the size
# every hero used before); only a high-density or very wide screen asks for
# more than that and gets "original" (declared 1920w, TMDB's usual backdrop).
HERO_SIZES = "(max-width: 47.99rem) 260px, (max-width: 120rem) 1280px, 100vw"


def _hero_sources(url):
    """(src, srcset) for a hero image. src is the w1280 file (also the one a
    browser without srcset gets); srcset is empty for a URL that isn't a TMDB
    image (fanart.tv art comes in one size), which leaves just src."""
    if not url or not _TMDB_SIZE_RE.search(url):
        return url or "", ""
    sized = lambda w: _TMDB_SIZE_RE.sub(f"/t/p/{w}/", url, count=1)  # noqa: E731
    return sized("w1280"), f"{sized('w780')} 780w, {sized('w1280')} 1280w, {sized('original')} 1920w"


@register.simple_tag
def hero_img(url, extra=""):
    """<img> for a hero's art: src, srcset and sizes from HERO_SIZES and
    fetchpriority="high" (it is the page's largest paint). `extra` is any
    other attribute text, e.g. 'class="spoiler-still"'."""
    from django.utils.html import format_html

    src, srcset = _hero_sources(url)
    if not src:
        return ""
    if srcset:
        return format_html('<img src="{}" srcset="{}" sizes="{}" alt="" fetchpriority="high" {}>', src, srcset, HERO_SIZES, mark_safe(extra))
    return format_html('<img src="{}" alt="" fetchpriority="high" {}>', src, mark_safe(extra))


@register.simple_tag
def hero_preload(url):
    """The <head> preload for the same hero image as hero_img (same srcset and
    sizes, so the browser fetches exactly the file the <img> will use, before
    the stylesheet and fonts have arrived)."""
    from django.utils.html import format_html

    src, srcset = _hero_sources(url)
    if not src:
        return ""
    if srcset:
        return format_html('<link rel="preload" as="image" href="{}" imagesrcset="{}" imagesizes="{}" fetchpriority="high">', src, srcset, HERO_SIZES)
    return format_html('<link rel="preload" as="image" href="{}" fetchpriority="high">', src)


@register.filter
def hero_srcset(url):
    """Just the srcset of hero_img, for hero art that isn't a plain <img>
    from hero_img (the Discover carousel sets it later on the slides after
    the first)."""
    return _hero_sources(url)[1]


@register.filter
def hero_src(url):
    """Just the src of hero_img (the w1280 file for a TMDB image)."""
    return _hero_sources(url)[0]


@register.simple_tag
def hero_sizes():
    return HERO_SIZES


# The Discover hero's trending row (0.213.0): a poster's width there, the
# current one (big) or one of the others; must match app.css's --dh-b/--dh-s.
HERO_ROW_SIZES = {
    True: "(max-width: 1023px) 104px, (max-width: 1279px) 84px, (max-width: 1919px) 108px, 124px",
    False: "(max-width: 1023px) 54px, (max-width: 1279px) 44px, (max-width: 1919px) 56px, 64px",
}


@register.simple_tag
def hero_row_sizes(big):
    return HERO_ROW_SIZES[bool(big)]


@register.filter
def poster_srcset_row(url):
    """The trending row's small posters: w92 to w342, so a 44px poster on a
    1x screen loads the 92px file and a big one on a 2x screen the 342px one."""
    if not url or "/t/p/w500/" not in url:
        return ""
    return ", ".join(f"{url.replace('/t/p/w500/', f'/t/p/w{w}/', 1)} {w}w" for w in (92, 154, 185, 342))


# The fallback for titles and episodes with no artwork yet: one of eight
# dark flat tones (the mockup's old poster palette, p1..p8), picked by pk so
# neighbouring cards differ. Flat since 0.207.1 - no gradients on cards,
# rows or tiles; only the fade over hero artwork stays. The filter keeps
# its name so every template that calls it is unchanged.
_PLACEHOLDER_TONES = [
    "bg-[#3a2a1c]",
    "bg-[#1c2b3a]",
    "bg-[#2a1c34]",
    "bg-[#1c3a2e]",
    "bg-[#3a1c24]",
    "bg-[#3a3319]",
    "bg-[#20263a]",
    "bg-[#33241c]",
]


@register.filter
def gradient_class(pk):
    index = int(pk) % len(_PLACEHOLDER_TONES) if pk is not None else 0
    return _PLACEHOLDER_TONES[index]


# Cycled by position (forloop.counter0), not keyed by genre name — the
# mockup's fixed 14-genre palette assumed a known genre list; ours is
# whatever genres actually appear in the profile's watch history.
_GENRE_COLORS = [
    "#e8a63c", "#3fa9a0", "#8b85d6", "#c0473a", "#5b8fd6", "#d67ab1", "#7fae5b",
    "#d6c14c", "#a67ac9", "#e08a4c", "#4ca6c9", "#9a9fb0", "#c9574c", "#5bc9a0",
]


@register.filter
def color_at_index(index):
    return _GENRE_COLORS[int(index) % len(_GENRE_COLORS)]


@register.filter
def get_item(d, key):
    """Dict lookup by a variable key — Django's `.` lookup only accepts
    literal attribute/key names, not a template variable holding the key.
    Tolerates a missing/non-dict `d` (returns None) rather than raising -
    discover_tile.html is included from several views, and a context
    var that's merely absent (vs. an empty dict) shouldn't be a hard
    template error."""
    if not isinstance(d, dict):
        return None
    return d.get(key)


@register.filter
def preview_media_type(item):
    """The media_type to build a title_preview/title_preview_* URL with -
    "anime" when item's own is_anime flag is set (see
    tmdb._normalize_result), so materializing it (see
    views._get_or_create_preview_title) creates a real MediaType.ANIME
    Title instead of a plain MediaType.TV one the filler-badge/MAL
    enrichment code never looks at. item['media_type'] itself stays the
    real "movie"/"tv" TMDB kind everywhere else (e.g. tmdb_key above,
    since that's what discover_action_context()'s own keys are built
    from) - this filter is only for the preview-action URLs."""
    return "anime" if item.get("is_anime") else item.get("media_type")


@register.filter
def tmdb_key(item):
    """discover_action_context()'s lookup key for a discover_tile.html
    item dict - "media_type:tmdb_id", matching how that selector builds
    discover_watched/discover_list_membership/discover_title_by_key."""
    return f"{item['media_type']}:{item['tmdb_id']}"


@register.filter
def not_out_yet(item):
    """A TMDB result (discover_tile.html) for a movie that is not out yet:
    its raw release_date is later than today. Without a date it counts as
    out, the same rule as the title page (views._awaiting_release). Lists
    cached before 0.213.0 carry no release_date and count as out."""
    if (item or {}).get("media_type") != "movie":
        return False
    raw = (item or {}).get("release_date") or ""
    try:
        released = datetime.date.fromisoformat(raw[:10])
    except ValueError:
        return False
    return released > timezone.localdate()


@register.filter
def day_header(d):
    today = timezone.localdate()
    if d == today:
        return "Today"
    if d == today - timezone.timedelta(days=1):
        return "Yesterday"
    if today - timezone.timedelta(days=6) <= d < today:
        # Mockup 11 (Q28): earlier this week is just the weekday; the date
        # stands beside the tile on the timeline.
        return d.strftime("%A")
    # Not %-d (platform-specific, breaks on Windows) — build the "no
    # leading zero" day number by hand instead.
    return f"{d.strftime('%A, %b')} {d.day}, {d.year}"


@register.filter
def notif_day_label(d):
    """Date-header label for the notifications panel/full page - shorter
    than day_header's own "Weekday, Mon D, Year" (History's own big page
    can afford that; a narrow dropdown can't), and handles a date on
    either side of today since this panel groups both past-tense "now
    available" activity (by created_at) and future "coming up" reminders
    (by their own release date) under the same three buckets."""
    today = timezone.localdate()
    delta = (d - today).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Tomorrow"
    if delta == -1:
        return "Yesterday"
    if 1 < delta < 7:
        # Mockup 03's Coming up: a day in the next week is its weekday.
        return d.strftime("%A")
    return f"{d.strftime('%b')} {d.day}"


# Icon + accent color per Notification.Kind, for the notifications panel/
# full page's per-row iconography - grouped by family (release, social,
# system, watchlist) rather than one icon per kind, since e.g. all three
# recommendation_* kinds read as the same "someone reached out" family at
# a glance. Full "text-*" class strings (not bare color names) so the
# ones already used elsewhere in the app - Tailwind's build only picks up
# a utility class it finds spelled out somewhere in scanned source, the
# same reason _PLACEHOLDER_TONES above stores complete class fragments rather
# than raw hex values for a template to reassemble.
@register.simple_tag
def direction_choices(provider):
    """[(value, label, help)] the sync-direction control offers for a service."""
    from tracker import sync_direction

    return sync_direction.choices_for(provider)


@register.filter
def duration_short(minutes):
    """Minutes as "168d 6h" / "3h 05m" - Wrapped's All Time totals."""
    from tracker.wrapped.year_stats import all_time_duration

    try:
        return all_time_duration(int(minutes))
    except (TypeError, ValueError):
        return ""


@register.filter
def can_push(provider):
    """True for a service Spool can send data to."""
    from tracker import sync_direction

    return sync_direction.supports_push(provider)


@register.simple_tag(takes_context=True)
def nuvio_addon_url(context, connection):
    """SPL-62: the person's private add-on link for Nuvio (its manifest URL),
    or "" when they haven't made one."""
    from django.urls import reverse

    from tracker import nuvio_addon

    token = nuvio_addon.token_for(connection.profile)
    if not token:
        return ""
    path = reverse("nuvio_addon_manifest", args=[token])
    request = context.get("request")
    return request.build_absolute_uri(path) if request is not None else path


@register.filter
def pushes(connection):
    """True when a connection sends Spool's data out to its service."""
    from tracker import sync_direction

    return sync_direction.allows_push(connection)


@register.simple_tag
def push_status(connection):
    """What the send card shows beyond the totals (rewatches that could not be
    confirmed, titles the service cannot identify, options waiting for review);
    empty for a service with nothing extra."""
    from tracker import wetrakr_push

    if getattr(connection, "provider", "") != wetrakr_push.PROVIDER:
        return {}
    return {
        **wetrakr_push.status(connection.profile),
        "unreviewed": sorted(wetrakr_push.wanted_options(connection) - set(connection.push_options_confirmed or [])),
    }


@register.filter
def wetrakr_removed_count(connection):
    """SPL-68: watches removed on WeTrakr waiting for Remove here too / Keep."""
    from tracker import wetrakr_removed

    if not getattr(connection, "wetrakr_ask_removed", False):
        return 0
    return wetrakr_removed.pending_count(connection.profile)


@register.filter
def pulls(connection):
    """True when a connection reads from its service into Spool."""
    from tracker import sync_direction

    return sync_direction.allows_pull(connection)


_NOTIFICATION_ICON_META = {
    Notification.Kind.NEW_RELEASE: ("calendar-days", "text-primary"),
    Notification.Kind.UPCOMING_RELEASE: ("calendar-days", "text-primary"),
    Notification.Kind.DIGITAL_RELEASE: ("tv", "text-primary"),
    Notification.Kind.RECOMMENDATION_RECEIVED: ("message-circle", "text-info"),
    Notification.Kind.RECOMMENDATION_WATCHED: ("message-circle", "text-info"),
    Notification.Kind.RECOMMENDATION_REPLIED: ("message-circle", "text-info"),
    Notification.Kind.SYNC_FAILED: ("triangle-alert", "text-error"),
    Notification.Kind.SYSTEM_UPDATE: ("settings", "text-ink-dim"),
    Notification.Kind.WATCHLIST_STALE: ("clock", "text-accent"),
    Notification.Kind.IMPORT_STATUS: ("upload", "text-primary"),
    Notification.Kind.BACKUP_STATUS: ("server", "text-info"),
    Notification.Kind.EXPORT_STATUS: ("download", "text-primary"),
    Notification.Kind.WRAPPED_READY: ("sparkles", "text-primary"),
}
_DEFAULT_NOTIFICATION_ICON_META = ("bell", "text-ink-dim")


@register.filter
def notification_icon(kind):
    return _NOTIFICATION_ICON_META.get(kind, _DEFAULT_NOTIFICATION_ICON_META)[0]


@register.filter
def notification_icon_tone(kind):
    return _NOTIFICATION_ICON_META.get(kind, _DEFAULT_NOTIFICATION_ICON_META)[1]


@register.filter
def format_money(amount):
    """$50,000,000 - the title detail Details panel's budget/revenue
    rows. amount is already None (not 0) for "unknown" by the time it
    reaches here (see tmdb.get_full_details), so this only ever runs on
    a real figure."""
    return f"${amount:,}"


_BADGE_COLOR_CLASSES = {
    "success": "border-success/30 bg-success/15 text-success",
    "error": "border-error/30 bg-error/15 text-error",
    "info": "border-info/30 bg-info/15 text-info",
    "warning": "border-warning/30 bg-warning/15 text-warning",
}
_DEFAULT_BADGE_COLOR_CLASSES = "border-line bg-base-300/60 text-ink-dim"


_DISCOVER_URL_NAMES = {"movie": "movies", "tv": "tv", "anime": "anime"}


@register.filter
def discover_url_name(media_type):
    """"movie"/"tv"/"anime" -> the Discover URL name for that media type -
    "movies" (plural) is the only irregular one. Used by title_detail's
    clickable language/country Details rows to link back to the matching
    Discover page (?language=.../?origin_country=...) for the same kind
    of title being viewed."""
    return _DISCOVER_URL_NAMES.get(media_type, "movies")


@register.filter
def badge_color_classes(color):
    """Maps a semantic color name (tmdb.STATUS_BADGES' own "color" key)
    to the pill classes that render it - factored out since title_detail
    renders the exact same status badge in two places (the hero, and the
    Details panel's own copy of it), which used to mean the same if/elif
    chain duplicated verbatim in both."""
    return _BADGE_COLOR_CLASSES.get(color, _DEFAULT_BADGE_COLOR_CLASSES)


_MEDIA_LABELS = {"movie": "Movie", "tv": "TV", "anime": "Anime"}
_MEDIA_DOT_CLASSES = {"movie": "bg-movie", "tv": "bg-tv", "anime": "bg-anime"}


@register.filter
def media_label(media_type):
    """"movie"/"tv"/"anime" -> the human label used in metadata lines
    ("Movie · 2024"), in place of the old upper-cased type pills."""
    return _MEDIA_LABELS.get(media_type, (media_type or "").title())


@register.filter
def media_dot_class(media_type):
    """Background class for the small media-type dot (Movie amber / TV
    violet / Anime teal) that accompanies media_label in meta lines."""
    return _MEDIA_DOT_CLASSES.get(media_type, "bg-ink-faint")


@register.filter
def runtime_hm(minutes):
    """148 -> "2h 28m", 45 -> "45m" - a movie runtime in the hero's meta
    line. Passes anything non-numeric (None, "") straight through."""
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return minutes
    hours, mins = divmod(minutes, 60)
    if not hours:
        return f"{mins}m"
    return f"{hours}h {mins}m" if mins else f"{hours}h"


_CHIP_COLOR_CLASSES = {
    "success": "chip-success",
    "error": "chip-error",
    "info": "chip-info",
    "warning": "chip-primary",
}


@register.filter
def chip_color_class(color):
    """tmdb.STATUS_BADGES' semantic color name -> the matching .chip
    modifier (app.css), for the status chip in title_detail's hero."""
    return _CHIP_COLOR_CLASSES.get(color, "")


@register.filter
def season_totals(season_cards):
    """Whole-show progress for title_detail's hero, summed from the
    season picker's own season_cards (views._episode_panel_context) -
    {"watched", "total", "percent"}, or None when TMDB gave no episode
    counts at all. Season 0 (specials) is left out so the figure means
    "how far through the show", same as WatchProgress's own completion
    check."""
    watched = total = 0
    for card in season_cards or []:
        if card.get("number") == 0:
            continue
        watched += card.get("watched_count") or 0
        total += card.get("total_episodes") or 0
    if not total:
        return None
    return {"watched": watched, "total": total, "percent": round(watched / total * 100)}


@register.filter
def page_window(current, total):
    """Numbered pager for Discover: [1, None, 4, 5, 6, None, 500] around
    current (None = a gap rendered as an ellipsis). First and last pages
    always included; one neighbour each side of the current page."""
    try:
        current, total = int(current), int(total)
    except (TypeError, ValueError):
        return []
    if total <= 1:
        return []
    pages = sorted({1, total, *range(max(1, current - 1), min(total, current + 1) + 1)})
    out = []
    for p in pages:
        if out and p - out[-1] > 1:
            out.append(None)
        out.append(p)
    return out


@register.filter
def list_updated_at(wl):
    """When a list last changed, for list_card.html's meta line - the
    newest item's added_at (items are prefetched by selectors.
    visible_lists/featured_lists, so this is no extra query), falling back
    to the list's own created_at when it's empty."""
    stamps = [item.added_at for item in wl.items.all() if item.added_at]
    return max(stamps) if stamps else wl.created_at


@register.filter
def short_timesince(value):
    """Django's timesince cut to its largest unit - "3 days" rather than
    "3 days, 4 hours" - for compact meta lines (list_card.html)."""
    from django.utils.timesince import timesince

    if not value:
        return ""
    return timesince(value, depth=1)

@register.filter
def on_color(hex_color):
    """Readable initial colour for a profile-avatar fill: the dark accent
    ink on light fills, white on dark ones (WCAG relative luminance), so the
    letter keeps 4.5:1 whatever colour the member picked."""
    value = str(hex_color or "").lstrip("#")
    if len(value) != 6:
        return "#fff"
    try:
        r, g, b = (int(value[i : i + 2], 16) / 255 for i in (0, 2, 4))
    except ValueError:
        return "#fff"

    def channel(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    luminance = 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
    # 0.19 is where white and the dark ink give the same contrast (~4.4:1),
    # so each fill gets whichever reads better.
    return "#fff" if luminance <= 0.19 else "#1a1305"


@register.filter
def mark_query(text, query):
    """The search overlay's highlight (mockup 15): wraps each place a word of
    the query appears in `text` (case-insensitive) in <mark class="q-hit">.
    Everything else is escaped."""
    from django.utils.html import escape

    text = str(text or "")
    words = sorted({w for w in str(query or "").split() if len(w) >= 2}, key=len, reverse=True)
    if not words:
        return escape(text)
    pattern = re.compile("|".join(re.escape(w) for w in words), re.IGNORECASE)
    out, last = [], 0
    for m in pattern.finditer(text):
        out.append(escape(text[last:m.start()]))
        out.append(f'<mark class="q-hit">{escape(m.group(0))}</mark>')
        last = m.end()
    out.append(escape(text[last:]))
    return mark_safe("".join(out))


@register.filter
def thousands(value):
    """12345 -> "12,345"; anything that is not a whole number (12.8, "2d 17h",
    None) is left exactly as it is."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float) and value.is_integer():
        return f"{int(value):,}"
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return f"{int(value):,}"
    return value


@register.filter
def initials(value):
    """ "Ines Holm" -> "IH": the first letters of the first and last word."""
    words = [w for w in str(value or "").split() if w[:1].isalnum()]
    if not words:
        return ""
    return (words[0][0] + (words[-1][0] if len(words) > 1 else "")).upper()


def _months_ahead(day, today):
    """Whole calendar months from today to day (Jan 3 -> Dec 3 is 11, Jan 3 -> Dec 2 is 10)."""
    months = (day.year - today.year) * 12 + (day.month - today.month)
    return months - 1 if day.day < today.day else months


@register.inclusion_tag("tracker/partials/episode_blank_tile.html")
def episode_blank_tile(number, backdrop="", aired=None, upcoming=False):
    """0.213.0 (mockup 57): the tile an episode without a picture of its own gets - the show's wide
    picture blurred and darkened behind it (or the plain grey tile when the show has none), with
    the air date ("Jan" over a big "3", "Jan 2028" when it is 11 months or more away) while it isn't
    out, else the episode number. aired: a date (or an aware datetime, already in the viewer's time
    zone) - the same value the row's own text uses, so the two never disagree. Decoration only: it is
    hidden from screen readers, the row's text carries the date."""
    month = day = year = None
    if upcoming and aired:
        when = aired.date() if isinstance(aired, datetime.datetime) else aired
        month, day = date_format(when, "M"), when.day
        if _months_ahead(when, timezone.localdate()) >= 11:
            year = when.year
    return {"number": number, "backdrop": backdrop or "", "month": month, "day": day, "year": year}


@register.filter
def release_label(value):
    """The episode list's "In 6 days" for a date (views._episode_release_label's wording): "" once
    it is out."""
    if not value:
        return ""
    from ..views import _episode_release_label

    when = value.date() if isinstance(value, datetime.datetime) else value
    return _episode_release_label(when.isoformat()) or ""
