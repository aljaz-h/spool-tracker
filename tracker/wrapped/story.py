"""The story ("Play your year", wrapped-prompt.md Part 3, mockup 64): one
fact per card, in a fixed order, built from the page's own data. A card
without data is left out. Year and All time have at most 10 cards, a month
at most 6. Each card also carries a plain sentence for screen readers."""

import calendar

from . import page as wrapped_page

MAX_CARDS = {wrapped_page.MONTH: 6, wrapped_page.YEAR: 10, wrapped_page.ALL: 10}
MONTH_KINDS = ("opening", "time", "top", "next", "best_day", "last")
GRID_CELLS = 80  # the time card's dots: 10 across, 8 down


def _long_day(d):
    return f"{calendar.month_name[d.month]} {d.day}"


def _ordinal(n):
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _every(n):
    return wrapped_page.NUMBER_WORDS[n] if n < len(wrapped_page.NUMBER_WORDS) else wrapped_page._n(n)


def _plural(n, one, many):
    return one if n == 1 else many


def _opening(profile, period, data):
    text = f"{profile.display_name}, {'here is' if period.kind == wrapped_page.ALL else 'this was'} your"
    return {"kind": "opening", "label": text, "big": period.name, "long": period.kind != wrapped_page.YEAR,
            "bg": data["hero"]["backdrop"], "sr": f"{text} {period.name}."}


def _time(period, data):
    minutes = data["minutes"]
    if not minutes:
        return None
    days, hours = divmod(minutes // 60, 24)
    card = {"kind": "time", "label": "You watched for"}
    if days:
        card["big"] = wrapped_page._n(days)
        text = f"{_plural(days, 'day', 'days')} and {_plural(hours, '1 hour', f'{hours} hours')}" if hours else _plural(days, "day", "days")
        every = round(data["days"] / (minutes / 1440))
        if every >= 2:
            text += f". That's one day in every {_every(every)}."
            if every <= GRID_CELLS // 2:
                card["grid"] = [i % every == 0 for i in range(GRID_CELLS)]
        elif data["days"] > 1:
            text += ". That's more than half of all your days."
        else:
            text += "."
        card["text"] = text
    elif minutes >= 60:
        card["big"] = wrapped_page._n(minutes // 60)
        card["text"] = _plural(minutes // 60, "hour.", "hours.")
    else:
        card["big"] = wrapped_page._n(minutes)
        card["text"] = _plural(minutes, "minute.", "minutes.")
    card["sr"] = f"You watched for {card['big']} {card['text']}"
    return card


def _top(data):
    top5 = data["hero"].get("top5") or []
    if not top5:
        return None
    t = top5[0]
    if t["episodes"]:
        detail = f"{wrapped_page._n(t['episodes'])} {_plural(t['episodes'], 'episode', 'episodes')}, {t['hours']}"
    elif t["plays"] > 1:
        detail = f"Watched {wrapped_page.times_text(t['plays'])}, {t['hours']}"
    else:
        detail = t["hours"]
    return {"kind": "top", "label": "Your number one", "name": t["name"], "text": detail, "poster": t["poster"],
            "bg": t.get("backdrop") or "", "sr": f"Your number one: {t['name']}, {detail}."}


def _next(data):
    rows = [{"name": t["name"], "poster": t["poster"], "hours": f"{wrapped_page._n(round(t['minutes'] / 60))} h"}
            for t in (data["hero"].get("top5") or [])[1:5]]
    if not rows:
        return None
    return {"kind": "next", "label": "After that came", "rows": rows,
            "sr": "After that came " + ", ".join(f"{r['name']} ({r['hours'][:-2]} hours)" for r in rows) + "."}


def _first(period, data):
    moments = data.get("moments") or []
    if not moments:
        return None
    m = moments[0]
    label = {wrapped_page.YEAR: "First one of the year", wrapped_page.MONTH: "First one of the month"}.get(period.kind, "Your first")
    return {"kind": "first", "label": label, "name": m["name"], "text": f"{m['when']}. {m['what']}.", "bg": m["backdrop"],
            "sr": f"{label}: {m['name']}, {m['when']}."}


def _personality(data):
    for row in data.get("stood_out") or []:
        for tile in row if isinstance(row, (list, tuple)) else [row]:
            if isinstance(tile, dict) and tile.get("label") == "You were":
                return tile["headline"]
    return None


def _best_day(period, data):
    best = data.get("best_day")
    if not best or best["plays"] < 2:
        return None
    if best["episodes"] == best["plays"]:
        what = "episodes"
    elif not best["episodes"]:
        what = "movies"
    else:
        what = "episodes and movies"
    card = {"kind": "best_day", "label": best["label"], "big": wrapped_page._n(best["plays"]),
            "text": f"{what} in one day.", "bg": best.get("backdrop", ""),
            "sr": f"{best['label']}: {best['plays']} {what} in one day."}
    you = _personality(data) if period.kind != wrapped_page.MONTH else None
    if you:
        card["text"] = f"{what} in one day. That makes you"
        card["name"] = you
        card["sr"] += f" That makes you {you}."
    return card


def _run(profile, data):
    tile = next((t for t in data.get("tiles") or [] if t.get("label") == "days in a row"), None)
    if not tile or "start" not in tile:
        return None
    text = f"From {_long_day(tile['start'])} to {_long_day(tile['end'])}"
    from django.db.models import Max

    from tracker.models import ProfileBadgeTier

    # The person's own Streak keeper badge when they have one, else a flame.
    tier = ProfileBadgeTier.objects.filter(profile=profile, badge_key="streak_keeper").aggregate(t=Max("tier"))["t"]
    return {"kind": "run", "tier": tier or 0, "label": "Your longest run", "name": f"{tile['value']} days in a row", "text": text,
            "sr": f"Your longest run: {tile['value']} days in a row, from {_long_day(tile['start'])} to {_long_day(tile['end'])}."}


def _home(household):
    if not household:
        return None
    who = household["who"]
    place = next((i for i, w in enumerate(who) if w["me"]), None)
    if place is None:
        return None
    rows = who[:4] if place < 4 else who[:3] + [who[place]]
    return {"kind": "home", "label": "At home, you came", "big": _ordinal(place + 1), "who": rows,
            "sr": f"At home, you came {_ordinal(place + 1)}: " + ", ".join(f"{w['profile'].display_name} {w['hours']}" for w in rows) + "."}


def _badges(data):
    b = data.get("badges")
    if not b:
        return None
    return {"kind": "badges", "label": "Your badges", "name": b["headline"], "text": b["detail"], "level": b["level"],
            "icons": b.get("icons") or [], "sr": f"Your badges: {b['headline']}. {b['detail']}"}


def _last(period, data):
    moments = data.get("moments") or []
    if len(moments) < 2:
        return None
    m = moments[-1]
    label = {wrapped_page.YEAR: "Last one of the year", wrapped_page.MONTH: "Last one of the month"}.get(period.kind, "Your latest")
    text = f"{m['when']}."
    if period.kind == wrapped_page.YEAR:
        text += f" See you in {period.year + 1}."
    share = {wrapped_page.YEAR: "Share your year", wrapped_page.MONTH: "Share your month"}.get(period.kind, "Share your recap")
    return {"kind": "last", "label": label, "name": m["name"], "text": text, "bg": m["backdrop"], "share": share,
            "sr": f"{label}: {m['name']}, {text}"}


def cards(profile, period, data, household=None):
    """The story's cards, in order. An empty list when nothing was watched."""
    if not data.get("has_plays"):
        return []
    found = [
        _opening(profile, period, data), _time(period, data), _top(data), _next(data), _first(period, data),
        _best_day(period, data), _run(profile, data), _home(household), _badges(data), _last(period, data),
    ]
    out = [c for c in found if c]
    if period.kind == wrapped_page.MONTH:
        out = [c for c in out if c["kind"] in MONTH_KINDS]
    out = out[: MAX_CARDS[period.kind]]
    for i, c in enumerate(out):
        c["n"] = i + 1
        c.setdefault("bg", "")
    return out
