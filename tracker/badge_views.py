"""Badges page, badge detail popup and pinning (the engine is tracker/badges.py).

0.214.0 (mockups 58 and 59): one category at a time. /badges/ opens on
Milestones, /badges/category/<key>/ is each of the others, so back, reload and
links work; switching only swaps the right side (#bdg-panel) over htmx.
"""

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import badge_medals, badges, viewing
from .models import Profile

SORTS = (("progress", "Progress"), ("rarity", "Rarity"), ("name", "Name"))
DEFAULT_CATEGORY = "milestones"
NOTICE = "Badges now go up to tier 10 and levels up to 100. Your badges and XP are all still here."
# 0.215.2: only for profiles whose XP went down (badges.recount_without_rare_bonus).
RARE_XP_NOTICE_TEXT = "Rare tiers no longer give extra XP, so your level may be lower. Your badges are all still here."


def _notices(me, target):
    """The one-time messages for your own badges page, oldest first."""
    if target.pk != me.pk:
        return []
    out = []
    if not me.badges_notice_closed:
        out.append(NOTICE)
    if badges.RARE_XP_NOTICE in (me.pending_notices or []):
        out.append(RARE_XP_NOTICE_TEXT)
    return out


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


def _sort_key(sort):
    if sort == "name":
        return lambda c: c["name"].lower()
    if sort == "rarity":
        # The rarest tier held first; badges with nothing earned last.
        return lambda c: (c["rarest_holders"] is None, c["rarest_holders"] or 0, c["name"].lower())
    # Furthest along first: tiers done, then progress toward the next one.
    # A hidden one-off stays last whatever the order.
    return lambda c: (c["masked"], -c["tiers_done"], -c["percent"], c["name"].lower())


def _join(items):
    items = [str(i) for i in items]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _rims():
    """How it works: one row per metal, the tiers it covers and their XP."""
    rows = []
    for name, colour in badge_medals.RIM_NAMES:
        tiers = [t for t in range(1, badges.MAX_TIERS + 1) if badge_medals.TIER_RIMS[t] == colour]
        rows.append({
            "tier": tiers[-1],
            "name": name,
            "tiers": f"Tiers {_join(tiers)}",
            "xp": f"{_join(f'{badges.TIER_XP[t - 1]:,}' for t in tiers)} XP",
        })
    return rows


def _columns(n):
    """3 or 4 cards a row, whichever leaves the fewest gaps (4 on a tie)."""
    return min((4, 3), key=lambda cols: (-n) % cols)


def almost_there(cards, limit=3):
    """The badges closest to their next tier, at most one per category (the
    same on every category's page)."""
    open_cards = [c for c in cards if not c["masked"] and not c["complete"] and c["count"] > 0 and c["target"]]
    open_cards.sort(key=lambda c: (-c["count"] / c["target"], c["name"].lower()))
    picked, seen = [], set()
    for c in open_cards:
        if c["category"] in seen:
            continue
        seen.add(c["category"])
        picked.append(c)
        if len(picked) == limit:
            break
    return picked


def how_it_works():
    """The "How it works" popup's figures."""
    ranks = [{"rank": i + 1, "name": name, "level": i * badges.LEVELS_PER_RANK + 1,
              "levels": f"Levels {i * badges.LEVELS_PER_RANK + 1}-{(i + 1) * badges.LEVELS_PER_RANK}",
              "floor": f"{badges.level_floor(i * badges.LEVELS_PER_RANK + 1):,}"}
             for i, name in enumerate(badges.RANKS)]
    total_xp = sum(badges.base_xp(t, b) for b in badges.BADGES for t in range(1, b.tier_count + 1))
    return {
        "rims": _rims(),
        "tier_xp": [{"tier": i + 1, "xp": xp, "genre": badges.base_xp(i + 1, badges.BADGE_BY_KEY["genre_action"])}
                    for i, xp in enumerate(badges.TIER_XP)],
        "one_off_xp": badges.ONE_OFF_XP,
        "ranks": ranks,
        "top_xp": f"{badges.LEVEL_FLOORS[-1]:,}",
        "total_xp": f"{total_xp:,}",
        "total_badges": badges.TOTAL_BADGES,
        "tiered_badges": len(badges.TIERED),
        "one_offs": badges.TOTAL_BADGES - len(badges.TIERED),
        "total_tiers": badges.TOTAL_TIERS,
    }


def _category_url(key, target, me, sort=None):
    url = reverse("badges") if key == DEFAULT_CATEGORY else reverse("badges_category", args=[key])
    params = []
    if target.pk != me.pk:
        params.append(f"profile={target.pk}")
    if sort and sort != "progress":
        params.append(f"sort={sort}")
    return url + ("?" + "&".join(params) if params else "")


def _page(request, category):
    me = _me(request)
    target = _target(request, me)
    if category not in badges.CATEGORY_BY_KEY:
        raise Http404
    sort = request.GET.get("sort", "progress")
    if sort not in dict(SORTS):
        sort = "progress"
    # Someone whose badges you may not see has no badges page for you
    # (the same as their detail popup): no lock, no "private" message.
    if not badges.visible_to(me, target):
        raise Http404
    data = badges.profile_cards(target)
    group = None
    nav = []
    if data:
        for g in data["categories"]:
            nav.append({"category": g["category"], "done": g["badges_done"], "total": g["badges_total"],
                        "url": _category_url(g["category"].key, target, me), "active": g["category"].key == category})
            if g["category"].key == category:
                group = g
        cards = group["cards"]
        if category != "milestones":
            cards = sorted(cards, key=_sort_key(sort))
        group["visible"] = cards
        group["cols"] = 3 if category == "milestones" else _columns(len(cards))
        data["almost"] = almost_there(data["cards"])
    context = {
        "target": target,
        "is_self": target.pk == me.pk,
        "data": data,
        "group": group,
        "category": category,
        "nav": nav,
        "sort": sort,
        "sorts": [{"label": label, "key": key, "active": key == sort} for key, label in SORTS],
        # The sort form adds profile (a hidden input) and sort itself.
        "sort_url": _category_url(category, target, target),
        "household": Profile.objects.order_by("display_name"),
        "notices": _notices(me, target),
        "vh": viewing.header(request, "badges", me, target),
    }
    if request.headers.get("HX-Request") and request.headers.get("HX-Target") == "bdg-panel" and data:
        # Only the right side, plus the category list's highlight.
        return render(request, "tracker/badges/panel.html", {**context, "oob_nav": True})
    return render(request, "tracker/badges.html", context)


@login_required
def badges_page(request):
    return _page(request, DEFAULT_CATEGORY)


@login_required
def badges_category(request, category):
    return _page(request, category)


@login_required
@require_POST
def badges_notice_close(request):
    """Closes the one-time messages shown together (both, if both were up)."""
    me = _me(request)
    me.badges_notice_closed = True
    me.pending_notices = [n for n in (me.pending_notices or []) if n != badges.RARE_XP_NOTICE]
    me.save(update_fields=["badges_notice_closed", "pending_notices"])
    return HttpResponse("")


def _detail_response(request, me, target, key):
    detail = badges.badge_detail(target, key, viewer=me)
    if detail is None:
        raise Http404
    is_self = target.pk == me.pk
    real_key = detail["badge"].key
    pinned = real_key in (me.pinned_badges or [])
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
def badges_how(request):
    """The "How it works" popup."""
    return render(request, "tracker/badges/how.html", {"how": how_it_works()})


@login_required
@require_POST
def badge_pin(request, key):
    me = _me(request)
    badges.pin_badge(me, key, request.POST.get("pinned") == "1")
    return _detail_response(request, me, me, key)
