"""The title page's Activity tab, 0.208.2 (mockups 47 and 48).

Pure apart from build_you()'s cached-only TMDB lookups for episode names and
stills: selectors.title_watch_history_context() and selectors.title_household()
load the plays (a fixed handful of queries however many there are) and hand
them in; everything here is grouping, counting and wording.

TV and anime, "You": the main numbers, one bar chart (weeks, or months or years
for longer spans, never more than MAX_BARS bars), then one row per sitting
grouped by month, ten at a time. Movies, "You": the main numbers, a line of
real years with a dot per viewing, then every viewing with the time since the
one before.

The household view shares the chart's period: chart_buckets() is called with
the same span for every person, so their small bars line up."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .sittings import SITTING_GAP, episodes_label, fmt_time, group_sittings

MAX_BARS = 26
MAX_LABELS = 7
PAGE = 10


def _key(when, play_id):
    """Newest-first order with a tie-break: plays with the exact same time
    keep one fixed order (by id), so a page boundary can't fall between them
    differently from one request to the next."""
    return (when, play_id)


def cursor(when, play_id):
    """"Show more" asks for what comes after the last row shown, by its time
    and id (0.212.0) - not by position, which shifted by one after a delete
    and skipped a play."""
    return f"{when.isoformat()}~{play_id}"


def parse_cursor(raw):
    when, _, play_id = (raw or "").rpartition("~")
    try:
        return _key(datetime.fromisoformat(when), int(play_id))
    except (TypeError, ValueError):
        return None


def _start(keys_newest_first, after):
    """Index of the first row older than the cursor."""
    if after is None:
        return 0
    for i, k in enumerate(keys_newest_first):
        if k < after:
            return i
    return len(keys_newest_first)


@dataclass
class APlay:
    """One play: the WatchEvent's id (for "Remove from history"), when, and
    the episode it was (None for a movie)."""

    id: int
    watched_at: datetime
    season: int | None = None
    episode: int | None = None
    name: str = ""
    runtime: int | None = None
    is_rewatch: bool = False


def _plural(n, word, plural=None):
    return f"{n:,} {word}" if n == 1 else f"{n:,} {plural or word + 's'}"


def long_gap(delta):
    """ "3 days", "7 weeks", "11 months", "1 year 4 months", "7 years"."""
    days = delta.days
    if days < 1:
        hours = int(delta.total_seconds() // 3600)
        return _plural(max(hours, 1), "hour") if hours else _plural(max(int(delta.total_seconds() // 60), 1), "minute")
    if days < 14:
        return _plural(days, "day")
    if days < 60:
        return _plural(days // 7, "week")
    months = round(days / 30.44)
    if months < 12:
        return _plural(months, "month")
    years, rem = divmod(months, 12)
    if years >= 2:
        return _plural(years, "year")
    return _plural(years, "year") + (f" {_plural(rem, 'month')}" if rem else "")


def hm(minutes):
    """ "60h 46m", "45m"."""
    h, m = divmod(int(minutes or 0), 60)
    return f"{h:,}h {m}m" if h else f"{m}m"


def short_date(d, today):
    """ "Aug 9", or "Aug 9, 2024" in another year."""
    return f"{d:%b} {d.day}" if d.year == today.year else f"{d:%b} {d.day}, {d.year}"


def _week_start(d, first_weekday):
    return d - timedelta(days=(d.weekday() - first_weekday) % 7)


def chart_span(plays, today):
    """(first day, last day) the chart covers: first play to last play."""
    if not plays:
        return None
    days = sorted(p.watched_at.date() for p in plays)
    return days[0], days[-1]


def bucket_unit(span, first_weekday=0):
    """ "week", "month" or "year": the finest that keeps the bars <= MAX_BARS."""
    first, last = span
    weeks = (_week_start(last, first_weekday) - _week_start(first, first_weekday)).days // 7 + 1
    if weeks <= MAX_BARS:
        return "week"
    months = (last.year - first.year) * 12 + last.month - first.month + 1
    return "month" if months <= MAX_BARS else "year"


def _buckets(span, unit, first_weekday):
    first, last = span
    out = []
    if unit == "week":
        cur = _week_start(first, first_weekday)
        while cur <= last:
            out.append((cur, cur + timedelta(days=6)))
            cur += timedelta(days=7)
    elif unit == "month":
        cur = first.replace(day=1)
        while cur <= last:
            nxt = cur.replace(year=cur.year + 1, month=1) if cur.month == 12 else cur.replace(month=cur.month + 1)
            out.append((cur, nxt - timedelta(days=1)))
            cur = nxt
    else:
        for y in range(first.year, last.year + 1):
            out.append((date(y, 1, 1), date(y, 12, 31)))
    return out


def chart_buckets(plays, span, unit, first_weekday, today, with_labels=True, scale=None):
    """The bars for one person over the shared span: [{count, pct, peak,
    label (axis), title (tooltip)}]. pct is against this person's own top
    bar, or against `scale` when that is higher (the household's top bar)."""
    ranges = _buckets(span, unit, first_weekday)
    counts = [[] for _ in ranges]
    starts = [r[0] for r in ranges]
    for p in plays:
        d = p.watched_at.date()
        if d < ranges[0][0] or d > ranges[-1][1]:
            continue
        # bisect by hand: ranges are contiguous and sorted.
        lo, hi = 0, len(starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if starts[mid] <= d:
                lo = mid
            else:
                hi = mid - 1
        counts[lo].append(p)
    top = max((len(c) for c in counts), default=0)
    bars, prev_label_key = [], None
    peak_index = next((i for i, c in enumerate(counts) if top and len(c) == top), None)
    if scale:
        # The household's shared scale: everyone's bars measured against the
        # same top bar, so they compare.
        top = max(top, scale)
    for i, ((a, b), ps) in enumerate(zip(ranges, counts)):
        n = len(ps)
        label = ""
        if with_labels:
            if unit == "week":
                # The month under the bar whose week holds the month's 1st (or the first bar).
                month_start = next((a + timedelta(days=k) for k in range(7) if (a + timedelta(days=k)).day == 1), None)
                if i == 0:
                    # The first week can start in the month before the first
                    # play (Mon Sep 28 for a start on Oct 4): name the play's month.
                    d0 = span[0] if a <= span[0] <= b else a
                    label, prev_label_key = f"{d0:%b}", (d0.year, d0.month)
                elif month_start is not None and (month_start.year, month_start.month) != prev_label_key:
                    label, prev_label_key = f"{month_start:%b}", (month_start.year, month_start.month)
            elif unit == "month":
                label = f"{a.year}" if a.month == 1 else f"{a:%b}"
            else:
                label = str(a.year)
        if unit == "week":
            when = f"{short_date(a, today)} to {short_date(b, today)}"
        elif unit == "month":
            when = f"{a:%B} {a.year}"
        else:
            when = str(a.year)
        is_movie = bool(ps) and ps[0].episode is None
        if n:
            what = _plural(n, "play") if is_movie else _plural(n, "episode")
            eps = "" if is_movie else episodes_label(ps, True, joiner=" to ")
            title = f"{when}: {what}" + (f", {eps}" if eps else "")
        else:
            title = f"{when}: nothing watched"
        bars.append({
            "count": n,
            "pct": round(n * 100 / top) if top else 0,
            "peak": i == peak_index,
            "label": label,
            "title": title,
        })
    # At most MAX_LABELS labels under the bars, so they never overlap on a phone.
    labelled = [b for b in bars if b["label"]]
    if len(labelled) > MAX_LABELS:
        step = -(-len(labelled) // MAX_LABELS)
        for k, b in enumerate(labelled):
            if k % step:
                b["label"] = ""
    return bars


def _fmt_range(a, b, h24):
    ta, tb = fmt_time(a, h24), fmt_time(b, h24)
    return ta if ta == tb else f"{ta} to {tb}"


def sitting_rows(sittings, offset, limit, h24, today, month_totals):
    """Rows for sittings[offset:offset+limit], newest first, each with the
    month heading in front of the first sitting of a month on this page or
    after the previous page's last one."""
    newest = list(reversed(sittings))
    page = newest[offset:offset + limit]
    prev_month = None
    if offset:
        s = newest[offset - 1]["start"]
        prev_month = (s.year, s.month)
    rows = []
    for s in page:
        start, end, plays = s["start"], s["end"], s["plays"]
        month = (start.year, start.month)
        heading = None
        if month != prev_month:
            n = month_totals.get(month, 0)
            label = f"{start:%B}" if start.year == today.year else f"{start:%B} {start.year}"
            heading = {"label": label, "count": _plural(n, "episode")}
            prev_month = month
        items = []
        for p in reversed(plays):
            code = f"S{p.season}E{p.episode}" if p.episode is not None else ""
            other_day = p.watched_at.date() != start.date()
            items.append({
                "id": p.id,
                "code": code,
                "name": p.name,
                "season": p.season,
                "episode": p.episode,
                "time": (f"{p.watched_at:%a} " if other_day else "") + fmt_time(p.watched_at, h24),
            })
        rows.append({
            "heading": heading,
            "day": start.day,
            "weekday": f"{start:%a}",
            "date_label": f"{start:%A}, {start:%B} {start.day}, {start.year}",
            "episodes": episodes_label(plays, True, joiner=" to "),
            "time": _fmt_range(start, end, h24),
            "count": len(plays),
            "count_label": _plural(len(plays), "episode"),
            "items": items,
            "play_id": plays[0].id,
            "key": f"{start:%Y%m%d%H%M%S}",
        })
    return rows


def build_tv(plays, total, h24, first_weekday, today, offset=0, limit=PAGE, after=None):
    """plays: [APlay], any order, already in the profile's zone. after: a
    parse_cursor() key; the rows start at the first sitting older than it."""
    if not plays:
        return None
    plays = sorted(plays, key=lambda p: _key(p.watched_at, p.id))
    sittings = group_sittings(plays, SITTING_GAP)
    distinct = len({(p.season, p.episode) for p in plays if p.episode is not None})
    minutes = sum(p.runtime or 0 for p in plays)
    first, last = plays[0].watched_at, plays[-1].watched_at
    gaps = [(b["start"] - a["end"], a["end"], b["start"]) for a, b in zip(sittings, sittings[1:])]
    longest = max(gaps, key=lambda g: g[0]) if gaps else None
    stats = [
        {"value": f"{min(distinct, total):,}" if total else f"{distinct:,}",
         "label": f"of {total:,} episodes" if total else ("episode" if distinct == 1 else "episodes")},
    ]
    if minutes:
        stats.append({"value": hm(minutes), "label": "watched"})
    stats.append({"value": f"{len(sittings):,}", "label": "sitting" if len(sittings) == 1 else "sittings"})
    stats.append({"value": short_date(first.date(), today), "label": "started"})
    if longest and longest[0] >= timedelta(days=1):
        stats.append({
            "value": long_gap(longest[0]),
            "label": "longest break",
            "sub": f"{short_date(longest[1].date(), today)} to {short_date(longest[2].date(), today)}",
        })
    span = chart_span(plays, today)
    unit = bucket_unit(span, first_weekday)
    month_totals = {}
    for p in plays:
        key = (p.watched_at.year, p.watched_at.month)
        month_totals[key] = month_totals.get(key, 0) + 1
    if after is not None:
        offset = _start([_key(s["start"], s["plays"][0].id) for s in reversed(sittings)], after)
    rows = sitting_rows(sittings, offset, limit, h24, today, month_totals)
    end = min(offset + limit, len(sittings))
    last = list(reversed(sittings))[end - 1] if end else None
    return {
        "kind": "tv",
        "stats": stats,
        "span": span,
        "unit": unit,
        "chart_title": {"week": "Episodes per week", "month": "Episodes per month", "year": "Episodes per year"}[unit],
        "bars": chart_buckets(plays, span, unit, first_weekday, today),
        "rows": rows,
        "shown": end,
        "sittings_total": len(sittings),
        "next_after": cursor(last["start"], last["plays"][0].id) if last and end < len(sittings) else None,
    }


def build_movie(plays, runtime, h24, today, offset=0, limit=PAGE, after=None):
    if not plays:
        return None
    plays = sorted(plays, key=lambda p: _key(p.watched_at, p.id))
    n = len(plays)
    first, last = plays[0].watched_at, plays[-1].watched_at
    now = datetime.combine(today, time(23, 59)).replace(tzinfo=last.tzinfo)
    gaps = [b.watched_at - a.watched_at for a, b in zip(plays, plays[1:])]
    stats = [{"value": "Once" if n == 1 else f"{n:,}", "label": "watched" if n == 1 else "times watched"}]
    if runtime:
        stats.append({"value": hm(runtime * n), "label": "in total"})
    stats.append({"value": str(first.year), "label": "first time", "sub": f"{first:%b} {first.day}"})
    since = now - last
    stats.append({"value": "today" if since.days < 1 else long_gap(since), "label": "since the last time" if since.days >= 1 else "last time"})
    if gaps:
        stats.append({"value": long_gap(max(gaps)), "label": "longest break"})
    line = None
    if n > 1:
        y0, y1 = first.year, today.year
        span_days = (date(y1, 12, 31) - date(y0, 1, 1)).days or 1
        dots = []
        for i, p in enumerate(plays):
            left = (p.watched_at.date() - date(y0, 1, 1)).days * 100 / span_days
            # Viewings closer than a dot's width share one dot with a count.
            if dots and left - dots[-1]["left"] < 2.2:
                dots[-1]["count"] += 1
                dots[-1]["title"] = f"{dots[-1]['count']} viewings around {p.watched_at:%b} {p.watched_at.year}"
                continue
            dots.append({"left": round(left, 2), "count": 1, "first": i == 0,
                         "title": f"{p.watched_at:%a}, {p.watched_at:%b} {p.watched_at.day}, {p.watched_at.year}"})
        years = list(range(y0, y1 + 1))
        step = 1 if len(years) <= 12 else (2 if len(years) <= 24 else 5)
        ticks = [{"label": str(y), "left": round((date(y, 1, 1) - date(y0, 1, 1)).days * 100 / span_days, 2)}
                 for y in years if (y - y0) % step == 0]
        line = {"dots": dots, "ticks": ticks}
    newest = list(reversed(plays))
    if after is not None:
        offset = _start([_key(p.watched_at, p.id) for p in newest], after)
    rows = []
    for idx in range(offset, min(offset + limit, n)):
        p = newest[idx]
        number = n - idx
        before = newest[idx + 1] if idx + 1 < n else None
        rows.append({
            "id": p.id,
            "number": number,
            "date": f"{p.watched_at:%a}, {p.watched_at:%b} {p.watched_at.day}, {p.watched_at.year}",
            "time": fmt_time(p.watched_at, h24),
            "after": f"{long_gap(p.watched_at - before.watched_at)} later" if before else "First time",
        })
    return {
        "kind": "movie",
        "stats": stats,
        "line": line,
        "rows": rows,
        "shown": min(offset + limit, n),
        "total": n,
        "next_after": cursor(newest[offset + limit - 1].watched_at, newest[offset + limit - 1].id) if offset + limit < n else None,
    }
