"""0.219.0 (wrapped-prompt.md Part 2, mockup 63): the one Wrapped page for a
month, a year or all time. Every number comes from here, as plain data the
template only lays out; a section with nothing to say is left out (None or
an empty list), never shown empty.

The period's own numbers are cached (see `page_data`); the household part
reads other profiles' plays and their sharing switch, so it's worked out on
every view."""
import calendar
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.core.cache import cache
from django.db.models import Count, Max, Sum
from django.db.models.functions import Coalesce, TruncMonth
from django.urls import reverse
from django.utils import timezone

from tracker.models import Profile, ProfileBadgeTier, WatchEvent, WatchlistClearing, WatchListItem

from . import extras, numbers
from . import insights as ins
from .entries import history_entries, profile_tz
from .year_stats import _parse_watched_at

logger = logging.getLogger(__name__)

MONTH, YEAR, ALL = "month", "year", "all"
CACHE_VERSION = 2  # 2: the hero has the top five (0.219.3, story and picture)
CACHE_TTL = 60 * 60 * 24 * 7
MISSING_PICTURE_TTL = 60 * 10
# Shows and anime / TV / movies: the type colours of mockup 63. Amber marks
# the one highlight of a chart, nothing else.
TYPE_COLOURS = {"anime": "#b0688d", "tv": "#6f95c4", "movie": "#c9705f"}
TYPE_LABELS = {"anime": "Anime", "tv": "TV shows", "movie": "Movies"}
TOP_ROWS = 5
TASTE_ROWS = 6
CAST_PER_TITLE = 10  # the top-billed names; a long ensemble list says little
CLOSEST_MIN_COMMON = 10
NUMBER_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve")


@dataclass(frozen=True)
class Period:
    kind: str
    year: int = 0
    month: int = 0

    @property
    def since(self):
        if self.kind == MONTH:
            return date(self.year, self.month, 1)
        if self.kind == YEAR:
            return date(self.year, 1, 1)
        return date(1900, 1, 1)

    def until(self, today):
        if self.kind == MONTH:
            return date(self.year + self.month // 12, self.month % 12 + 1, 1)
        if self.kind == YEAR:
            return date(self.year + 1, 1, 1)
        return today + timedelta(days=1)

    def closed(self, today):
        return self.kind != ALL and self.until(today) <= today

    @property
    def label(self):
        if self.kind == MONTH:
            return f"{calendar.month_name[self.month]} {self.year}"
        if self.kind == YEAR:
            return str(self.year)
        return "All time"

    @property
    def name(self):
        """The big word of the hero and the ending: "2026", "December", "All time"."""
        if self.kind == MONTH:
            return calendar.month_name[self.month]
        return self.label

    @property
    def noun(self):
        return {MONTH: "month", YEAR: "year", ALL: "time on Spool"}[self.kind]

    def previous(self):
        if self.kind == MONTH:
            return Period(MONTH, self.year - (self.month == 1), 12 if self.month == 1 else self.month - 1)
        if self.kind == YEAR:
            return Period(YEAR, self.year - 1)
        return None

    @property
    def url(self):
        if self.kind == MONTH:
            return reverse("wrapped_month", args=[self.year, self.month])
        if self.kind == YEAR:
            return reverse("wrapped_year", args=[self.year])
        return reverse("wrapped_all_time")


def local_today(profile):
    return timezone.now().astimezone(profile_tz(profile)).date()


# ---- small text helpers ------------------------------------------------------


def _n(value):
    return f"{value:,}"


def watch_time(minutes):
    """"46 days and 16 hours", "16 hours and 5 minutes", "45 minutes"."""
    minutes = int(round(minutes))
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    if days:
        return ins._plural(days, "day") + (f" and {ins._plural(hours, 'hour')}" if hours else "")
    if hours:
        return ins._plural(hours, "hour") + (f" and {ins._plural(mins, 'minute')}" if mins else "")
    return ins._plural(mins, "minute")


def hours_text(minutes):
    """A row's value: "189 hours", "1 hour", "45 minutes"."""
    if minutes < 60:
        return ins._plural(int(minutes), "minute")
    return ins._plural(int(round(minutes / 60)), "hour")


def times_text(n):
    return {1: "1 time"}.get(n, f"{n} times")


def runtime_text(minutes):
    h, m = divmod(int(minutes or 0), 60)
    return f"{h}h {m:02d}m" if h else (f"{m}m" if m else "")


def _day(d):
    return f"{d:%b} {d.day}"


def _span(a, b):
    """"Jun 22 to 28", "Aug 3 to Oct 28", "Dec 30 to Jan 2"."""
    if a == b:
        return _day(a)
    if (a.year, a.month) == (b.year, b.month):
        return f"{_day(a)} to {b.day}"
    return f"{_day(a)} to {_day(b)}"


def count_word(n):
    return NUMBER_WORDS[n].capitalize() if n < len(NUMBER_WORDS) else _n(n)


def rows_of(n):
    """How n tiles fill rows of at most three with no hole: 4 -> 2+2, 5 -> 3+2."""
    if n <= 3:
        return [n] if n else []
    if n == 4:
        return [2, 2]
    rows = []
    while n > 0:
        take = 2 if n in (2, 4) else min(3, n)
        rows.append(take)
        n -= take
    return rows


def fill_rows(items):
    """Each item gets `span`, its share of a 6-column row, so every row is full."""
    out, i = [], 0
    for size in rows_of(len(items)):
        for item in items[i:i + size]:
            out.append({**item, "span": 6 // size})
        i += size
    return out


# ---- the cached part ---------------------------------------------------------


def _fingerprint(profile):
    """What the cached page depends on besides the signal-bumped generation:
    a cheap aggregate over the plays (catches writes that skip signals), the
    badge tiers, the Watchlist, the profile's zone and the title data
    generation."""
    from tracker.selectors import title_meta_generation

    ev = WatchEvent.objects.filter(profile=profile).aggregate(
        n=Count("pk"), last=Max("pk"), at=Max("watched_at"), r=Sum("user_rating")
    )
    tiers = ProfileBadgeTier.objects.filter(profile=profile).aggregate(n=Count("pk"), last=Max("pk"))
    wl = WatchListItem.objects.filter(watchlist__profile=profile, watchlist__is_watchlist=True).aggregate(
        n=Count("pk"), last=Max("pk")
    )
    cl = WatchlistClearing.objects.filter(profile=profile).aggregate(n=Count("pk"), last=Max("pk"))
    return (
        ev["n"], ev["last"], ev["at"].isoformat() if ev["at"] else None, ev["r"],
        tiers["n"], tiers["last"], wl["n"], wl["last"], cl["n"], cl["last"],
        profile_tz(profile).key, title_meta_generation(),
    )


def generation(profile_id):
    try:
        return cache.get(f"wrapped:page:gen:{profile_id}", 0)
    except Exception:
        return 0


def bump_generation(profile_id):
    """Called with the Stats cache invalidation (a play added, edited or
    removed): every cached Wrapped page of the profile is stale."""
    key = f"wrapped:page:gen:{profile_id}"
    try:
        try:
            cache.incr(key)
        except ValueError:  # not there yet (or a cache that keeps nothing)
            cache.set(key, 1, None)
    except Exception:
        logger.warning("Wrapped page generation bump failed for %s", profile_id, exc_info=True)


def page_data(profile, period, today=None):
    """The period's numbers, cached per profile, period and day (an open
    period moves with the day, a closed one only with the plays)."""
    today = today or local_today(profile)
    day = "closed" if period.closed(today) else today.isoformat()
    key = f"wrapped:page:v{CACHE_VERSION}:{profile.pk}:{period.kind}:{period.year}:{period.month}:{day}:{generation(profile.pk)}"
    fp = _fingerprint(profile)
    try:
        cached = cache.get(key)
    except Exception:
        cached = None
    if cached is not None and cached[0] == fp:
        return cached[1]
    value = build(profile, period, today)
    try:
        # No hero picture usually means TMDB didn't answer: try again soon.
        hero = value.get("hero") or {}
        ttl = CACHE_TTL if hero.get("backdrop") or not hero.get("top_title_id") else MISSING_PICTURE_TTL
        cache.set(key, (fp, value), ttl)
    except Exception:
        logger.warning("Wrapped page cache write failed for %s", key, exc_info=True)
    return value


def build(profile, period, today):
    since, until = period.since, period.until(today)
    entries = history_entries(profile, since, until)
    data = {"has_plays": bool(entries), "label": period.label, "plays": len(entries)}
    if not entries:
        return data
    tz = profile_tz(profile)
    for e in entries:
        e.local = _parse_watched_at(e.watched_at, tz)
    total = sum(e.runtime_minutes for e in entries)
    titles = _titles(entries)
    data["minutes"] = total
    data["watch_time"] = watch_time(total)
    data["hero"] = _hero(titles)
    data["tiles"] = _tiles(entries, total)
    data["chart"] = _chart(period, entries, today)
    data["split"] = _split(entries, total)
    data["compare"] = _compare(profile, period, entries, today)
    data["favourites"] = _favourites(titles)
    data["stood_out"], data["moments"] = _stood_out(profile, period, entries, since, until, tz)
    data["taste"] = _taste(entries, titles)
    data["badges"] = _badges(profile, period, since, until)
    data["best_day"] = _best_day(entries)
    data["days"] = max((min(until, today + timedelta(days=1)) - (entries[0].local.date() if period.kind == ALL else since)).days, 1)
    if period.kind == ALL:
        data["since_year"] = entries[0].local.year
        data["release"] = _release(titles, entries)
    return data


def _best_day(entries):
    """The day with the most plays (then the most time): for the story."""
    days = defaultdict(lambda: [0, 0, 0])  # plays, minutes, episodes
    for e in entries:
        if e.time_unknown:
            continue
        d = days[e.local.date()]
        d[0] += 1
        d[1] += e.runtime_minutes
        d[2] += 1 if e.episode_label else 0
    if not days:
        return None
    day, (plays, minutes, episodes) = max(days.items(), key=lambda kv: (kv[1][0], kv[1][1], -kv[0].toordinal()))
    on_day = Counter(e.title_id for e in entries if not e.time_unknown and e.local.date() == day)
    main = next(e for e in entries if e.title_id == on_day.most_common(1)[0][0])
    art = _backdrop({"backdrop": main.backdrop_url, "type": main.type, "tmdb_id": main.tmdb_id})
    return {"date": day, "label": f"{calendar.month_name[day.month]} {day.day}", "plays": plays,
            "episodes": episodes, "minutes": minutes, "hours": hours_text(minutes), "backdrop": art or ""}


# ---- titles ------------------------------------------------------------------


def _titles(entries):
    """Per title: name, type, plays, minutes, poster, backdrop."""
    out = {}
    for e in entries:
        t = out.get(e.title_id)
        if t is None:
            t = out[e.title_id] = {
                "id": e.title_id, "name": e.title, "type": e.type, "plays": 0, "minutes": 0,
                "poster": e.poster_url, "backdrop": e.backdrop_url, "url": reverse("title_detail", args=[e.title_id]),
                "episodes": 0, "tmdb_id": e.tmdb_id,
            }
        t["plays"] += 1
        t["minutes"] += e.runtime_minutes
        if e.episode_label:
            t["episodes"] += 1
    return out


def _backdrop(item):
    """Fanart's backdrop, else TMDB's (cached; a handful per page, and the
    page itself is cached)."""
    if not item.get("backdrop") and item.get("tmdb_id"):
        from . import artwork

        if artwork._enabled():
            item["backdrop"] = artwork._backdrop(item["type"], item["tmdb_id"])
    return item.get("backdrop", "")


def _hero(titles):
    """The number one title's backdrop and the posters fanned beside it."""
    ranked = sorted(titles.values(), key=lambda t: (t["minutes"], t["plays"]), reverse=True)
    top = next((t for t in ranked[:3] if _backdrop(t)), None)
    posters = [t["poster"] for t in ranked if t["poster"]][:5]
    first = ranked[0] if ranked else None
    # The top five by time, for the story and the share picture.
    top5 = [{"id": t["id"], "name": t["name"], "type": t["type"], "poster": t["poster"], "plays": t["plays"],
             "episodes": t["episodes"], "hours": hours_text(t["minutes"]), "minutes": t["minutes"]} for t in ranked[:5]]
    if top5:
        _backdrop(ranked[0])
        top5[0]["backdrop"] = ranked[0].get("backdrop", "")
    return {"backdrop": top["backdrop"] if top else "", "posters": posters,
            "top_title_id": first["id"] if first else None, "top_poster": first["poster"] if first else "",
            "top5": top5}


def _tiles(entries, total):
    tiles = []
    hours = int(round(total / 60))
    if hours:
        tiles.append({"value": _n(hours), "label": "hour watched" if hours == 1 else "hours watched"})
    elif total:
        tiles.append({"value": _n(total), "label": "minutes watched"})
    episodes = sum(1 for e in entries if e.episode_label)
    if episodes:
        tiles.append({"value": _n(episodes), "label": "episode" if episodes == 1 else "episodes"})
    movies = sum(1 for e in entries if e.type == "movie")
    if movies:
        tiles.append({"value": _n(movies), "label": "movie" if movies == 1 else "movies"})
    run = numbers.longest_run(e.local.date() for e in entries)
    if run.days >= 2:
        tiles.append({"value": _n(run.days), "label": "days in a row", "note": _span(run.start, run.end),
                      "start": run.start, "end": run.end})
    return tiles


def _chart(period, entries, today):
    """Days of a month, weeks of a year, years of all time: hours per bar,
    the best one amber."""
    minutes = Counter()
    if period.kind == MONTH:
        n = calendar.monthrange(period.year, period.month)[1]
        keys = list(range(1, n + 1))
        for e in entries:
            minutes[e.local.day] += e.runtime_minutes
        title = f"Your {period.name}, day by day"

        def label(k):
            return str(k) if k in (1, 8, 15, 22, 29) else ""

        def best_text(k):
            return f"Best day: {_day(date(period.year, period.month, k))}"
    elif period.kind == YEAR:
        first = date(period.year, 1, 1)
        last = date(period.year, 12, 31)
        keys = list(range((last - first).days // 7 + 1))
        for e in entries:
            minutes[(e.local.date() - first).days // 7] += e.runtime_minutes
        month_at = {}
        for m in range(1, 13):
            month_at.setdefault((date(period.year, m, 1) - first).days // 7, calendar.month_abbr[m])
        title = "Your year, week by week"

        def label(k):
            return month_at.get(k, "")

        def best_text(k):
            a = first + timedelta(days=7 * k)
            return f"Best week: {_span(a, min(a + timedelta(days=6), last))}"
    else:
        years = [e.local.year for e in entries]
        keys = list(range(min(years), max(years) + 1))
        for e in entries:
            minutes[e.local.year] += e.runtime_minutes
        step = 1 if len(keys) <= 12 else 2
        title = "Year by year"

        def label(k):
            return str(k) if (k - keys[0]) % step == 0 else ""

        def best_text(k):
            return f"Best year: {k}"
    peak = max(minutes.values(), default=0)
    if not peak:
        return None
    best = max(keys, key=lambda k: (minutes[k], -k))
    bars = [
        {"pct": round(minutes[k] / peak * 100, 1), "label": label(k), "best": k == best,
         "title": hours_text(minutes[k])}
        for k in keys
    ]
    return {"title": title, "bars": bars, "best": f"{best_text(best)}, {hours_text(minutes[best])}", "many": len(bars) > 20}


def _split(entries, total):
    if not total:
        return []
    by_type = Counter()
    for e in entries:
        by_type[e.type] += e.runtime_minutes
    out = []
    for key in ("anime", "tv", "movie"):
        if by_type[key]:
            pct = by_type[key] / total * 100
            out.append({"key": key, "label": TYPE_LABELS[key], "colour": TYPE_COLOURS[key], "share": round(pct, 2),
                        "text": f"{max(1, round(pct))}%, {hours_text(by_type[key])}"})
    return out if len(out) > 1 else []  # one type alone: no split to show


def _compare(profile, period, entries, today):
    """"158 fewer titles than in 2025": neutral words, the same span of the
    period before when this one is still running."""
    prev = period.previous()
    if prev is None:
        return ""
    since, until = prev.since, prev.until(today)
    open_ = not period.closed(today)
    if open_:
        span = (min(today + timedelta(days=1), period.until(today)) - period.since).days
        until = min(until, since + timedelta(days=span))
    before = history_entries(profile, since, until)
    if not before:
        return ""
    now_titles, was_titles = len({e.title_id for e in entries}), len({e.title_id for e in before})
    now_h = round(sum(e.runtime_minutes for e in entries) / 60)
    was_h = round(sum(e.runtime_minutes for e in before) / 60)
    where = f"{prev.name if prev.kind == MONTH else prev.label}"
    parts = []
    if now_titles != was_titles:
        d = now_titles - was_titles
        parts.append(f"{_n(abs(d))} {'more' if d > 0 else 'fewer'} {'title' if abs(d) == 1 else 'titles'}")
    if now_h != was_h:
        d = now_h - was_h
        parts.append(f"{_n(abs(d))} {'more' if d > 0 else 'fewer'} {'hour' if abs(d) == 1 else 'hours'}")
    if not parts:
        return f"As much as in {where}" + (" by this point." if open_ else ".")
    return " and ".join(parts) + f" than in {where}" + (" by this point." if open_ else ".")


def _favourites(titles):
    """Shows and anime by time; movies by plays, then time."""
    shows = sorted((t for t in titles.values() if t["type"] in ins.SHOW_TYPES), key=lambda t: (-t["minutes"], -t["plays"], t["name"]))
    movies = sorted((t for t in titles.values() if t["type"] == "movie"), key=lambda t: (-t["plays"], -t["minutes"], t["name"]))
    out = []
    for key, label, ranked, colour in (
        ("shows", "Shows and anime", shows, TYPE_COLOURS["tv"]),
        ("movies", "Movies", movies, TYPE_COLOURS["movie"]),
    ):
        if not ranked:
            continue
        top = ranked[0]
        _backdrop(top)
        if key == "shows":
            top_value = hours_text(top["minutes"])
            peak = top["minutes"] or 1
            rows = [{**t, "value": hours_text(t["minutes"]), "pct": round(t["minutes"] / peak * 100, 1)} for t in ranked[1:TOP_ROWS]]
        else:
            top_value = f"Watched {times_text(top['plays'])}" if top["plays"] > 1 else "Watched once"
            peak = top["plays"]
            rows = [{**t, "value": times_text(t["plays"]), "pct": round(t["plays"] / peak * 100, 1)} for t in ranked[1:TOP_ROWS]]
        for i, row in enumerate(rows, start=2):
            row["rank"] = i
            row["colour"] = TYPE_COLOURS.get(row["type"], colour)
        out.append({"key": key, "label": label, "total": len(ranked), "top": {**top, "value": top_value}, "rows": rows})
    return out


# ---- what stood out ----------------------------------------------------------


def _your_time(habit):
    """The weekday and part of the day most plays with a known time fall in."""
    if len(habit) < 5:
        return None
    cells, hours = Counter(), defaultdict(Counter)
    for e in habit:
        part = ins.daypart(e.local.hour)
        cells[(e.local.weekday(), part)] += 1
        hours[(e.local.weekday(), part)][e.local.hour] += 1
    (weekday, part), _n_plays = cells.most_common(1)[0]
    # The busiest three hours in a row of that part. Night runs past
    # midnight (21:00 to 05:00), so hours count from the part's start.
    counts = hours[(weekday, part)]
    first_hour = {"morning": 5, "afternoon": 12, "evening": 17}.get(part, 21)
    hs = sorted(counts, key=lambda h: (h - first_hour) % 24)
    if len(hs) == 1:
        return {"label": "Your time", "headline": f"{calendar.day_name[weekday]} {part}",
                "detail": f"Around {hs[0]:02d}:00."}
    starts = sorted({(h - first_hour) % 24 for h in hs})
    best = max(starts, key=lambda off: (sum(counts[(first_hour + off + i) % 24] for i in range(3)), -off))
    window = [(first_hour + best + i) % 24 for i in range(3) if counts[(first_hour + best + i) % 24]]
    start, end = window[0], (window[-1] + 1) % 24
    return {
        "label": "Your time", "headline": f"{calendar.day_name[weekday]} {part}",
        "detail": f"Mostly between {start:02d}:00 and {end:02d}:00.",
    }


def _stood_out(profile, period, entries, since, until, tz):
    tiles = []
    habit = ins.habit_entries(entries)
    for e in habit:
        if not hasattr(e, "local"):
            e.local = _parse_watched_at(e.watched_at, tz)
    found = ins.find_discoveries(entries, extras.prior_catalog(profile, since)) if period.kind != ALL else None
    if period.kind != MONTH:
        finished = extras.finished_shows(profile, since, until) if period.kind != ALL else extras._all_finished(profile)
        card = ins.personality(ins.personality_metrics(entries, tz, found=found, finished_shows=finished))
        if card:
            tiles.append({"label": "You were", "headline": card.headline, "detail": card.detail})
    else:
        card = ins.binge(habit, tz)
        if card:
            tiles.append({"label": card.title, "headline": card.headline, "detail": card.detail})
    name, count = ins.top_genre_by_titles(entries)
    if name:
        n_titles = len({e.title_id for e in entries})
        tiles.append({"label": "Your genre", "headline": name,
                      "detail": f"{ins._plural(count, 'title')} of {_n(n_titles)}."})
    your_time = _your_time(habit)
    if your_time:
        tiles.append(your_time)
    again = ins.rewatch_summary(entries)  # the same numbers as the share card
    if again:
        pct, top, times = again
        word = {1: "once more", 2: "twice", 3: "three times"}.get(times, f"{times} times")
        tiles.append({"label": "Seen again", "headline": f"{pct} rewatches",
                      "detail": f"{top} most of all, {word}." if times > 1 else f"{top} most of all."})
    if found:
        bits = []
        if found.countries:
            bits.append(ins._plural(len(found.countries), "country", "countries"))
        if found.directors:
            bits.append(ins._plural(len(found.directors), "director"))
        if found.genres and len(bits) < 2:
            bits.append(ins._plural(len(found.genres), "genre"))
        detail = ""
        if found.first_country:
            country, kind = found.first_country
            detail = f"Your first {kind} from {country}."
        tiles.append({"label": "New to you", "headline": ", ".join(bits[:2]), "detail": detail})
    if period.kind != ALL:
        card = extras.watchlist_card(profile, since, until)
        if card:
            tiles.append({"label": "Your Watchlist", "headline": card.headline, "detail": card.detail})
    moments = []
    if len(entries) >= 2:
        word = {MONTH: "month", YEAR: "year"}.get(period.kind)
        for e, label in ((entries[0], f"First of the {word}" if word else "Your first"),
                         (entries[-1], f"Last of the {word}" if word else "Your latest")):
            kind = "Movie" if e.type == "movie" else ("Anime" if e.type == "anime" else "Show")
            what = f"{kind}, {runtime_text(e.runtime_minutes)}" if e.type == "movie" and e.runtime_minutes else (
                f"{kind}, episode {e.episode_label}" if e.episode_label else kind)
            when = f"{_day(e.local.date())}" if e.time_unknown else f"{_day(e.local.date())}, {e.local:%H:%M}"
            if period.kind == ALL:
                when = f"{_day(e.local.date())}, {e.local.year}"
            art = _backdrop({"backdrop": e.backdrop_url, "type": e.type, "tmdb_id": e.tmdb_id})
            moments.append({"label": label, "name": e.title, "what": what, "when": when,
                            "backdrop": art or e.poster_url, "url": reverse("title_detail", args=[e.title_id])})
    return fill_rows(tiles[:6]), moments


def _release(titles, entries):
    """All time: titles per release year, the busiest year amber."""
    year_of = {}
    for e in entries:
        if e.release_year:
            year_of[e.title_id] = e.release_year
    per = Counter(year_of.values())
    if len(per) < 2:
        return None
    keys = list(range(min(per), max(per) + 1))
    peak = max(per.values())
    best = max(keys, key=lambda k: (per[k], k))
    step = 10 if len(keys) > 40 else 5 if len(keys) > 15 else 1
    bars = [{"pct": round(per[k] / peak * 100, 1), "best": k == best, "title": f"{k}: {ins._plural(per[k], 'title')}",
             "label": str(k) if k % step == 0 else ""} for k in keys]
    return {"bars": bars, "best": f"Most from {best}, {ins._plural(per[best], 'title')}"}


# ---- taste -------------------------------------------------------------------


def _ranked(counter, rows=TASTE_ROWS):
    if not counter:
        return None
    items = counter.most_common(rows)
    peak = items[0][1]
    return {
        "total": len(counter),
        "rows": [{"name": n, "count": c, "pct": round(c / peak * 100, 1), "top": i == 0} for i, (n, c) in enumerate(items)],
    }


def _taste(entries, titles):
    """Genres and countries by titles; the people who were in the most of them."""
    genres, countries = defaultdict(set), defaultdict(set)
    actors, actresses, directors, studios = (defaultdict(set) for _ in range(4))
    seen = set()
    for e in entries:
        if e.title_id in seen:
            continue
        seen.add(e.title_id)
        for g in e.genres:
            genres[g].add(e.title_id)
        for c in e.countries:
            countries[c].add(e.title_id)
        for name in e.cast[:CAST_PER_TITLE]:
            gender = e.cast_genders.get(name)
            if gender == 2:
                actors[name].add(e.title_id)
            elif gender == 1:
                actresses[name].add(e.title_id)
        for name in e.directors:
            directors[name].add(e.title_id)
        for name in (e.studios or e.networks):
            studios[name].add(e.title_id)

    def counts(d):
        return Counter({k: len(v) for k, v in d.items()})

    people = []
    for label, d in (("Actor", actors), ("Actress", actresses), ("Director", directors), ("Studio", studios)):
        c = counts(d)
        if not c:
            continue
        top = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        if top[0][1] < 2:
            continue  # one title each says nothing
        people.append({"label": label, "name": top[0][0], "count": ins._plural(top[0][1], "title"),
                       "others": [n for n, _c in top[1:]]})
    out = {"genres": _ranked(counts(genres)), "countries": _ranked(counts(countries)), "people": people}
    return out if (out["genres"] or out["countries"] or people) else None


def _badges(profile, period, since, until):
    all_tiers = numbers._tiers(profile)
    if not all_tiers:
        return None
    if period.kind == ALL:
        change = numbers.level_change(profile, tiers=all_tiers)
        xp = sum(x for _pk, x, _at in all_tiers)
        return {"level": change.end, "headline": f"Level {change.end}, {change.end_name}",
                "detail": f"{ins._plural(len(all_tiers), 'badge tier')} and {_n(xp)} XP in all."}
    tiers = numbers.tiers_in(profile, since, until)
    n = tiers.count()
    if not n:
        return None
    change = numbers.level_change(profile, since, until, tiers=all_tiers)
    headline = f"From level {change.start} to {change.end}" if change.moved else f"Level {change.end}, {change.end_name}"
    detail = f"{ins._plural(n, 'new tier')} this {period.noun}"
    if change.new_rank:
        detail += f", and a new rank: {change.new_rank}"
    from tracker import badges

    icons, seen = [], set()
    for key, tier in tiers.order_by("-earned_at", "-tier").values_list("badge_key", "tier")[:40]:
        badge = badges.BADGE_BY_KEY.get(key)
        if badge is None or key in seen:
            continue
        seen.add(key)
        icons.append({"key": key, "category": badge.category, "tier": tier, "name": f"{badge.name}, tier {tier}"})
        if len(icons) == 4:
            break
    return {"level": change.end, "headline": headline, "detail": detail + ".", "icons": icons}


# ---- household (not cached) --------------------------------------------------


def household(profile, period, today):
    """Profiles that share their activity, with plays in the period. None
    when the profile watched alone (or nobody else shares)."""
    others = list(Profile.objects.filter(share_activity=True).exclude(pk=profile.pk))
    if not others:
        return None
    tz = profile_tz(profile)
    lo = datetime.combine(period.since, time.min, tzinfo=tz)
    hi = datetime.combine(period.until(today), time.min, tzinfo=tz)
    members = {p.pk: p for p in others}
    members[profile.pk] = profile
    events = WatchEvent.objects.filter(profile_id__in=members, watched_at__gte=lo, watched_at__lt=hi)
    minutes = dict(
        events.order_by().values("profile_id")
        .annotate(m=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))
        .values_list("profile_id", "m")
    )
    active = [pk for pk, m in minutes.items() if m]
    if profile.pk not in active or len(active) < 2:
        return None
    pairs = set(events.filter(profile_id__in=active).order_by().values_list("profile_id", "title_id").distinct())
    titles_of = defaultdict(set)
    for pk, title_id in pairs:
        titles_of[pk].add(title_id)
    peak = max(minutes[pk] for pk in active)
    ranked = sorted(active, key=lambda pk: (-minutes[pk], members[pk].display_name))
    who = [{"profile": members[pk], "hours": f"{_n(round(minutes[pk] / 60))} h", "pct": round(minutes[pk] / peak * 100, 1),
            "me": pk == profile.pk} for pk in ranked]
    together = round(sum(minutes[pk] for pk in active) / 60)
    shared = set.intersection(*(titles_of[pk] for pk in active))
    all_watched = []
    if shared:
        from tracker.models import Title

        plays = Counter(events.filter(title_id__in=shared).values_list("title_id", flat=True))
        for t in Title.objects.filter(pk__in=[pk for pk, _c in plays.most_common(12)]).only("pk", "name", "poster_url"):
            if t.poster_url:
                all_watched.append({"name": t.name, "poster": t.poster_url, "url": reverse("title_detail", args=[t.pk]),
                                    "plays": plays[t.pk]})
        all_watched = sorted(all_watched, key=lambda t: -t["plays"])[:4]
    match = None
    mine = titles_of[profile.pk]
    best = max((pk for pk in active if pk != profile.pk), key=lambda pk: (len(mine & titles_of[pk]), -pk))
    common = mine & titles_of[best]
    if len(common) >= CLOSEST_MIN_COMMON:
        ratings = defaultdict(dict)
        for pk, title_id, rating in (
            events.filter(profile_id__in=(profile.pk, best), title_id__in=common, user_rating__isnull=False)
            .order_by("watched_at").values_list("profile_id", "title_id", "user_rating")
        ):
            ratings[title_id][pk] = rating
        alike = sum(1 for r in ratings.values() if len(r) == 2 and abs(r[profile.pk] - r[best]) <= 1)
        detail = f"{_n(len(common))} titles in common"
        if alike:
            detail += f", and you rated {_n(alike)} of them alike"
        match = {"profile": members[best], "detail": detail}
    return {
        "headline": f"{count_word(len(active))} of you watched {_n(together)} hours together",
        "who": who, "all_watched": all_watched, "match": match,
    }


# ---- periods for the picker --------------------------------------------------


def months_with_plays(profile):
    tz = profile_tz(profile)
    rows = (
        WatchEvent.objects.filter(profile=profile)
        .annotate(m=TruncMonth("watched_at", tzinfo=tz))
        .order_by()
        .values_list("m", flat=True)
        .distinct()
    )
    return sorted({(m.year, m.month) for m in rows if m}, reverse=True)
