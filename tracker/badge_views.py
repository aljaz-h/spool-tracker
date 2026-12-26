"""Badges page, badge detail popup and pinning (the engine is tracker/badges.py)."""

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render
from django.views.decorators.http import require_POST

from . import badges, viewing
from .models import Profile

FILTERS = (
    ("all", "All"),
    ("earned", "Earned"),
    ("progress", "In progress"),
    ("complete", "Completed"),
    ("locked", "Not earned"),
)
SORTS = (("progress", "Progress"), ("rarity", "Rarity"), ("name", "Name"))


def _me(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    return profile


def _target(request, me):
    """The profile whose badges are shown: ?profile=, defaulting to the signed-in one."""
    raw = request.GET.get("profile") or request.POST.get("profile")
    if raw and raw.isdigit() and int(raw) != me.pk:
        other = Profile.objects.filter(pk=int(raw)).first()
        if other is None:
            raise Http404
        return other
    return me


def _matches(card, flt):
    done = card["tiers_done"]
    if flt == "earned":
        return done > 0
    if flt == "progress":
        return not card["complete"] and card["count"] > 0
    if flt == "complete":
        return card["complete"]
    if flt == "locked":
        return done == 0
    return True


def _sort_key(sort):
    if sort == "name":
        return lambda c: c["name"].lower()
    if sort == "rarity":
        # The rarest tier held first; badges with nothing earned last.
        return lambda c: (c["rarest_holders"] is None, c["rarest_holders"] or 0, c["name"].lower())
    # Furthest along first: tiers done, then progress toward the next one.
    return lambda c: (-c["tiers_done"], -c["percent"], c["name"].lower())


def _join(items):
    items = [str(i) for i in items]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _rims():
    """How tiers work: the grey rim, then one row per metal with the tiers it
    covers and their real XP (badges.TIER_XP, badge_medals.TIER_RIMS)."""
    from . import badge_medals

    rows = [{"tier": 0, "name": "Not earned", "tiers": "Grey until tier 1", "xp": "0 XP"}]
    for name, colour in (("Bronze", badge_medals.BRONZE), ("Silver", badge_medals.SILVER), ("Gold", badge_medals.GOLD)):
        tiers = [t for t in range(1, badges.TIER_COUNT + 1) if badge_medals.TIER_RIMS[min(t, 5)] == colour]
        if not tiers:
            continue
        rows.append({
            "tier": tiers[-1],
            "name": name,
            "tiers": f"Tier{'s' if len(tiers) > 1 else ''} {_join(tiers)}",
            "xp": f"{_join(badges.TIER_XP[t - 1] for t in tiers)} XP",
        })
    return rows


# The page's order (mockup 13b): Anime and Household share a row.
PAGE_ORDER = ("movies", "tv", "anime", "household", "habits", "unique")


def _lay_out(groups):
    """Mockup 13b's order, and which tiles go half width: two neighbours of
    four badges or fewer share a row (whatever the filter left), any other
    tile spans the page, so the grid never leaves a hole."""
    groups = sorted(groups, key=lambda g: PAGE_ORDER.index(g["category"].key) if g["category"].key in PAGE_ORDER else 99)
    i = 0
    while i < len(groups):
        g = groups[i]
        g["half"] = False
        nxt = groups[i + 1] if i + 1 < len(groups) else None
        if nxt is not None and len(g["visible"]) <= 4 and len(nxt["visible"]) <= 4:
            g["half"] = nxt["half"] = True
            i += 2
            continue
        i += 1
    return groups


def _add_page_extras(data):
    """What the redesigned page (mockup 13) draws besides the cards, all from
    profile_cards: "Almost there" (the four badges closest to their next tier),
    the level bars (one per level, taller as they go, the current one filled
    to its percent), each category's share of tiers and the first-badge hint."""
    cards = [c for g in data["categories"] for c in g["cards"]]
    open_cards = [c for c in cards if not c["masked"] and not c["complete"] and c["count"] > 0]
    data["almost"] = sorted(open_cards, key=lambda c: (-c["percent"], c["name"].lower()))[:4]
    for c in data["almost"]:
        c["next_tier"] = c["tiers_done"] + 1
    names = {c.key: c.name for c in badges.CATEGORIES}
    for c in cards:
        c["category_name"] = names.get(c["category"], "")
        c["next_tier"] = c["tiers_done"] + 1
    current = data["level"].level
    count = len(data["levels"]) or 1
    for lv in data["levels"]:
        lv["height"] = round(30 + 70 * (lv["level"] - 1) / max(count - 1, 1))
        lv["current"] = lv["level"] == current
    data["level_count"] = len(data["levels"])
    data["tier_steps"] = [{"tier": i + 1, "xp": xp} for i, xp in enumerate(badges.TIER_XP)]
    data["rims"] = _rims()
    for g in data["categories"]:
        g["pct"] = round(g["tiers_done"] * 100 / g["tiers_total"]) if g["tiers_total"] else 0
    # Mockup 27 "Your first badge is close": nothing earned yet, but a real
    # next badge to point at.
    data["first_badge"] = data["almost"][0] if not data["badges_earned"] and data["almost"] else None
    if data["first_badge"] is None and not data["badges_earned"]:
        visible = [c for c in cards if not c["masked"]]
        data["first_badge"] = min(visible, key=lambda c: (c["target"] or 0, c["name"].lower())) if visible else None


@login_required
def badges_page(request):
    me = _me(request)
    target = _target(request, me)
    flt = request.GET.get("filter", "all")
    sort = request.GET.get("sort", "progress")
    if flt not in dict(FILTERS):
        flt = "all"
    if sort not in dict(SORTS):
        sort = "progress"
    hidden = not badges.visible_to(me, target)
    data = None if hidden else badges.profile_cards(target)
    if data:
        _add_page_extras(data)
        key = _sort_key(sort)
        for group in data["categories"]:
            group["visible"] = sorted((c for c in group["cards"] if _matches(c, flt)), key=key)
        data["categories"] = _lay_out([g for g in data["categories"] if g["visible"]])
    query_base = f"profile={target.pk}&" if target.pk != me.pk else ""

    def link(**changes):
        params = {"filter": flt, "sort": sort, **changes}
        return f"?{query_base}filter={params['filter']}&sort={params['sort']}"

    return render(
        request,
        "tracker/badges.html",
        {
            "target": target,
            "is_self": target.pk == me.pk,
            "hidden": hidden,
            "hidden_title": f"{target.display_name} keeps their badges private.",
            "data": data,
            "filters": [{"label": label, "url": link(filter=key), "active": key == flt} for key, label in FILTERS],
            # The sort menu carries plain sort names; the page builds the address
            # itself (CodeQL #26), and the view above still accepts only SORTS.
            "sorts": [{"label": label, "key": key, "active": key == sort} for key, label in SORTS],
            "filter": flt,
            "household": Profile.objects.order_by("display_name"),
            "vh": viewing.header(request, "badges", me, target),
        },
    )


def _detail_response(request, me, target, key):
    detail = badges.badge_detail(target, key)
    if detail is None:
        raise Http404
    is_self = target.pk == me.pk
    pinned = key in (me.pinned_badges or [])
    limit = badges.pin_limit(badges.level_info(me.badge_xp).level)
    used = len([k for k in (me.pinned_badges or []) if k in badges.BADGE_BY_KEY])
    return render(
        request,
        "tracker/partials/badge_detail.html",
        {
            "d": detail,
            "target": target,
            "is_self": is_self,
            "can_pin": is_self and detail["card"]["tiers_done"] > 0,
            "pinned": pinned,
            "pins_free": max(0, limit - used),
            "pin_limit": limit,
        },
    )


@login_required
def badge_detail(request, key):
    me = _me(request)
    target = _target(request, me)
    if not badges.visible_to(me, target):
        raise Http404
    return _detail_response(request, me, target, key)


@login_required
@require_POST
def badge_pin(request, key):
    me = _me(request)
    badges.pin_badge(me, key, request.POST.get("pinned") == "1")
    return _detail_response(request, me, me, key)
