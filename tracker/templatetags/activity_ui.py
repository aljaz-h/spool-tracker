"""Presentation helpers for the Activity pages (History, Stats, Badges,
Household - redesign phase 6). Only maths over data the views already pass;
no queries of their own unless the docstring says so."""

from django import template
from django.db.models import OuterRef, Subquery
from django.utils import timezone

register = template.Library()


def _events_of(item):
    """A History grid item is a WatchEvent or a binge-group dict."""
    if isinstance(item, dict):
        return item.get("timeline_events") or item.get("events") or []
    return [item]


@register.filter
def hour_slots(items):
    """Twelve two-hour slots for a History day (mockup 11's day rail):
    on = something was watched in that slot (local time)."""
    on = [False] * 12
    for item in items or []:
        for event in _events_of(item):
            watched_at = getattr(event, "watched_at", None)
            if watched_at is not None:
                on[timezone.localtime(watched_at).hour // 2] = True
    return [{"on": v, "label": f"{i * 2:02d}:00" if i in (0, 6) else ""} for i, v in enumerate(on)]


@register.filter
def day_summary(group):
    """"2 movies, 5 episodes, 2h 00m" for a History day head (commas, no dots)."""
    bits = []
    if group.get("movie_count"):
        n = group["movie_count"]
        bits.append(f"{n} movie{'s' if n != 1 else ''}")
    if group.get("episode_count"):
        n = group["episode_count"]
        bits.append(f"{n} episode{'s' if n != 1 else ''}")
    if group.get("total_duration"):
        bits.append(group["total_duration"])
    return ", ".join(bits)


@register.filter
def heat_total(weeks):
    """Sum of a heatmap grid's day counts."""
    return sum(c["count"] for week in weeks or [] for c in week if c)


@register.filter
def heat_level_class(level):
    return f"heat-l{level}"


@register.filter
def pct_of(value, total):
    """value as a whole percent of total (0 when total is 0)."""
    try:
        value, total = float(value or 0), float(total or 0)
    except (TypeError, ValueError):
        return 0
    return round(value * 100 / total) if total else 0


@register.filter
def month_spans(month_labels):
    """The heatmap's per-week month labels ("Jan", None, None, ...) as
    [{"label", "span"}] runs, so each month name centres under its weeks."""
    names = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    runs = []
    for label in month_labels or []:
        if label or not runs:
            num = names.index(label[:3]) + 1 if label and label[:3] in names else None
            runs.append({"label": label or "", "span": 1, "num": num, "num_2": f"{num:02d}" if num else ""})
        else:
            runs[-1]["span"] += 1
    return runs


@register.filter
def count_noun(n, noun):
    """1 -> "1 day", 1041 -> "1,041 days"."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


@register.filter
def short_range(label):
    """"S1E12–S1E13" -> "S1E12–E13" (the season is said once when it is the same)."""
    import re

    m = re.fullmatch(r"S(\d+)E(\d+)–S(\d+)E(\d+)", label or "")
    if m and m.group(1) == m.group(3):
        return f"S{m.group(1)}E{m.group(2)}–E{m.group(4)}"
    return label


@register.simple_tag
def household_now(members, limit=4):
    """The cards across the top of Household (mockup 14): for each member who
    shares their activity, what they are watching right now (Profile.
    watching_now, from the Nuvio sync) or else their latest play; a show still
    in progress says its next episode, as its Home card does (cached data only).
    Returns [{profile, title, live, label, percent, backdrop, at, next_up}]."""
    from tracker.models import Profile, TitleFanartCache, WatchEvent

    members = list(members or [])[:limit]
    cards, title_ids = [], set()
    latest = {}
    need = [m.pk for m in members if m.watching_now is None]
    if need:
        # Only each member's newest play, picked in the database: loading
        # every play and keeping the first per member grew with history
        # size (10k plays took ~300 ms of Python on every Household load).
        newest = (
            WatchEvent.objects.filter(profile_id=OuterRef("pk"))
            .order_by("-watched_at", "-pk")
            .values("pk")[:1]
        )
        newest_ids = Profile.objects.filter(pk__in=need).annotate(newest=Subquery(newest)).values("newest")
        for event in WatchEvent.objects.filter(pk__in=newest_ids).select_related("title", "episode"):
            latest[event.profile_id] = event
    for m in members:
        title = m.watching_now
        if title is not None:
            label = m.watching_label
            if m.watching_season and m.watching_episode:
                label = f"Season {m.watching_season}, episode {m.watching_episode}"
            percent = round(m.watching_percent) if m.watching_percent is not None else None
            cards.append({"profile": m, "title": title, "live": True, "label": label, "percent": percent, "at": m.watching_changed_at})
        elif m.pk in latest:
            event = latest[m.pk]
            title = event.title
            if event.episode:
                label = f"Last watched S{event.episode.season}E{event.episode.episode}"
            else:
                label = "Last watched"
            card = {"profile": m, "title": title, "live": False, "label": label, "percent": None, "at": event.watched_at}
            if event.episode:
                # Mockup 14: a show still in progress says what's next, with the same
                # progress line as its Home card (cached TMDB data only, never a call).
                from tracker import selectors
                from tracker.integrations import tmdb

                with tmdb.cache_only():
                    nxt = selectors.continue_watching(m, limit=1, title_id=title.pk)
                if nxt and nxt[0].get("season") and nxt[0].get("episode_number"):
                    card["label"] = f"Next up, S{nxt[0]['season']}E{nxt[0]['episode_number']}"
                    card["next_up"] = True
                    if nxt[0].get("percent") is not None:
                        card["percent"] = round(nxt[0]["percent"])
            cards.append(card)
        else:
            continue
        title_ids.add(title.pk)
    art = dict(
        TitleFanartCache.objects.filter(title_id__in=title_ids).exclude(backdrop_url="").values_list("title_id", "backdrop_url")
    )
    for c in cards:
        c["backdrop"] = art.get(c["title"].pk, "")
    return cards


@register.simple_tag
def taste_matches(profile):
    """Household's Taste match tile: the signed-in profile against every
    other profile that shares its activity (selectors.taste_compatibility_
    many, the Stats page's own figure), best match first."""
    from tracker import selectors
    from tracker.models import Profile

    if profile is None:
        return []
    others = Profile.objects.exclude(pk=profile.pk).filter(share_activity=True).order_by("display_name")
    rows = [c for c in selectors.taste_compatibility_many(profile, others) if c is not None]
    return sorted(rows, key=lambda c: -c["overlap_pct"])


@register.filter
def ago_short(when):
    """"3 hours ago" (the largest unit only) for a datetime."""
    from django.utils.timesince import timesince

    if not when:
        return ""
    part = timesince(when).split(",")[0].replace("\xa0", " ")
    return "just now" if part.startswith("0 ") else part + " ago"


@register.filter
def others_than(profiles, profile):
    """profiles without profile (by pk)."""
    pk = getattr(profile, "pk", None)
    return [p for p in profiles or [] if p.pk != pk]


@register.simple_tag(takes_context=True)
def stats_extras(context, profile, period="year"):
    """The redesigned Stats page's extra figures (tracker/stats_page.py) for a
    period ("30d", "year", "all"): two queries over the profile's own plays
    and their titles. views.stats has usually worked them out already
    (stats_sx), and then they are not asked for twice."""
    from tracker.stats_page import stats_extras as compute

    if "stats_sx" in context:
        return context["stats_sx"]
    return compute(profile, period)
