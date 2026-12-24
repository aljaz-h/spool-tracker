"""Extra figures for the redesigned Stats page (mockup 12), from the profile's
own WatchEvents and the titles they point at. Real data only: a section with
nothing to show returns an empty value and the template leaves it out.

Two queries (the plays, then their titles) on a cache miss. Cached per profile
and day; see stats_extras for how a changed rating still shows at once. Used
only by stats.html via {% stats_extras %} (templatetags/activity_ui.py)."""

import logging
from collections import Counter, defaultdict
from datetime import timedelta

from django.db.models import Count, Max, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import MediaType, Title, WatchEvent

logger = logging.getLogger(__name__)
STATS_PAGE_TTL = 900  # the same window as selectors.STATS_PAGE_TTL

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _hours(minutes):
    """Minutes as "211h", "12.8h" under ten, "1h 49m" under two hours."""
    if minutes < 120:
        h, m = divmod(round(minutes), 60)
        return f"{h}h {m:02d}m" if h else f"{m}m"
    hours = minutes / 60
    return f"{hours:.1f}h" if hours < 10 else f"{round(hours):,}h"


def _names(value):
    """Title.cast / directors: a list of names or of {"name": ...} dicts."""
    out = []
    for v in value or []:
        name = v.get("name") if isinstance(v, dict) else v
        if isinstance(name, str) and name.strip():
            out.append(name.strip())
    return out


def stats_extras(profile):
    if profile is None:
        return {}
    events = WatchEvent.objects.filter(profile=profile)
    today = timezone.localdate()
    # Cached per profile and day. The WatchEvent signal deletes the key
    # (selectors.invalidate_profile_stats_cache), and the fingerprint below
    # catches the writes that skip signals, such as clearing a rating with a
    # queryset .update(). Without this the page walked every play on every
    # load (~60 ms at 10k plays).
    from django.core.cache import cache

    fp = events.aggregate(n=Count("pk"), last=Max("pk"), at=Max("watched_at"), r=Sum("user_rating"))
    fp = (fp["n"], fp["last"], fp["at"].isoformat() if fp["at"] else None, fp["r"])
    key = stats_extras_cache_key(profile.pk, today)
    try:
        cached = cache.get(key)
    except Exception:
        logger.warning("Stats extras cache read failed for %s, continuing without cache", key, exc_info=True)
        cached = None
    if cached is not None and cached[0] == fp:
        return cached[1]
    value = _compute(events, today)
    try:
        cache.set(key, (fp, value), STATS_PAGE_TTL)
    except Exception:
        logger.warning("Stats extras cache write failed for %s, continuing without cache", key, exc_info=True)
    return value


def stats_extras_cache_key(profile_id, today):
    return f"stats:extras:{profile_id}:{today.isoformat()}"


def _compute(events, today):
    rows = list(
        events.annotate(minutes=Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)).values_list(
            "watched_at", "source", "title_id", "title__media_type", "episode_id", "user_rating", "minutes"
        )
    )
    year = today.year
    plays = []
    # The zone once, not timezone.localtime() per play: same result, but the
    # per-call lookup was a third of this page's time at 10k plays.
    tz = timezone.get_current_timezone()
    for watched_at, source, title_id, media_type, episode_id, rating, minutes in rows:
        local = watched_at.astimezone(tz)
        plays.append(
            {
                "at": local,
                "day": local.date(),
                "source": source or "",
                "title": title_id,
                "type": media_type,
                "is_movie": media_type == MediaType.MOVIE,
                "episode": episode_id,
                "rating": rating,
                "minutes": minutes or 0,
            }
        )
    if not plays:
        return {}
    plays.sort(key=lambda p: p["at"])
    year_plays = [p for p in plays if p["day"].year == year]

    # Spent watching this year, split movies / episodes, and the month bars.
    movie_min = sum(p["minutes"] for p in year_plays if p["is_movie"])
    ep_min = sum(p["minutes"] for p in year_plays if not p["is_movie"])
    total_min = movie_min + ep_min
    months = []
    for i, label in enumerate(MONTHS):
        mp = [p for p in year_plays if p["day"].month == i + 1]
        months.append(
            {
                "label": label,
                "movies": sum(1 for p in mp if p["is_movie"]),
                "episodes": sum(1 for p in mp if not p["is_movie"]),
                "plays": len(mp),
                "future": i + 1 > today.month,
            }
        )
    top_month = max((m["plays"] for m in months), default=0) or 1
    for m in months:
        m["pct"] = round(m["plays"] * 100 / top_month)
        m["movie_pct"] = round(m["movies"] * 100 / m["plays"]) if m["plays"] else 0
    days_so_far = (today - today.replace(month=1, day=1)).days + 1
    spent = {
        "year": year,
        "days": int(total_min // (24 * 60)),
        "hours": int(total_min % (24 * 60) // 60),
        "movie_hours": _hours(movie_min),
        "episode_hours": _hours(ep_min),
        "movie_pct": round(movie_min * 100 / total_min) if total_min else 0,
        "episode_pct": 100 - round(movie_min * 100 / total_min) if total_min else 0,
        "per_month": _hours(total_min / today.month),
        "per_week": _hours(total_min * 7 / days_so_far),
        "per_day": _hours(total_min / days_so_far),
        "months": months,
        "has_plays": bool(year_plays),
    }

    # Headline tiles.
    by_day = Counter(p["day"] for p in plays)
    record_day, record_plays = max(by_day.items(), key=lambda kv: (kv[1], kv[0])) if by_day else (None, 0)
    ep_by_day = Counter(p["day"] for p in year_plays if not p["is_movie"])
    tiles = {
        "movies_year": sum(1 for p in year_plays if p["is_movie"]),
        "movies_all": sum(1 for p in plays if p["is_movie"]),
        "episodes_year": sum(1 for p in year_plays if not p["is_movie"]),
        "episodes_all": sum(1 for p in plays if not p["is_movie"]),
        "record_day": record_day,
        "record_plays": record_plays,
        "binges": sum(1 for n in ep_by_day.values() if n >= 4),
    }

    # When: plays per hour (all time) and average hours per weekday.
    hours = [0] * 24
    for p in plays:
        hours[p["at"].hour] += 1
    top_hour = max(hours) or 1
    by_hour = [{"hour": h, "plays": n, "pct": round(n * 100 / top_hour), "label": f"{h:02d}" if h % 3 == 0 else ""} for h, n in enumerate(hours)]
    busiest = None
    if any(hours):
        # The busiest five-hour window (wrapping past midnight).
        start = max(range(24), key=lambda h: sum(hours[(h + i) % 24] for i in range(5)))
        busiest = f"{start:02d}:00 to {(start + 5) % 24:02d}:00"
        peak = max(range(24), key=lambda h: hours[h])
        for b in by_hour:
            b["peak"] = b["hour"] == peak
    weekday_min = [0] * 7
    for p in plays:
        weekday_min[p["day"].weekday()] += p["minutes"]
    first = plays[0]["day"] if plays else today
    span_days = (today - first).days + 1
    weekday_counts = [0] * 7
    for i in range(span_days):
        weekday_counts[(first + timedelta(days=i)).weekday()] += 1
    avg = [weekday_min[i] / weekday_counts[i] if weekday_counts[i] else 0 for i in range(7)]
    top_avg = max(avg) or 1
    by_weekday = [
        {"label": WEEKDAYS[i], "minutes": avg[i], "display": _hours(avg[i]) if avg[i] else "", "pct": round(avg[i] * 100 / top_avg), "peak": avg[i] == max(avg) and avg[i] > 0}
        for i in range(7)
    ]

    # Titles: most watched, where the time went, ratings.
    title_ids = {p["title"] for p in plays}
    titles = Title.objects.in_bulk(title_ids)
    per_title = defaultdict(lambda: {"plays": 0, "minutes": 0, "episodes": set()})
    for p in plays:
        t = per_title[p["title"]]
        t["plays"] += 1
        t["minutes"] += p["minutes"]
        if p["episode"]:
            t["episodes"].add(p["episode"])
    latest_rating = {}
    for p in plays:
        if p["rating"]:
            latest_rating[p["title"]] = p["rating"]

    def ranked(want_movies, limit):
        rows = [
            {
                "title": titles[tid],
                "plays": v["plays"],
                "episodes": len(v["episodes"]),
                "watched": _hours(v["minutes"]) if v["minutes"] else "",
                "rating": latest_rating.get(tid),
            }
            for tid, v in per_title.items()
            if tid in titles and (titles[tid].media_type == MediaType.MOVIE) == want_movies
        ]
        rows.sort(key=lambda r: (-r["plays"], r["title"].name.lower()))
        return rows[:limit]

    all_min = sum(v["minutes"] for v in per_title.values()) or 1
    time_went = sorted(
        ({"title": titles[tid], "minutes": v["minutes"], "display": _hours(v["minutes"])} for tid, v in per_title.items() if tid in titles and v["minutes"]),
        key=lambda r: -r["minutes"],
    )[:5]
    top_min = time_went[0]["minutes"] if time_went else 1
    for r in time_went:
        r["share"] = round(r["minutes"] * 1000 / all_min) / 10
        r["pct"] = round(r["minutes"] * 100 / top_min)
    ratings = Counter(latest_rating.values())
    top_r = max(ratings.values(), default=0) or 1
    rating_bars = [{"score": s, "count": ratings.get(s, 0), "pct": round(ratings.get(s, 0) * 100 / top_r)} for s in range(1, 11)]
    peak_score = max(ratings, key=lambda s: (ratings[s], s)) if ratings else None
    for b in rating_bars:
        b["peak"] = b["score"] == peak_score
    rated = sum(ratings.values())

    # Synced from: each play's source; a blank source is a play logged in Spool.
    labels = dict(WatchEvent.Source.choices)
    src = Counter(p["source"] for p in plays)
    synced = [
        {"label": "Logged in Spool" if s == "" else labels.get(s, s.title()), "plays": n, "pct": round(n * 100 / len(plays))}
        for s, n in src.most_common()
    ]

    # Countries, people and studios: only from the metadata the titles carry.
    countries = Counter()
    actors, directors, studios = Counter(), Counter(), Counter()
    for tid in per_title:
        t = titles.get(tid)
        if t is None:
            continue
        for c in [c.strip() for c in (t.country or "").split(",") if c.strip()]:
            countries[c] += 1
        for name in _names(t.cast)[:10]:
            actors[name] += 1
        for name in _names(t.directors):
            directors[name] += 1
        for s in [t.studio, t.network]:
            if s:
                studios[s] += 1
    n_titles = len(per_title) or 1
    country_rows = [{"name": c, "titles": n, "pct": round(n * 100 / n_titles)} for c, n in countries.most_common(4)]
    people = {
        "actors": [{"name": n, "titles": c} for n, c in actors.most_common(5)],
        "directors": [{"name": n, "titles": c} for n, c in directors.most_common(5)],
        "studios": [{"name": n, "titles": c} for n, c in studios.most_common(5)],
    }

    return {
        "spent": spent,
        "tiles": tiles,
        "by_hour": by_hour,
        "busiest": busiest,
        "by_weekday": by_weekday,
        "most_movies": ranked(True, 4),
        "most_shows": ranked(False, 4),
        "time_went": time_went,
        "time_went_total": _hours(all_min),
        "ratings": rating_bars if rated else [],
        "rated": rated,
        "rating_avg": round(sum(s * n for s, n in ratings.items()) / rated, 1) if rated else None,
        "synced": synced,
        "countries": country_rows,
        "country_count": len(countries),
        "people": people if any(people.values()) else None,
    }
