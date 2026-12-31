"""Template pieces for badges and levels: the medals (tracker/badge_medals.py,
mockup 13b) for a badge, a level and a category heading, the level medal on an
avatar, and the unlock toasts / level-up popup."""

from django import template
from django.utils.html import format_html

from tracker import badge_medals, badges

register = template.Library()


def _shown(profile, viewer):
    """badges.visible_to, the one rule: nothing without a viewer."""
    return profile is not None and viewer is not None and badges.visible_to(viewer, profile)


@register.filter
def badge_level(profile, viewer=None):
    """A profile's level number as `viewer` may see it ({{ p|badge_level:active_profile }}),
    or "" when it's hidden from them (badges.visible_to)."""
    return badges.level_info(profile.badge_xp).level if _shown(profile, viewer) else ""


@register.filter
def badge_level_name(profile, viewer=None):
    return badges.level_info(profile.badge_xp).name if _shown(profile, viewer) else ""


@register.simple_tag
def level_medal(level, size="sm"):
    """A level's medal: the number on its rank's colour, the rim one metal up
    every two ranks. With its ribbon only at the large size; small ones
    (lists, avatars) go without."""
    level = max(1, min(int(level), badges.MAX_LEVEL))
    medal = badge_medals.level_medal(level, f"Level {level}, {badges.level_name(level)}", size == "lg")
    return format_html('<span class="medal medal-{}">{}</span>', size, medal)


@register.inclusion_tag("tracker/badges/level_dot.html", takes_context=True)
def level_dot(context, profile, own=False, size=""):
    """The small level medal on an avatar's corner, only where the signed-in
    profile (active_profile) may see it (badges.visible_to). own=True is
    the signed-in profile's own avatar."""
    if profile is None or (not own and not _shown(profile, context.get("active_profile"))):
        return {"level": ""}
    info = badges.level_info(profile.badge_xp)
    return {"level": info.level, "name": info.name, "size": size, "digits": len(str(info.level)),
            "svg": badge_medals.level_dot(info.level)}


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
    """How tiers work: a TV medal at a tier (0 is the grey one)."""
    return format_html('<span class="bdg bdg-md" aria-hidden="true">{}</span>', badge_medals.badge_medal("marathoner", "tv", tier, False))


@register.filter
def badge_bar_color(card):
    """A badge's progress bar: its category's colour lightened by 18%, grey
    while no tier is earned."""
    if not card.get("tiers_done") or card.get("masked"):
        return badge_medals.OFF_GLYPH
    if card.get("milestone"):  # the colour of the tier it is on (mockup 58)
        return badge_medals.MILESTONE_COLORS[min(card["tiers_done"], len(badge_medals.MILESTONE_COLORS)) - 1]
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
        # The medal shows the tier just reached.
        card = badges.badge_card(badge, {badge.key: 0}, {row.tier: row}, {}, 1)
        card["state"] = "earned"
        # "Bonfire is now Blaze" for a Milestone; "Marathoner, tier 7" for the rest.
        if badge.milestone and row.tier > 1:
            line = f"{badges.tier_name(badge, row.tier - 1)} is now {badges.tier_name(badge, row.tier)}"
        elif badge.milestone:
            line = f"{badge.name}: {badges.tier_name(badge, row.tier)}"
        elif badge.one_off:
            line = badge.name
        else:
            line = f"{badge.name}, tier {row.tier}"
        items.append({"badge": badge, "tier": row.tier, "xp": row.xp, "card": card, "line": line})
    ups = [
        {"level": lv.level, "name": badges.level_up_name(lv), "xp": lv.xp_total, "pins": badges.pin_limit(lv.level),
         "new_pin": badges.pin_limit(lv.level) > badges.pin_limit(lv.level - 1)}
        for lv in levels
    ]
    return {"tiers": items, "levels": ups[-1:]}

@register.simple_tag
def tier_icon(key, category, tier, size="sm"):
    """A badge drawn at a given tier (the popup's ladder, a Milestone's next
    tier at the end of its bar)."""
    return format_html('<span class="bdg bdg-{}" aria-hidden="true">{}</span>', size,
                       badge_medals.badge_medal(key, category, int(tier), False))


@register.filter
def milestone_color(tier):
    """A Milestone tier's colour (its bar and its name)."""
    return badge_medals.milestone_color(tier or 1)
