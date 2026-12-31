"""The extra Wrapped stats (rewatches, streak, binges, the watching heatmap,
period comparison, discoveries, watch personality), worked out from the same
HistoryEntry list stats.py and year_stats.py use. Pure functions: anything that
needs the database (badges, the Watchlist, earlier history) lives in
extras.py and hands its results in here.

Every stat ends up as an InsightCard (title / headline / detail, plus a short
`chip` for the share card), so the pages and the card render them all the same
way. A stat with nothing to say returns None and is simply not shown - never
an empty "0%" card."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timezone

from .entries import HistoryEntry
from .stats import _parse_watched_at, top_genre_by_titles

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
SHOW_TYPES = ("tv", "anime")


@dataclass
class InsightCard:
    key: str
    title: str
    headline: str
    detail: str = ""
    chip: str = ""  # the short value on the share card
    label: str = ""  # the short name on the share card
    items: list = field(default_factory=list)  # names for badges / discoveries


def _day(d: date) -> str:
    return f"{d:%b} {d.day}"


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


# ---- Rewatches -------------------------------------------------------------


def rewatch_summary(entries):
    """(percent text, most rewatched title, times through) or None - one
    calculation for the share card and the Wrapped page (0.219.0)."""
    card = rewatches(entries)
    return None if card is None else card.summary


def rewatches(entries: list[HistoryEntry]) -> InsightCard | None:
    again = [e for e in entries if e.is_rewatch]
    if not again:
        return None
    total_minutes = sum(e.runtime_minutes for e in entries)
    again_minutes = sum(e.runtime_minutes for e in again)
    # Share of time; when no runtimes are known, share of plays instead.
    share = again_minutes / total_minutes if total_minutes else len(again) / len(entries)
    percent = round(share * 100)
    percent_text = f"{percent}%" if percent >= 1 else "Under 1%"
    # "3x" = three times through: for a show, the most any one episode was
    # watched again (so rewatching 40 episodes once is 1x, not 40x).
    per_episode = defaultdict(Counter)
    minutes = Counter()
    for e in again:
        per_episode[e.title][e.episode_label] += 1
        minutes[e.title] += e.runtime_minutes
    times = {t: max(c.values()) for t, c in per_episode.items()}
    top = max(times, key=lambda t: (times[t], sum(per_episode[t].values()), minutes[t], t))
    plays = times
    card = InsightCard(
        key="rewatches",
        label="Rewatches",
        title="Rewatches",
        headline=f"{percent_text} of your time was rewatches",
        detail=f"Most rewatched: {top} ({plays[top]}×).",
        chip=f"{percent_text}, {top} {plays[top]}×",
    )
    card.summary = (percent_text, top, plays[top])
    return card


# ---- Streak and top genre ---------------------------------------------------


def streak(entries: list[HistoryEntry], tz) -> InsightCard | None:
    from .numbers import longest_run

    run = longest_run(_parse_watched_at(e.watched_at, tz).date() for e in entries)
    best_len, best_start, best_end = run.days, run.start, run.end
    if best_len < 2:
        return None
    return InsightCard(
        key="streak",
        title="Longest streak",
        headline=f"{best_len}-day streak",
        detail=f"{_day(best_start)} to {_day(best_end)}.",
        chip=f"{best_len} days",
    )


def top_genre(entries: list[HistoryEntry]) -> InsightCard | None:
    name, count = top_genre_by_titles(entries)
    if name is None:
        return None
    return InsightCard(
        key="top_genre",
        title="Top genre",
        headline=name,
        detail=f"{_plural(count, 'title')}.",
        chip=name,
    )


# ---- Plays that say something about HOW you watch ---------------------------

BULK_MARK_SECONDS = 120  # a play this soon after the previous one of the same title


def habit_entries(entries: list[HistoryEntry]) -> list[HistoryEntry]:
    """The plays that can say something about when and how you watch: those
    that aren't bulk-marked. Marking a whole season (or an imported history)
    watched logs dozens of plays of one title in the same minute or seconds
    apart - not something anyone sat through. Such a play, one less than
    BULK_MARK_SECONDS after the previous play of the same title, is left out
    of the binge, heatmap and personality numbers. It still counts everywhere
    else (hours, plays, titles, rewatches, streak days)."""
    by_title = defaultdict(list)
    for e in entries:
        by_title[e.title].append(e)
    skipped = set()
    for items in by_title.values():
        if len(items) < 2:
            continue
        items.sort(key=lambda e: e.watched_at)
        times = [_parse_watched_at(e.watched_at, timezone.utc) for e in items]
        for i in range(1, len(items)):
            if (times[i] - times[i - 1]).total_seconds() < BULK_MARK_SECONDS:
                skipped.add(id(items[i]))
    # 0.219.0: a play whose time of day isn't known (a date-only import) says
    # nothing about when you watch either.
    return [e for e in entries if id(e) not in skipped and not getattr(e, "time_unknown", False)]


def known_time(entries):
    """The plays whose time of day is known (0.219.0): only these count for
    "your time" and the binge hours."""
    return [e for e in entries if not getattr(e, "time_unknown", False)]


# ---- Binge sessions ---------------------------------------------------------

BINGE_MIN_EPISODES = 3  # fewer than this in a day isn't a binge
BUSY_DAY_MIN_PLAYS = 2


def _by_day(entries, tz):
    by_day = defaultdict(list)
    for e in entries:
        by_day[_parse_watched_at(e.watched_at, tz).date()].append(e)
    return by_day


def best_show_binge(entries: list[HistoryEntry], tz):
    """(episodes, minutes, title, day) for the most episodes of one show in
    one local day, or None when there were no episodes at all."""
    best = None
    for day, items in _by_day(entries, tz).items():
        counts, minutes = Counter(), Counter()
        for e in items:
            if e.type in SHOW_TYPES and e.episode_label:
                counts[e.title] += 1
                minutes[e.title] += e.runtime_minutes
        for title, n in counts.items():
            candidate = (n, minutes[title], title, day)
            if best is None or candidate[:2] > best[:2] or (candidate[:2] == best[:2] and day < best[3]):
                best = candidate
    return best


def binge(entries: list[HistoryEntry], tz) -> InsightCard | None:
    entries = known_time(entries)
    if not entries:
        return None
    by_day = _by_day(entries, tz)
    best_show = best_show_binge(entries, tz)
    if best_show and best_show[0] >= BINGE_MIN_EPISODES:
        n, _minutes, title, day = best_show
        return InsightCard(
            key="binge",
        label="Binge",
            title="Biggest binge",
            headline=f"{_plural(n, 'episode')} of {title}",
            detail=f"On {_day(day)}.",
            chip=f"{n} \u00d7 {title}",
        )

    # No real binge: the busiest day instead, if it was busy at all.
    day, items = max(by_day.items(), key=lambda kv: (sum(e.runtime_minutes for e in kv[1]), len(kv[1]), -kv[0].toordinal()))
    if len(items) < BUSY_DAY_MIN_PLAYS:
        return None
    return InsightCard(
        key="binge",
        label="Binge",
        title="Busiest day",
        headline=f"{_plural(len(items), 'play')} on {_day(day)}",
        detail="",
        chip=f"{len(items)} plays, {_day(day)}",
    )


# ---- Time-of-day / weekday heatmap ------------------------------------------

DAYPARTS = (("morning", range(5, 12)), ("afternoon", range(12, 17)), ("evening", range(17, 21)))


def daypart(hour: int) -> str:
    for name, hours in DAYPARTS:
        if hour in hours:
            return name
    return "night"  # 21:00-04:59


@dataclass
class Heatmap:
    grid: list  # 7 weekdays (Monday first) x 24 hours of play counts
    total: int
    summary: str

    @property
    def peak(self) -> int:
        return max((max(row) for row in self.grid), default=0)


def heatmap(entries: list[HistoryEntry], tz) -> Heatmap | None:
    entries = known_time(entries)
    if not entries:
        return None
    grid = [[0] * 24 for _ in range(7)]
    cells = Counter()
    for e in entries:
        local = _parse_watched_at(e.watched_at, tz)
        grid[local.weekday()][local.hour] += 1
        cells[(local.weekday(), daypart(local.hour))] += 1
    # The busiest weekday + part of the day; ties go to the earlier weekday.
    (weekday, part), _n = max(cells.items(), key=lambda kv: (kv[1], -kv[0][0]))
    return Heatmap(grid=grid, total=len(entries), summary=f"You're a {WEEKDAYS[weekday]}-{part} watcher.")


# ---- Compared to the previous period -----------------------------------------


def compare(entries: list[HistoryEntry], previous: list[HistoryEntry], label: str) -> InsightCard | None:
    """The headline numbers against the previous period (`label`: "last year"
    or "last month"). Hidden when there is nothing to compare with, or when
    nothing changed."""
    if not previous or not entries:
        return None
    now_minutes = sum(e.runtime_minutes for e in entries)
    was_minutes = sum(e.runtime_minutes for e in previous)
    parts = []
    if was_minutes:
        change = round((now_minutes - was_minutes) / was_minutes * 100)
        if change:
            parts.append(f"{change:+d}% hours")
    titles_delta = len({e.title for e in entries}) - len({e.title for e in previous})
    if titles_delta:
        parts.append(f"{titles_delta:+d} {'title' if abs(titles_delta) == 1 else 'titles'}")
    new_genres = {g for e in entries for g in e.genres} - {g for e in previous for g in e.genres}
    if new_genres:
        parts.append(f"{len(new_genres)} new {'genre' if len(new_genres) == 1 else 'genres'}")
    if not parts:
        return None
    text = ", ".join(parts)
    return InsightCard(
        key="compare",
        label=f"Vs {label}",
        title=f"Compared to {label}",
        headline=text,
        detail=f"Against {label}.",
        chip=text,
    )


# ---- Discoveries -------------------------------------------------------------


@dataclass
class Prior:
    """What an earlier history already contained (see extras.prior_catalog)."""

    genres: frozenset = frozenset()
    countries: frozenset = frozenset()
    directors: frozenset = frozenset()
    has_history: bool = False


@dataclass
class Found:
    genres: list
    countries: list
    directors: list
    first_country: tuple | None = None  # (country, "film" | "show" | "anime")

    @property
    def new_count(self) -> int:
        return len(self.genres) + len(self.countries)


def find_discoveries(entries: list[HistoryEntry], prior: Prior) -> Found | None:
    """Genres, countries and directors seen for the first time in `entries`,
    in the order they first appeared. None when there is no earlier history
    (everything would be "new") or nothing new."""
    if not prior.has_history or not entries:
        return None
    genres, countries, directors = {}, {}, {}
    first_country = None
    for e in sorted(entries, key=lambda e: e.watched_at):
        for g in e.genres:
            if g not in prior.genres and g not in genres:
                genres[g] = True
        for c in e.countries:  # 0.219.0: every country of a title
            if c not in prior.countries and c not in countries:
                countries[c] = True
                if first_country is None:
                    first_country = (c, {"movie": "film", "tv": "show", "anime": "anime"}.get(e.type, "title"))
        for d in e.directors:
            if d and d not in prior.directors and d not in directors:
                directors[d] = True
    found = Found(list(genres), list(countries), list(directors), first_country)
    return found if (found.genres or found.countries or found.directors) else None


ITEMS_PER_KIND = 5  # names listed per kind; the headline carries the full count


def discoveries_card(found: Found | None, period_word: str) -> InsightCard | None:
    if found is None:
        return None
    bits = []
    if found.genres:
        bits.append(_plural(len(found.genres), "genre"))
    if found.countries:
        bits.append(_plural(len(found.countries), "country", "countries"))
    if found.directors:
        bits.append(_plural(len(found.directors), "director"))
    detail = ""
    if found.first_country:
        country, kind = found.first_country
        detail = f"Including your first {kind} from {country}."
    items = (
        [f"Genre: {g}" for g in found.genres[:ITEMS_PER_KIND]]
        + [f"Country: {c}" for c in found.countries[:ITEMS_PER_KIND]]
        + [f"Director: {d}" for d in found.directors[:ITEMS_PER_KIND]]
    )
    return InsightCard(
        key="discoveries",
        title="Discoveries",
        headline=f"New {period_word}: " + ", ".join(bits),
        detail=detail,
        items=items,
    )


# ---- Watch personality --------------------------------------------------------

MIN_PLAYS_FOR_PERSONALITY = 5

# The numbers the rules below compare against - tune them here.
THRESHOLDS = {
    "binger_episodes": 6,  # episodes of one show in one day
    "completionist_shows": 5,  # shows finished in the period
    "rewatcher_share": 0.20,  # share of time that was rewatches
    "explorer_new": 5,  # new genres + new countries
    "night_owl_share": 0.40,  # share of plays after 22:00 (until 04:59)
    "movie_buff_share": 0.60,  # share of time that was movies
}


@dataclass
class Metrics:
    plays: int = 0
    binge_episodes: int = 0
    binge_title: str = ""
    finished_shows: int = 0
    rewatch_share: float = 0.0
    new_genres: int = 0
    new_countries: int = 0
    night_share: float = 0.0
    movie_share: float = 0.0


@dataclass(frozen=True)
class Rule:
    label: str
    matches: callable
    reason: callable


def _pct(x: float) -> str:
    return f"{round(x * 100)}%"


# The first rule that matches wins, so the order is the priority.
PERSONALITIES = (
    Rule("The Binger", lambda m: m.binge_episodes >= THRESHOLDS["binger_episodes"],
         lambda m: f"{m.binge_episodes} episodes of {m.binge_title} in a single day."),
    Rule("The Completionist", lambda m: m.finished_shows >= THRESHOLDS["completionist_shows"],
         lambda m: f"You finished {m.finished_shows} shows."),
    Rule("The Rewatcher", lambda m: m.rewatch_share >= THRESHOLDS["rewatcher_share"],
         lambda m: f"{_pct(m.rewatch_share)} of your time was rewatches."),
    Rule("The Explorer", lambda m: m.new_genres + m.new_countries >= THRESHOLDS["explorer_new"],
         lambda m: f"{_plural(m.new_genres, 'new genre')} and {_plural(m.new_countries, 'new country', 'new countries')}."),
    Rule("Night Owl", lambda m: m.night_share >= THRESHOLDS["night_owl_share"],
         lambda m: f"{_pct(m.night_share)} of your plays started after 22:00."),
    Rule("Movie Buff", lambda m: m.movie_share >= THRESHOLDS["movie_buff_share"],
         lambda m: f"{_pct(m.movie_share)} of your time was movies."),
)
FALLBACK = Rule("The All-Rounder", lambda m: True, lambda m: "A bit of everything: movies, shows and anime.")


def personality_metrics(entries: list[HistoryEntry], tz, *, finished_shows: int = 0, found: Found | None = None) -> Metrics:
    m = Metrics(plays=len(entries), finished_shows=finished_shows)
    if not entries:
        return m
    total_minutes = sum(e.runtime_minutes for e in entries)
    again = sum(e.runtime_minutes for e in entries if e.is_rewatch)
    movies = sum(e.runtime_minutes for e in entries if e.type == "movie")
    if total_minutes:
        m.rewatch_share = again / total_minutes
        m.movie_share = movies / total_minutes
    else:
        m.rewatch_share = sum(1 for e in entries if e.is_rewatch) / len(entries)
        m.movie_share = sum(1 for e in entries if e.type == "movie") / len(entries)
    habit = habit_entries(entries)  # bulk-marked plays say nothing about when you watch
    hours = [_parse_watched_at(e.watched_at, tz).hour for e in habit]
    late = sum(1 for hour in hours if hour >= 22 or hour < 5)
    m.night_share = late / len(habit) if habit else 0.0
    top = best_show_binge(habit, tz)
    if top is not None:
        m.binge_episodes, _minutes, m.binge_title, _day_ = top
    if found is not None:
        m.new_genres, m.new_countries = len(found.genres), len(found.countries)
    return m


def personality(metrics: Metrics) -> InsightCard | None:
    if metrics.plays < MIN_PLAYS_FOR_PERSONALITY:
        return None
    rule = next((r for r in PERSONALITIES if r.matches(metrics)), FALLBACK)
    return InsightCard(
        key="personality",
        label="Personality",
        title="Your watch personality",
        headline=rule.label,
        detail=rule.reason(metrics),
        chip=rule.label,
    )
