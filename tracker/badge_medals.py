"""Badge and level medals as inline SVG (mockups 13, 58 and 59): a faceted
metal rim, a faceted enamel face in the category's colour, a glyph, and a
tier tag. Milestones have no medal: the glyph itself is the badge, drawn as
flat layers in the tier's colour.

Only flat shapes: no gradients, filters, ids or outside files, so any number
of medals can sit on one page. The output is cached per combination.

Glyphs: Phosphor Fill (MIT), see static/icons/LICENSES/ and badge_glyphs.py.
"""

import math
from functools import lru_cache

from django.utils.html import escape
from django.utils.safestring import mark_safe

from .badge_glyphs import GLYPHS as PHOSPHOR


def _glyphs():
    from .badges import BADGES

    return {b.key: PHOSPHOR[b.icon] for b in BADGES}


# Glyph paths on a 256 x 256 viewBox, one per badge (its Phosphor icon).
GLYPHS = _glyphs()

CATEGORY_GLYPHS = {
    "milestones": PHOSPHOR["star"],
    "movies": PHOSPHOR["film-slate"],
    "tv": PHOSPHOR["television"],
    "anime": PHOSPHOR["flower-lotus"],
    "people": PHOSPHOR["users"],
    "genres": PHOSPHOR["mask-happy"],
    "discovery": PHOSPHOR["binoculars"],
    "habits": PHOSPHOR["calendar-check"],
    "household": PHOSPHOR["house"],
    "oneoffs": PHOSPHOR["crown-simple"],
}

LOCK_GLYPH = PHOSPHOR["lock"]

COLORS = {
    "milestones": "#d9a441",
    "movies": "#b5574d",
    "tv": "#4f7fb0",
    "anime": "#a9587c",
    "people": "#b0703f",
    "genres": "#7768b0",
    "discovery": "#7f8a3c",
    "habits": "#3f8f8c",
    "household": "#5b8f5f",
    "oneoffs": "#8f7f55",
    "level": "#8a5f1c",
}

BRONZE, SILVER, GOLD = "#a8714a", "#a9aeb6", "#d9a441"
PLATINUM, DIAMOND = "#86cbbb", "#8cb4f2"
# Tier 1-2 bronze, 3-4 silver, 5-6 gold, 7-8 platinum, 9-10 diamond.
TIER_RIMS = {1: BRONZE, 2: BRONZE, 3: SILVER, 4: SILVER, 5: GOLD, 6: GOLD, 7: PLATINUM, 8: PLATINUM, 9: DIAMOND,
             10: DIAMOND}
RIM_NAMES = (("Bronze", BRONZE), ("Silver", SILVER), ("Gold", GOLD), ("Platinum", PLATINUM), ("Diamond", DIAMOND))
OFF_RIM, OFF_FACE, OFF_GLYPH = "#3d3d42", "#2b2b2f", "#66666c"

# Milestones: a colour per tier, 1 to 10.
MILESTONE_COLORS = ("#949aa3", "#94a866", "#58a86c", "#46aa9d", "#4c9dcf", "#5a7ce0", "#8b6ae0", "#c25abb",
                    "#da565b", "#e8a63c")
# The level medal's face, one colour per rank (Newcomer ... Legend); its rim
# goes up every two ranks.
RANK_FACES = ("#6d6d75", "#6b7f5a", "#4f8a78", "#3f86a0", "#4d72b0", "#6a63b5", "#8f57a8", "#ad4f74", "#b5533f",
              "#a8741c")
RANK_RIMS = (BRONZE, BRONZE, SILVER, SILVER, GOLD, GOLD, PLATINUM, PLATINUM, DIAMOND, DIAMOND)


def tier_rim(tier):
    return TIER_RIMS[max(1, min(int(tier), 10))]


def milestone_color(tier):
    return MILESTONE_COLORS[max(1, min(int(tier), 10)) - 1]


def _ring(count, radius, offset=-90.0, inner=None):
    points = []
    for i in range(count):
        a = math.radians(offset + 360 / count * i)
        r = inner if inner and i % 2 else radius
        points.append((50 + r * math.cos(a), 50 + r * math.sin(a)))
    return points


SHAPES = {
    "movies": _ring(8, 44, -67.5),
    "tv": [(12, 12), (50, 6), (88, 12), (88, 50), (74, 76), (50, 94), (26, 76), (12, 50)],
    "anime": _ring(12, 47, inner=37),
    "people": _ring(7, 46),
    "genres": [(50, 3), (96, 50), (50, 97), (4, 50)],
    "discovery": _ring(6, 46, -90),
    "habits": _ring(14, 44, -90 + 180 / 14),
    "household": [(50, 5), (91, 36), (85, 88), (15, 88), (9, 36)],
    "oneoffs": _ring(10, 46, -90),
    "level": _ring(20, 47, inner=42),
}


def _mix(color, amount):
    """Lighten (amount > 0) or darken (amount < 0) a #rrggbb colour."""
    target, k = (255 if amount > 0 else 0), min(1, abs(amount))
    parts = (int(color[i : i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(f"{math.floor(v + (target - v) * k + 0.5):02x}" for v in parts)


def _pts(points):
    return " ".join(f"{x:.1f},{y:.1f}" for x, y in points)


def _band(outer, inner, color, contrast):
    """The metal between two outlines, each side lit from the top left."""
    out, n = [], len(outer)
    for i, p in enumerate(outer):
        j = (i + 1) % n
        q = outer[j]
        dx, dy = q[0] - p[0], q[1] - p[1]
        length = math.hypot(dx, dy) or 1
        light = dy / length * -0.55 + -dx / length * -0.83
        out.append(f'<polygon points="{_pts([p, q, inner[j], inner[i]])}" fill="{_mix(color, light * contrast)}"/>')
    return "".join(out)


def _number(number, cy, face):
    """The level number on a medal: smaller for two digits, smaller again for "100"."""
    size = {1: 42, 2: 36}.get(len(number), 27)
    out = []
    for drop, color in ((14.5, _mix(face, -0.6)), (13, "#fff3da")):
        out.append(
            f'<text x="50" y="{cy + drop - (42 - size) / 3:.1f}" text-anchor="middle" font-size="{size}" '
            f'font-weight="800" letter-spacing="{-1.5 if len(number) > 2 else 0}" fill="{color}">{number}</text>'
        )
    return "".join(out)


def _draw(shape, *, rim, face, off, glyph, glyph_size, tag="", number="", ribbon=False, label=""):
    outer = SHAPES[shape]
    n = len(outer)
    cy = sum(y for _, y in outer) / n

    def scaled(k):
        return [(50 + (x - 50) * k, cy + (y - cy) * k) for x, y in outer]

    mid, core = scaled(0.8), scaled(0.745)
    out = []
    if ribbon:
        out.append(f'<polygon points="28,66 50,74 46,118 36,109 24,115" fill="{_mix(face, -0.38)}"/>')
        out.append(f'<polygon points="72,66 50,74 54,118 64,109 76,115" fill="{_mix(face, -0.22)}"/>')
    out.append(_band(outer, mid, rim, 0.42))
    out.append(_band(mid, core, _mix(face, -0.3), -0.35))
    for i, p in enumerate(core):
        q = core[(i + 1) % n]
        mx, my = (p[0] + q[0]) / 2 - 50, (p[1] + q[1]) / 2 - cy
        light = (mx * -0.55 + my * -0.83) / (math.hypot(mx, my) or 1)
        out.append(f'<polygon points="{_pts([p, q, (50, cy)])}" fill="{_mix(face, light * (0.05 if off else 0.13) - 0.04)}"/>')
    if glyph:
        x, y = 50 - glyph_size / 2, cy - glyph_size / 2 - (4 if tag else 0)
        k = glyph_size / 256
        ink = OFF_GLYPH if off else _mix(face, 0.86)
        for drop, color in ((1.8, _mix(face, -0.5)), (0, ink)):
            out.append(f'<path transform="translate({x:.2f} {y + drop:.2f}) scale({k:.4f})" fill="{color}" d="{glyph}"/>')
    if number:
        out.append(_number(number, cy, face))
    if tag:
        ty = max(y for _, y in outer) - (16 if shape in ("tv", "genres") else 13)
        wide = len(tag) > 1
        w = 4 if wide else 0
        dark = [(37 - w, ty), (63 + w, ty), (69 + w, ty + 8.5), (63 + w, ty + 17), (37 - w, ty + 17), (31 - w, ty + 8.5)]
        plate = [(38.4 - w, ty + 2.2), (61.6 + w, ty + 2.2), (66 + w, ty + 8.5), (61.6 + w, ty + 14.8),
                 (38.4 - w, ty + 14.8), (34 - w, ty + 8.5)]
        out.append(f'<polygon points="{_pts(dark)}" fill="#1b1b1d"/><polygon points="{_pts(plate)}" fill="{_mix(rim, 0.22)}"/>')
        out.append(f'<text x="50" y="{ty + 12.6:.1f}" text-anchor="middle" font-size="11.5" font-weight="800" fill="#1a1409">{tag}</text>')
    a11y = f'role="img" aria-label="{escape(label)}"' if label else 'aria-hidden="true"'
    return mark_safe(
        f'<svg class="badge-medal" viewBox="0 0 100 {120 if ribbon else 102}" {a11y} focusable="false">{"".join(out)}</svg>'
    )


def _layered(glyph, color, off=False, label=""):
    """A Milestone (mockup 58): the glyph itself, as flat layers - a dark copy
    7% lower (55% darker), a second copy 3.5% lower (36% darker), the glyph
    in the tier's colour, and its left half 20% lighter. The left half is a
    nested viewport that clips to it, so there are no ids."""
    base = OFF_FACE if off else color
    top = _mix(OFF_GLYPH, -0.2) if off else color
    k = 88 / 256
    x0, y0 = 6, 4

    def path(dy, fill):
        return f'<path transform="translate({x0} {y0 + dy:.2f}) scale({k:.4f})" fill="{fill}" d="{glyph}"/>'

    out = [
        path(7, _mix(base, -0.55)),
        path(3.5, _mix(base, -0.36)),
        path(0, top),
        f'<svg x="0" y="0" width="50" height="102" viewBox="0 0 50 102" overflow="hidden">{path(0, _mix(top, 0.2))}</svg>',
    ]
    a11y = f'role="img" aria-label="{escape(label)}"' if label else 'aria-hidden="true"'
    return mark_safe(f'<svg class="badge-medal badge-glyph" viewBox="0 0 100 102" {a11y} focusable="false">{"".join(out)}</svg>')


@lru_cache(maxsize=2048)
def badge_medal(key, category, tier=0, masked=False, label=""):
    """One badge. tier 0 is drawn grey; masked hides which badge it is."""
    off = not tier or masked
    if category == "milestones" and not masked:
        return _layered(GLYPHS[key], milestone_color(tier or 1), off=off, label=label)
    return _draw(
        category,
        rim=OFF_RIM if off else (GOLD if category == "oneoffs" else tier_rim(tier)),
        face=OFF_FACE if off else COLORS[category],
        off=off,
        glyph=LOCK_GLYPH if masked else GLYPHS[key],
        glyph_size=32 if category in ("genres", "oneoffs") else 36,
        tag="" if off or category == "oneoffs" else str(tier),
        label=label,
    )


@lru_cache(maxsize=32)
def category_medal(category, label=""):
    """The gold medal with a ribbon beside a category's name. Milestones
    have no medal: a gold star."""
    if category == "milestones":
        return _layered(CATEGORY_GLYPHS["milestones"], GOLD, label=label)
    return _draw(
        category, rim=GOLD, face=COLORS[category], off=False, glyph=CATEGORY_GLYPHS[category],
        glyph_size=32 if category == "genres" else 36, ribbon=True, label=label,
    )


@lru_cache(maxsize=256)
def level_medal(level, label="", ribbon=True):
    """The level medal: the level number on a face in its rank's colour, the
    rim one metal up every two ranks (bronze ... diamond)."""
    level = max(1, min(int(level), 100))
    rank = (level - 1) // 10
    return _draw(
        "level", rim=RANK_RIMS[rank], face=RANK_FACES[rank], off=False, glyph="", glyph_size=0,
        number=str(level), ribbon=ribbon, label=label,
    )


@lru_cache(maxsize=128)
def level_dot(level):
    """The level on an avatar's corner: too small for the faceted medal, so
    a plain disc in the rank's colour with the rim's metal round it and a
    large number - a pill for three digits, so "100" stays readable."""
    level = max(1, min(int(level), 100))
    rank = (level - 1) // 10
    number = str(level)
    wide = len(number) > 2
    w = 150 if wide else 100
    size = 58 if len(number) > 1 else 66
    return mark_safe(
        f'<svg class="badge-medal" viewBox="0 0 {w} 100" aria-hidden="true" focusable="false">'
        f'<rect x="4" y="4" width="{w - 8}" height="92" rx="46" fill="{RANK_FACES[rank]}" stroke="{RANK_RIMS[rank]}" stroke-width="8"/>'
        f'<text x="{w / 2:.0f}" y="{50 + size * 0.36:.1f}" text-anchor="middle" font-size="{size}" font-weight="800" '
        f'fill="#fff3da">{number}</text></svg>'
    )
