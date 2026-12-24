"""Template pieces for badges and levels: the medals (tracker/badge_medals.py,
mockup 13b) for a badge, a level and a category heading, the level medal on an
avatar, and the unlock toasts / level-up popup."""

from django import template
from django.utils.html import format_html

from tracker import badge_medals, badges

register = template.Library()


@register.filter
def badge_level(profile):
    """A profile's level number, or "" when it keeps its badges to itself.
    (The signed-in profile's own medal is drawn with {% level_dot own=True %}.)"""
    if profile is None or not getattr(profile, "show_badges", True):
        return ""
    return badges.level_info(profile.badge_xp).level


@register.filter
def badge_level_name(profile):
    if profile is None or not getattr(profile, "show_badges", True):
        return ""
    return badges.level_info(profile.badge_xp).name


@register.simple_tag
def level_medal(level, size="sm"):
    """A level's medal: bronze to level 3, silver to 6, gold from 7. With its
    ribbon only at the large size; small ones (lists, avatars) go without."""
    level = max(1, min(int(level), len(badges.LEVELS)))
    medal = badge_medals.level_medal(level, f"Level {level}, {badges.level_name(level)}", size == "lg")
    return format_html('<span class="medal medal-{}">{}</span>', size, medal)


@register.inclusion_tag("tracker/badges/level_dot.html")
def level_dot(profile, own=False, size=""):
    """The small level medal on an avatar's corner. Nothing is drawn for
    someone who turned badges off (own=True overrides that for the signed-in
    profile's own avatar)."""
    if profile is None or (not own and not getattr(profile, "show_badges", True)):
        return {"level": ""}
    info = badges.level_info(profile.badge_xp)
    return {"level": info.level, "name": info.name, "size": size, "svg": badge_medals.level_medal(info.level, "", False)}


@register.simple_tag
def badge_icon(card, size="md"):
    """One badge's medal: its category's shape, its own glyph, the rim of the
    tiers it holds (grey at tier 0). A hidden badge shows only a lock: its
    key never reaches the medal, so nothing in the drawing gives it away."""
    masked = bool(card.get("masked"))
    medal = badge_medals.badge_medal(
        "hidden" if masked else card["key"], card["category"], 0 if masked else card["tiers_done"], masked
    )
    return format_html('<span class="bdg bdg-{}" aria-hidden="true">{}</span>', size, medal)


@register.simple_tag
def category_medal(category):
    """The gold medal with a ribbon beside a category's heading."""
    return format_html('<span class="bdg-cat-medal" aria-hidden="true">{}</span>', badge_medals.category_medal(category))


@register.simple_tag
def tier_medal(tier):
    """How tiers work: a Movies medal at a tier (0 is the grey one)."""
    return format_html('<span class="bdg bdg-md" aria-hidden="true">{}</span>', badge_medals.badge_medal("projectionist", "movies", tier, False))


@register.filter
def badge_bar_color(card):
    """A badge's progress bar: its category's colour lightened by 18%, grey
    while no tier is earned."""
    if not card.get("tiers_done") or card.get("masked"):
        return badge_medals.OFF_GLYPH
    return badge_medals._mix(badge_medals.COLORS[card["category"]], 0.18)


@register.inclusion_tag("tracker/badges/unlocks.html", takes_context=True)
def badge_unlocks(context):
    """Tier toasts and the level-up popup for what was unlocked since the last
    full page: shown once, then marked shown. Skipped on partial responses
    (the next full page shows them)."""
    request = context.get("request")
    profile = context.get("active_profile")
    if request is None or profile is None or request.headers.get("HX-Request"):
        return {"tiers": [], "levels": []}
    tiers, levels = badges.pending_unlocks(profile)
    items = []
    for row in tiers:
        badge = badges.BADGE_BY_KEY.get(row.badge_key)
        if badge is None:
            continue
        card = badges.badge_card(badge, {badge.key: 0}, {row.tier: row}, {}, 1)
        card["state"] = "earned"
        card["category"] = badge.category
        # The medal shows the tier just reached (built from that one row, the
        # card alone would always say tier 1).
        card["tiers_done"] = row.tier
        items.append({"badge": badge, "tier": row.tier, "xp": row.xp, "card": card})
    ups = [
        {"level": lv.level, "name": badges.level_name(lv.level), "xp": lv.xp_total, "pins": badges.pin_limit(lv.level)}
        for lv in levels
    ]
    return {"tiers": items, "levels": ups[-1:]}
