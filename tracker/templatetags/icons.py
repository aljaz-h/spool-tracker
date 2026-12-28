import itertools
import re
from pathlib import Path

from django import template
from django.conf import settings
from django.utils.safestring import mark_safe

register = template.Library()

_ICON_DIR = Path(settings.BASE_DIR) / "static" / "icons"
_ID_COUNTER = itertools.count()
_ID_RE = re.compile(r'\bid="([^"]+)"')
_SVG_CACHE = {}
_OUT_CACHE = {}


def _read_svg(name):
    # The files never change while the app runs, and a page can draw a few
    # hundred icons: reading each from disk every time was a large part of
    # a long page's render time. DEBUG keeps reading, so edits show at once.
    if settings.DEBUG:
        return (_ICON_DIR / f"{name}.svg").read_text()
    svg = _SVG_CACHE.get(name)
    if svg is None:
        svg = _SVG_CACHE[name] = (_ICON_DIR / f"{name}.svg").read_text()
    return svg


def _uniquify_ids(svg):
    # A handful of vendored marks (e.g. google-drive.svg) carry their own
    # <mask>/<linearGradient> ids referenced via url(#id) - fine the one
    # time they're inlined, but {% icon %} inlines the raw SVG verbatim on
    # every call, and this same icon legitimately appears more than once
    # on one page at once (e.g. Server Integrations' badge and Import &
    # Export -> Automatic Backups' badge, both always in the DOM since
    # Alpine tabs hide with CSS rather than removing markup). Two elements
    # sharing one id is invalid HTML/SVG, and the browser resolves every
    # url(#id) reference to whichever element got that id first - so the
    # second inlined copy's mask/gradient points at the first copy's,
    # which usually renders it blank. Suffixing every id (and the
    # references to it) with a counter unique to this call sidesteps that
    # - a no-op for the common case (most icons have no ids at all).
    ids = set(_ID_RE.findall(svg))
    if not ids:
        return svg
    suffix = f"-{next(_ID_COUNTER)}"
    for raw_id in ids:
        svg = svg.replace(f'id="{raw_id}"', f'id="{raw_id}{suffix}"')
        svg = svg.replace(f"#{raw_id})", f"#{raw_id}{suffix})")
    return svg


@register.simple_tag
def icon(name, css_class="w-4 h-4"):
    # An icon without ids comes out the same every time: kept, like the file
    # (a Discover page draws about 300 of them).
    if not settings.DEBUG and name in _SVG_CACHE:  # (cleared together)
        out = _OUT_CACHE.get((name, css_class))
        if out is not None:
            return out
    raw = _read_svg(name)
    svg = _uniquify_ids(raw)
    # Match bare "<svg" so the class lands right whatever follows it.
    # aria-hidden/focusable="false" once here instead of at each of the
    # ~100 call sites - every one of these is decorative (the accessible
    # name, where one's needed, always comes from the enclosing button's
    # own title/aria-label, never from the icon itself), so screen
    # readers should skip straight past it instead of announcing the raw
    # SVG or double-announcing alongside adjacent visible text.
    # The interface icons are Phosphor Regular (static/icons/LICENSES):
    # filled outlines on a 256 grid. The "ph" class gives them the extra
    # stroke from DESIGN.md (app.css: 4.2 normal, 3.7 navbar, 3.9 menus,
    # 5.5 small). Filled icons (*-fill) and brand marks (other viewBoxes)
    # get no stroke and are left exactly as drawn.
    if 'viewBox="0 0 256 256"' in svg and not name.endswith("-fill"):
        css_class = f"ph {css_class}"
    svg = mark_safe(svg.replace("<svg", f'<svg class="{css_class}" aria-hidden="true" focusable="false"', 1))
    if not settings.DEBUG and svg is not raw and not _ID_RE.search(raw):
        _OUT_CACHE[(name, css_class)] = svg
    return svg


@register.simple_tag
def poster_action_icons(kind):
    """The poster buttons' icons (0.213.0): every state's icon is in the
    markup and app.css shows the one that fits the button's data-state, so
    an instant change (static/js/actions.js) is an attribute and a text,
    never new markup. pa-ico-play is the old outline play the Discover list
    layout keeps; pa-ico-playf the filled one of the poster buttons. A tag,
    not an include: it's on every poster, twice."""
    if kind == "watch":
        return mark_safe(
            f'<span class="pa-ico pa-ico-check">{icon("check")}</span>'
            f'<span class="pa-ico pa-ico-play">{icon("play")}</span>'
            f'<span class="pa-ico pa-ico-playf">{icon("play-fill")}</span>'
        )
    return mark_safe(f'<span class="pa-ico">{icon("list-checks")}</span>')
