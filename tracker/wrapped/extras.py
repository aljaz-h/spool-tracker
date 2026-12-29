"""The parts of the extra Wrapped stats that need the database - earlier
history, badges earned, Watchlist progress, shows finished - and the one place
that decides which stats each Wrapped surface gets (compute_insights).

The pure number-crunching is in insights.py. Everything that has to look at
history before the period (the comparison, discoveries) is loaded once per
recap here, not once per section."""

from dataclasses import dataclass
from datetime import datetime, time

from tracker import badges
from tracker.models import (
    ProfileBadgeTier,
    ProfileLevelUp,
    Title,
    WatchEvent,
    WatchListItem,
    WatchlistClearing,
    WatchProgress,
)

from . import insights as ins
from .entries import history_entries, normalize_country, profile_tz

# What each surface shows. "card" rows can each be hidden from the share image
# (service.CARD_STATS); the heatmap, discoveries and Watchlist progress are
# page-only. All Time has no previous period and no "first time" to compare to.
SURFACES = {
    "monthly": ("rewatches", "streak", "top_genre", "binge", "compare", "badges", "watchlist"),
    "yearly": ("rewatches", "streak", "top_genre", "binge", "compare", "badges", "personality", "watchlist"),
    "year_in_review": (
        "rewatches", "streak", "top_genre", "binge", "heatmap", "compare", "badges", "personality",
        "discoveries", "watchlist",
    ),
    "all_time": ("rewatches", "streak", "top_genre", "binge", "heatmap", "badges", "personality"),
}


def _dt(profile, d):
    return datetime.combine(d, time.min, tzinfo=profile_tz(profile))


def prior_catalog(profile, before):
    """Genres, countries and directors across everything watched before the
    date `before` (in the profile's timezone)."""
    cutoff = _dt(profile, before)
    events = WatchEvent.objects.filter(profile=profile, watched_at__lt=cutoff)
    if not events.exists():
        return ins.Prior()
    titles = Title.objects.filter(watch_events__profile=profile, watch_events__watched_at__lt=cutoff).distinct()
    genres, countries, directors = set(), set(), set()
    for title in titles.prefetch_related("genres"):
        genres.update(g.name for g in title.genres.all())
        if title.country:
            countries.add(normalize_country(title.country))
        directors.update(d for d in (title.directors or []) if d)
    return ins.Prior(frozenset(genres), frozenset(countries), frozenset(directors), True)


def finished_shows(profile, since, until):
    """Shows/anime whose last activity, once completed, fell in [since, until)."""
    return WatchProgress.objects.filter(
        profile=profile,
        status=WatchProgress.Status.COMPLETED,
        title__media_type__in=ins.SHOW_TYPES,
        last_activity_at__gte=_dt(profile, since),
        last_activity_at__lt=_dt(profile, until),
    ).count()


def badges_card(profile, since=None, until=None):
    """Badge tiers unlocked in [since, until) (all of them when no range),
    the XP they paid and any level reached. Tiers whose earned_at is NULL
    were backfilled when badges were first computed - their real date is
    unknown, so they never count."""
    tiers = ProfileBadgeTier.objects.filter(profile=profile, earned_at__isnull=False)
    levels = ProfileLevelUp.objects.filter(profile=profile)
    if since is not None:
        tiers = tiers.filter(earned_at__gte=_dt(profile, since), earned_at__lt=_dt(profile, until))
        levels = levels.filter(reached_at__gte=_dt(profile, since), reached_at__lt=_dt(profile, until))
    tiers = list(tiers.order_by("earned_at", "badge_key", "tier"))
    top_level = levels.order_by("-level").first()
    if not tiers and top_level is None:
        return None
    xp = sum(t.xp for t in tiers)
    parts, chip = [], []
    if tiers:
        parts.append(ins._plural(len(tiers), "badge tier") + " unlocked")
        chip.append(f"{len(tiers)} unlocked")
        if xp:
            parts[-1] += f", +{xp:,} XP"
            chip.append(f"+{xp:,} XP")
    detail = ""
    if top_level is not None:
        level_name = badges.level_up_name(top_level)  # the rank it had then
        detail = f"Reached Level {top_level.level}, {level_name}."
        if not tiers:
            parts.append(f"Reached Level {top_level.level}")
        chip.append(f"Level {top_level.level}")
    items = []
    for t in tiers[:8]:
        badge = badges.BADGE_BY_KEY.get(t.badge_key)
        items.append(f"{badge.name if badge else t.badge_key}, tier {t.tier}")
    return ins.InsightCard(
        key="badges",
        label="Badges",
        title="Badges earned" if since is not None else "Badges earned, all time",
        headline=parts[0],
        detail=detail,
        chip=", ".join(chip),
        items=items,
    )


def watchlist_card(profile, since, until):
    """Titles added to the Watchlist in the period, and how many titles came
    off it because they were watched (WatchlistClearing - recorded from the
    day it was introduced, so older periods only ever show additions)."""
    lo, hi = _dt(profile, since), _dt(profile, until)
    added = WatchListItem.objects.filter(
        watchlist__profile=profile, watchlist__is_watchlist=True, added_at__gte=lo, added_at__lt=hi
    ).count()
    cleared = (
        WatchlistClearing.objects.filter(profile=profile, cleared_at__gte=lo, cleared_at__lt=hi)
        .values("title")
        .distinct()
        .count()
    )
    if not added and not cleared:
        return None
    if added and cleared:
        headline = f"{ins._plural(added, 'title')} added to your Watchlist"
        detail = f"{ins._plural(cleared, 'title')} watched and cleared off it."
    elif added:
        headline, detail = f"{ins._plural(added, 'title')} added to your Watchlist", ""
    else:
        headline, detail = f"{ins._plural(cleared, 'title')} watched and cleared off your Watchlist", ""
    return ins.InsightCard(key="watchlist", title="Watchlist progress", headline=headline, detail=detail)


@dataclass
class Insights:
    rewatches: object = None
    streak: object = None
    top_genre: object = None
    binge: object = None
    heatmap: object = None
    compare: object = None
    badges: object = None
    personality: object = None
    discoveries: object = None
    watchlist: object = None

    # Shown as chips on the share card, in this order. Streak and top genre
    # have their own line at the foot of the card (card.html).
    CHIP_KEYS = ("compare", "personality", "rewatches", "binge", "badges")

    def cards(self, keys):
        """The InsightCards among `keys` that have something to say."""
        return [c for c in (getattr(self, k) for k in keys) if isinstance(c, ins.InsightCard)]

    def chips(self, hidden=()):
        return [c for c in self.cards(k for k in self.CHIP_KEYS if k not in hidden) if c.chip]


def compute_insights(profile, kind, entries, since, until, *, previous_range=None, compare_label="",
                     discovery_word="this year"):
    """The extra stats for one recap. `kind` is "monthly", "yearly",
    "year_in_review" or "all_time" (a SURFACES key); `entries` are the
    period's history entries. `previous_range` is (since, until) of the period
    to compare with, when there is one."""
    wanted = set(SURFACES[kind])
    tz = profile_tz(profile)
    out = Insights()
    if not entries:
        return out
    if "rewatches" in wanted:
        out.rewatches = ins.rewatches(entries)
    if "streak" in wanted:
        out.streak = ins.streak(entries, tz)
    if "top_genre" in wanted:
        out.top_genre = ins.top_genre(entries)
    habit = ins.habit_entries(entries)  # without the bulk-marked plays
    if "binge" in wanted:
        out.binge = ins.binge(habit, tz)
    if "heatmap" in wanted:
        out.heatmap = ins.heatmap(habit, tz)
    if "compare" in wanted and previous_range:
        out.compare = ins.compare(entries, history_entries(profile, *previous_range), compare_label)
    found = None
    if "discoveries" in wanted or ("personality" in wanted and kind != "all_time"):
        # The personality's Explorer rule reads these too.
        found = ins.find_discoveries(entries, prior_catalog(profile, since))
    if "discoveries" in wanted:
        out.discoveries = ins.discoveries_card(found, discovery_word)
    if "badges" in wanted:
        out.badges = badges_card(profile, None, None) if kind == "all_time" else badges_card(profile, since, until)
    if "watchlist" in wanted:
        out.watchlist = watchlist_card(profile, since, until)
    if "personality" in wanted:
        out.personality = ins.personality(
            ins.personality_metrics(
                entries, tz, found=found,
                finished_shows=finished_shows(profile, since, until) if kind != "all_time" else _all_finished(profile),
            )
        )
    return out


def _all_finished(profile):
    return WatchProgress.objects.filter(
        profile=profile, status=WatchProgress.Status.COMPLETED, title__media_type__in=ins.SHOW_TYPES
    ).count()
