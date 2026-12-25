"""Extra figures for the redesigned Stats page (mockup 12), from the profile's
own WatchEvents and the titles they point at. Real data only: a section with
nothing to show returns an empty value and the template leaves it out.

Two queries (the plays, then their titles) on a cache miss, for every period.
Cached per profile, period and day; see stats_extras for how a changed rating
still shows at once. Used only by stats.html via {% stats_extras %}
(templatetags/activity_ui.py).

Periods (the switch left of Export, ?period=): "30d" is today and the 29 days
before it, "year" is January 1 to today (the default), "all" has no start.
Days are the profile's own local days (views.stats runs in its time zone)."""

import logging
from collections import Counter, defaultdict
from datetime import timedelta

from django.db.models import Count, Max, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Episode, MediaType, Title, WatchEvent, WatchProgress
from .selectors import format_hm as _hm
from .show_progress import released_total
from .wrapped.entries import split_countries

logger = logging.getLogger(__name__)
STATS_PAGE_TTL = 900  # the same window as selectors.STATS_PAGE_TTL

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _names(value):
    """Title.cast / directors: a list of names or of {"name": ...} dicts."""
    out = []
    for v in value or []:
        name = v.get("name") if isinstance(v, dict) else v
        if isinstance(name, str) and name.strip():
            out.append(name.strip())
    return out


PERIODS = ("30d", "year", "all")
DEFAULT_PERIOD = "year"


def parse_period(value):
    """?period= as one of PERIODS; anything else is the current year."""
    return value if value in PERIODS else DEFAULT_PERIOD


def period_start(period, today):
    """The first local day a period counts, or None for all time."""
    if period == "30d":
        return today - timedelta(days=29)
    if period == "year":
        return today.replace(month=1, day=1)
    return None


def period_labels(period, today):
    """How the page names a period: the switch, "Movies in 2026", "plays in the last 30 days"."""
    return {
        "30d": {"switch": "30 days", "in": "in the last 30 days", "of": "the last 30 days"},
        "year": {"switch": str(today.year), "in": f"in {today.year}", "of": str(today.year)},
        "all": {"switch": "All time", "in": "all time", "of": "all time"},
    }[period]


def stats_extras(profile, period=DEFAULT_PERIOD):
    if profile is None:
        return {}
    period = parse_period(period)
    events = WatchEvent.objects.filter(profile=profile)
    today = timezone.localdate()
    # Cached per profile and day. The WatchEvent signal deletes the key
    # (selectors.invalidate_profile_stats_cache), and the fingerprint below
    # catches the writes that skip signals, such as clearing a rating with a
    # queryset .update(). Without this the page walked every play on every
    # load (~60 ms at 10k plays).
    from django.core.cache import cache

    fp = events.aggregate(n=Count("pk"), last=Max("pk"), at=Max("watched_at"), r=Sum("user_rating"))
    from .selectors import title_meta_generation

    fp = (fp["n"], fp["last"], fp["at"].isoformat() if fp["at"] else None, fp["r"], title_meta_generation())
    key = stats_extras_cache_key(profile.pk, today, period)
    try:
        cached = cache.get(key)
    except Exception:
        logger.warning("Stats extras cache read failed for %s, continuing without cache", key, exc_info=True)
        cached = None
    if cached is not None and cached[0] == fp:
        return cached[1]
    value = _compute(events, today, period)
    try:
        cache.set(key, (fp, value), STATS_PAGE_TTL)
    except Exception:
        logger.warning("Stats extras cache write failed for %s, continuing without cache", key, exc_info=True)
    return value


def stats_extras_cache_key(profile_id, today, period=DEFAULT_PERIOD):
    # v4: 0.208.0 added the period, then period shows/streak/people detail; an older entry must not be read.
    return f"stats:extras:v4:{profile_id}:{period}:{today.isoformat()}"


TIME_OF_DAY = (("Morning", 5, 12), ("Afternoon", 12, 17), ("Evening", 17, 21), ("Night", 21, 5))


def _bars(win, period, today, start):
    """The plays chart in the Spent tile: months of the year, days of the last
    30 days, or years for all time. Each bar has its plays split movies /
    episodes and a height against the busiest bar."""

    def bar(label, ps, title, future=False):
        return {
            "label": label,
            "title": title,
            "movies": sum(1 for p in ps if p["is_movie"]),
            "episodes": sum(1 for p in ps if not p["is_movie"]),
            "plays": len(ps),
            "future": future,
        }

    bars = []
    by = defaultdict(list)
    if period == "year":
        for p in win:
            by[p["day"].month].append(p)
        for i, label in enumerate(MONTHS):
            bars.append(bar(label, by[i + 1], label, future=i + 1 > today.month))
    elif period == "30d":
        for p in win:
            by[p["day"]].append(p)
        for i in range(30):
            day = start + timedelta(days=i)
            name = f"{MONTHS[day.month - 1]} {day.day}"
            # A label every week, counted back from today, so today has one.
            bars.append(bar(name if (29 - i) % 7 == 0 else "", by[day], name))
    else:
        for p in win:
            by[p["day"].year].append(p)
        years = list(range(min(by) if by else today.year, today.year + 1))
        for y in years:
            bars.append(bar(str(y) if len(years) <= 12 else f"\u2019{y % 100:02d}", by[y], str(y)))
    top = max((b["plays"] for b in bars), default=0) or 1
    for b in bars:
        b["pct"] = round(b["plays"] * 100 / top)
        b["movie_pct"] = round(b["movies"] * 100 / b["plays"]) if b["plays"] else 0
    return bars


def _longest_run(days):
    """The most days in a row among a set of dates."""
    best = run = 0
    prev = None
    for d in sorted(days):
        run = run + 1 if prev is not None and (d - prev).days == 1 else 1
        best = max(best, run)
        prev = d
    return best


def _count_label(episodes, movies):
    """ "38 episodes, 1 movie" for a person or studio row."""
    bits = []
    if episodes:
        bits.append(f"{episodes:,} episode{'s' if episodes != 1 else ''}")
    if movies:
        bits.append(f"{movies:,} movie{'s' if movies != 1 else ''}")
    return ", ".join(bits)


def _compute(events, today, period=DEFAULT_PERIOD):
    rows = list(
        events.annotate(minutes=Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)).values_list(
            "watched_at", "source", "title_id", "title__media_type", "episode_id", "user_rating", "minutes", "profile_id"
        )
    )
    profile_id = rows[0][-1] if rows else None
    year = today.year
    plays = []
    # The zone once, not timezone.localtime() per play: same result, but the
    # per-call lookup was a third of this page's time at 10k plays.
    tz = timezone.get_current_timezone()
    for watched_at, source, title_id, media_type, episode_id, rating, minutes, _profile in rows:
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
    period = parse_period(period)
    start = period_start(period, today)
    # The period's plays: its start to today. For the year a play dated later
    # this year (a clock ahead) still counts, as it always did.
    if start is None:
        win = plays
    elif period == "year":
        win = [p for p in plays if p["day"].year == year]
    else:
        win = [p for p in plays if start <= p["day"] <= today]
    # The first day the period's averages count from: its start, or the first play for all time.
    span_start = start if start is not None else plays[0]["day"]
    span_days = max((today - span_start).days + 1, 1)

    # Spent watching in the period, split movies / episodes, and its bars.
    movie_min = sum(p["minutes"] for p in win if p["is_movie"])
    ep_min = sum(p["minutes"] for p in win if not p["is_movie"])
    total_min = movie_min + ep_min
    bars = _bars(win, period, today, start)
    # A month is a calendar month this year (as before); otherwise an average month of 30.44 days.
    months_so_far = today.month if period == "year" else max(span_days / 30.4375, 1)
    spent = {
        "year": year,
        "period": period,
        "days": int(total_min // (24 * 60)),
        "hours": int(total_min % (24 * 60) // 60),
        "movie_hours": _hm(movie_min),
        "episode_hours": _hm(ep_min),
        "movie_pct": round(movie_min * 100 / total_min) if total_min else 0,
        "episode_pct": 100 - round(movie_min * 100 / total_min) if total_min else 0,
        "per_month": _hm(total_min / months_so_far),
        "per_week": _hm(total_min * 7 / span_days),
        "per_day": _hm(total_min / span_days),
        "months": bars,
        "dense": len(bars) > 12,
        "has_plays": bool(win),
    }

    # Headline tiles.
    by_day = Counter(p["day"] for p in win)
    record_day, record_plays = max(by_day.items(), key=lambda kv: (kv[1], kv[0])) if by_day else (None, 0)
    ep_by_day = Counter(p["day"] for p in win if not p["is_movie"])
    tiles = {
        "movies_year": sum(1 for p in win if p["is_movie"]),
        "movies_all": sum(1 for p in plays if p["is_movie"]),
        "episodes_year": sum(1 for p in win if not p["is_movie"]),
        "episodes_all": sum(1 for p in plays if not p["is_movie"]),
        "record_day": record_day,
        "record_plays": record_plays,
        "binges": sum(1 for n in ep_by_day.values() if n >= 4),
        "longest_streak": _longest_run(by_day),
    }

    # Shows completed in the period: a completed show whose last play falls in it.
    if profile_id is not None:
        done = set(
            WatchProgress.objects.filter(
                profile_id=profile_id, status=WatchProgress.Status.COMPLETED, title__media_type__in=[MediaType.TV, MediaType.ANIME]
            ).values_list("title_id", flat=True)
        )
        last_play = {}
        for p in plays:
            if p["title"] in done:
                last_play[p["title"]] = p["day"]
        tiles["shows_completed"] = sum(1 for d in last_play.values() if (start is None or d >= start) and (period != "year" or d.year == year))

    # Movies / TV / anime share of the period's plays (the By type donut).
    types = Counter(p["type"] for p in win)

    def share(t):
        return round(types.get(t, 0) * 100 / len(win)) if win else 0

    split = {"movie_pct": share(MediaType.MOVIE), "tv_pct": share(MediaType.TV), "anime_pct": share(MediaType.ANIME)}
    type_min = Counter()
    for p in win:
        type_min[p["type"]] += p["minutes"]
    split["movie_hours"] = f"{round(type_min[MediaType.MOVIE] / 60):,}h"
    split["tv_hours"] = f"{round(type_min[MediaType.TV] / 60):,}h"
    split["anime_hours"] = f"{round(type_min[MediaType.ANIME] / 60):,}h"
    split["movie_end"] = split["movie_pct"]
    split["tv_end"] = split["movie_pct"] + split["tv_pct"]

    # When: plays per hour and average hours per weekday, in the period.
    hours = [0] * 24
    for p in win:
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
    for p in win:
        weekday_min[p["day"].weekday()] += p["minutes"]
    # Each weekday's average is over that weekday's days in the period so far.
    weekday_counts = [0] * 7
    for i in range(span_days):
        weekday_counts[(span_start + timedelta(days=i)).weekday()] += 1
    avg = [weekday_min[i] / weekday_counts[i] if weekday_counts[i] else 0 for i in range(7)]
    top_avg = max(avg) or 1
    by_weekday = [
        {"label": WEEKDAYS[i], "minutes": avg[i], "display": _hm(avg[i]) if avg[i] else "", "pct": round(avg[i] * 100 / top_avg), "peak": avg[i] == max(avg) and avg[i] > 0}
        for i in range(7)
    ]

    # Part of the day: plays in each part (the same parts as selectors.peak_hours).
    parts = Counter()
    for p in win:
        h = p["at"].hour
        for label, s, e in TIME_OF_DAY:
            if (s <= h < e) if s < e else (h >= s or h < e):
                parts[label] += 1
                break
    top_part = max(parts.values(), default=0)
    part_of_day = [
        {"label": label, "range": f"{s:02d}:00 - {e:02d}:00", "count": parts[label], "pct": round(parts[label] * 100 / top_part) if top_part else 0}
        for label, s, e in TIME_OF_DAY
    ]

    # Titles: most watched, where the time went, ratings.
    title_ids = {p["title"] for p in win}
    titles = Title.objects.in_bulk(title_ids)
    per_title = defaultdict(lambda: {"plays": 0, "minutes": 0, "episodes": set()})
    for p in win:
        t = per_title[p["title"]]
        t["plays"] += 1
        t["minutes"] += p["minutes"]
        if p["episode"]:
            t["episodes"].add(p["episode"])
    latest_rating = {}
    for p in win:
        if p["rating"]:
            latest_rating[p["title"]] = p["rating"]

    def ranked(want_movies, limit):
        rows = [
            {
                "title": titles[tid],
                "plays": v["plays"],
                "episodes": len(v["episodes"]),
                "watched": _hm(v["minutes"]) if v["minutes"] else "",
                "rating": latest_rating.get(tid),
            }
            for tid, v in per_title.items()
            if tid in titles and (titles[tid].media_type == MediaType.MOVIE) == want_movies
        ]
        rows.sort(key=lambda r: (-r["plays"], r["title"].name.lower()))
        return rows[:limit]

    all_min = sum(v["minutes"] for v in per_title.values()) or 1
    time_went = sorted(
        ({"title": titles[tid], "minutes": v["minutes"], "display": _hm(v["minutes"])} for tid, v in per_title.items() if tid in titles and v["minutes"]),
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
    src = Counter(p["source"] for p in win)
    synced = [
        {"label": "Logged in Spool" if s == "" else labels.get(s, s.title()), "plays": n, "pct": round(n * 100 / len(win))}
        for s, n in src.most_common()
    ]

    # Countries, people and studios: only from the metadata the titles carry.
    # Each person or studio counts its titles, and the episodes and movies
    # watched of them in the period ("38 episodes, 1 movie"), ranked by those.
    countries = Counter()
    actors, directors, studios = Counter(), Counter(), Counter()
    seen = {"actors": defaultdict(lambda: [0, 0]), "directors": defaultdict(lambda: [0, 0]), "studios": defaultdict(lambda: [0, 0])}
    for tid in per_title:
        t = titles.get(tid)
        if t is None:
            continue
        n_eps = len(per_title[tid]["episodes"])
        is_movie = t.media_type == MediaType.MOVIE

        def tally(kind, counter, name):
            counter[name] += 1
            seen[kind][name][0] += n_eps
            seen[kind][name][1] += 1 if is_movie else 0

        # "United States" and "United States of America" are one country.
        for c in split_countries(t.country):
            countries[c] += 1
        for name in _names(t.cast)[:10]:
            tally("actors", actors, name)
        for name in _names(t.directors):
            tally("directors", directors, name)
        for s in {t.studio, t.network} - {""}:
            if s:
                tally("studios", studios, s)
    n_titles = len(per_title) or 1
    country_rows = [{"name": c, "titles": n, "pct": round(n * 100 / n_titles)} for c, n in countries.most_common(4)]

    def top_people(kind, counter, limit=10):
        rows = [
            {"name": n, "titles": c, "episodes": seen[kind][n][0], "movies": seen[kind][n][1], "label": _count_label(*seen[kind][n]) or f"{c} title{'s' if c != 1 else ''}"}
            for n, c in counter.items()
        ]
        rows.sort(key=lambda r: (-(r["episodes"] + r["movies"]), -r["titles"], r["name"].lower()))
        return rows[:limit]

    people = {"actors": top_people("actors", actors), "directors": top_people("directors", directors), "studios": top_people("studios", studios)}

    # Release years: the period's titles by decade of release, each title once.
    decades = Counter(titles[tid].year // 10 * 10 for tid in per_title if tid in titles and titles[tid].year)
    top_decade = max(decades.values(), default=0)
    release_years = (
        {"decades": [{"label": f"{d % 100:02d}s", "count": n, "pct": round(n * 100 / top_decade)} for d, n in sorted(decades.items())]}
        if decades
        else None
    )

    # The top show's progress, "56 of 60": its episodes ever watched of the
    # ones it has, specials left out on both sides. One count query.
    most_shows = ranked(False, 4)
    if most_shows:
        top = most_shows[0]["title"]
        # TMDB's released total (cached only), never the local Episode rows (0.208.2).
        total = released_total(top, cached_only=True)
        if total:
            seen_eps = {p["episode"] for p in plays if p["title"] == top.pk and p["episode"]}
            watched = Episode.objects.filter(pk__in=seen_eps, season__gt=0).count() if seen_eps else 0
            most_shows[0]["progress"] = {"seen": min(watched, total), "total": total, "pct": round(min(watched, total) * 100 / total)}

    return {
        "spent": spent,
        "tiles": tiles,
        "split": split,
        "part_of_day": part_of_day,
        "release_years": release_years,
        "by_hour": by_hour,
        "busiest": busiest,
        "by_weekday": by_weekday,
        "most_movies": ranked(True, 4),
        "most_shows": most_shows,
        "time_went": time_went,
        "time_went_total": _hm(all_min),
        "ratings": rating_bars if rated else [],
        "rated": rated,
        "rating_avg": round(sum(s * n for s, n in ratings.items()) / rated, 1) if rated else None,
        "synced": synced,
        "countries": country_rows,
        "country_count": len(countries),
        "people": people if any(people.values()) else None,
    }
