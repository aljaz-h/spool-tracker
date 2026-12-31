"""Achievement badges, XP and levels.

Badges are earned from the watch history, whatever its source (Nuvio sync,
Trakt import, marked by hand). The catalog is the static registry below (not a
table: nobody defines new ones from the UI); what a profile has earned is
`ProfileBadgeTier` rows, which are only ever added, so a tier stays earned if
the title behind it is later deleted.

0.214.0 (docs/BADGES.md): up to ten tiers a badge worth 5 / 10 / 20 / 40 / 80 /
120 / 170 / 230 / 300 / 400 XP (genre badges half, rounded up; one-offs 50).
0.215.2: how rare a tier is in the household is still shown, but no longer
pays extra (it made levels depend on household size). XP adds
up to a level, 1 to 100 (level L takes 96 * (L - 1) + 4 * (L - 1)^2 XP), with a
new rank every ten levels (Newcomer ... Legend). The 29 badges from before keep
their keys and their first five goals and XP.

`rebuild(profile)` recounts everything and awards what is newly reached. The
history signals only mark the profile stale (`mark_stale`); full pages queue
the rebuild in the worker (`ensure_fresh_in_background`) and read the counts
it leaves in the cache, so no page waits for a recount. The first rebuild of a
profile (badge_level_seen 0, also set once by migration 0105 for the new
badges) backfills silently: no toasts for a history that already existed.
"""

import calendar
import datetime
import logging
import math
from collections import Counter, defaultdict, namedtuple
from dataclasses import dataclass, field
from functools import cached_property

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from . import selectors
from .models import (
    Genre,
    MediaType,
    Profile,
    ProfileBadgeTier,
    ProfileLevelUp,
    Recommendation,
    ReleaseSchedule,
    Title,
    TitleSeason,
    TmdbCollection,
    WatchEvent,
    WatchlistClearing,
    WatchProgress,
)

logger = logging.getLogger(__name__)

TIER_XP = (5, 10, 20, 40, 80, 120, 170, 230, 300, 400)
MAX_TIERS = len(TIER_XP)
TIER_COUNT = MAX_TIERS  # the most tiers a badge can have
ONE_OFF_XP = 50
NEW_TIER_HOURS = 24
# A profile whose own history hasn't moved still catches up on the badges that
# count the rest of the household (and the calendar, for Member) now and then.
RECHECK_AFTER = datetime.timedelta(hours=6)

# --- levels -----------------------------------------------------------------

MAX_LEVEL = 100
LEVELS_PER_RANK = 10
RANKS = (
    "Newcomer", "Explorer", "Regular", "Cinephile", "Curator",
    "Expert", "Virtuoso", "Master", "Grandmaster", "Legend",
)
# Before 0.214.0 there were ten levels, one per rank, at these XP. Level-ups
# reached then (ProfileLevelUp.scale 1) keep the name they had.
OLD_LEVELS = (
    ("Newcomer", 0), ("Explorer", 100), ("Regular", 250), ("Cinephile", 400), ("Curator", 650),
    ("Expert", 1000), ("Virtuoso", 1500), ("Master", 2200), ("Grandmaster", 3000), ("Legend", 4000),
)
LEVEL_SCALE = 2  # ProfileLevelUp.scale for the 100-level scale


def level_floor(level):
    """XP needed for a level: 96 * (L - 1) + 4 * (L - 1)^2."""
    n = max(1, min(int(level), MAX_LEVEL)) - 1
    return 96 * n + 4 * n * n


LEVEL_FLOORS = tuple(level_floor(level) for level in range(1, MAX_LEVEL + 1))
# Kept for the places that list the ranks: (name, XP of the rank's first level).
LEVELS = tuple((name, level_floor(i * LEVELS_PER_RANK + 1)) for i, name in enumerate(RANKS))


def rank_index(level):
    """0 for Newcomer (levels 1-10) ... 9 for Legend (91-100)."""
    return (max(1, min(int(level), MAX_LEVEL)) - 1) // LEVELS_PER_RANK


def level_name(level):
    return RANKS[rank_index(level)]


LevelInfo = namedtuple("LevelInfo", "level name floor next_floor next_name xp percent to_next rank")

# The filled progress block's colours: teal like a list's progress, blue for a level.
TEAL_FILL = "color-mix(in oklab, var(--color-anime) 66%, var(--color-base-100))"
LEVEL_FILL = "color-mix(in oklab, var(--color-level) 80%, var(--color-base-100))"


def level_info(xp):
    """Level, rank name and progress toward the next level for a total XP."""
    xp = max(0, int(xp or 0))
    level = 1
    for i, floor in enumerate(LEVEL_FLOORS):
        if xp >= floor:
            level = i + 1
    floor = LEVEL_FLOORS[level - 1]
    rank = rank_index(level) + 1
    if level < MAX_LEVEL:
        next_floor = LEVEL_FLOORS[level]
        percent = min(100, int((xp - floor) / (next_floor - floor) * 100))
        return LevelInfo(level, level_name(level), floor, next_floor, f"level {level + 1}", xp, percent, next_floor - xp, rank)
    return LevelInfo(level, level_name(level), floor, None, None, xp, 100, 0, rank)


def level_block(info, fill=TEAL_FILL):
    """The level's filled progress block, for partials/progress_block.html."""
    if info.next_floor is None:
        return {"percent": 100, "headline": "100%", "sub": f"{info.xp:,} XP", "side_title": "Top level",
                "side_sub": info.name, "fill": fill, "label": f"Level {info.level}, {info.name}: top level"}
    return {
        "percent": info.percent,
        "headline": f"Level {info.level}, {info.name}" if fill == LEVEL_FILL else f"{info.percent}%",
        # XP into this level over the level's span ("53 / 100 XP"), not the running total.
        "sub": f"{info.xp - info.floor:,} / {info.next_floor - info.floor:,} XP",
        "side_title": f"Next: {info.next_name}" if fill != LEVEL_FILL else f"{info.to_next:,} XP to {info.next_name}",
        "side_sub": f"{info.to_next:,} XP to go" if fill != LEVEL_FILL else "",
        "fill": fill,
        "label": f"Level {info.level} of {MAX_LEVEL}, {info.name}: {info.xp} of {info.next_floor} XP, "
                 f"{info.to_next} XP to {info.next_name}",
    }


def pin_limit(level):
    """Badges a profile may pin: its rank number + 2, between 3 and 10."""
    return max(3, min(10, rank_index(level) + 1 + 2))


def level_up_name(row):
    """The rank name a level-up had when it was reached (a level-up from
    before 0.214.0 keeps its old name)."""
    if row.rank_name:
        return row.rank_name
    if getattr(row, "scale", LEVEL_SCALE) == 1:
        return OLD_LEVELS[max(1, min(row.level, len(OLD_LEVELS))) - 1][0]
    return level_name(row.level)


# --- the catalog ------------------------------------------------------------


@dataclass(frozen=True)
class Category:
    key: str
    name: str
    blurb: str


CATEGORIES = (
    Category("milestones", "Milestones", "The big ones. They get a new colour and a new name with every tier."),
    Category("movies", "Movies", "Studios, collections and the long ones."),
    Category("tv", "TV shows", "Episodes, seasons and seeing it through."),
    Category("anime", "Anime", "Openings, arcs and simulcasts."),
    Category("people", "People", "The directors, writers and actors behind what you watch."),
    Category("genres", "Genres", "One badge per genre: every title counts once."),
    Category("discovery", "Discovery", "Languages, decades and the corners you haven't seen yet."),
    Category("habits", "Habits", "When and how you watch: streaks, late nights, weekends."),
    Category("household", "Household", "Watching together and sharing with the people you live with."),
    Category("oneoffs", "One-offs", "Earned once. Some stay hidden until the day you earn them."),
)
CATEGORY_BY_KEY = {c.key: c for c in CATEGORIES}
TIERED_CATEGORIES = tuple(c.key for c in CATEGORIES if c.key != "oneoffs")

UNIT_ONE = {
    "months": "month", "hours": "hour", "movies": "movie", "episodes": "episode", "days": "day",
    "countries": "country", "studios": "studio", "collections": "collection", "weekends": "weekend",
    "seasons": "season", "shows": "show", "anime": "anime", "directors": "director", "titles": "title",
    "writers": "writer", "actors": "actor", "genres": "genre", "languages": "language", "decades": "decade",
    "plays": "play", "watches": "watch", "recommendations": "recommendation", "badges": "badge",
    "categories": "category",
}


@dataclass(frozen=True)
class Badge:
    key: str
    name: str
    category: str
    icon: str  # a Phosphor Fill glyph name (tracker/badge_glyphs.py)
    description: str  # what counts, the line under the name
    tiers: tuple
    goal: str  # "{n} movies": a tier's threshold in words
    unit: str  # what the running count is of, e.g. "episodes"
    hidden: bool = False
    tier_names: tuple = field(default=())  # Milestones: a name per tier

    @property
    def tier_count(self):
        return len(self.tiers)

    @property
    def one_off(self):
        return self.category == "oneoffs"

    @property
    def milestone(self):
        return self.category == "milestones"

    def unit_for(self, n):
        return UNIT_ONE.get(self.unit, self.unit) if n == 1 else self.unit


def _b(key, name, category, icon, description, tiers, goal, unit, hidden=False, names=()):
    return Badge(key, name, category, icon, description, tuple(tiers), goal, unit, hidden, tuple(names))


def _m(key, name, icon, description, unit, goal, tiers):
    """A Milestone: tiers as ((name, goal), ...)."""
    return _b(key, name, "milestones", icon, description, [g for _, g in tiers], goal, unit, names=[n for n, _ in tiers])


def _g(key, name, icon, genre, tiers):
    return _b(key, name, "genres", icon, genre, tiers, f"{{n}} {genre.lower()} titles", "titles")


GENRE_SMALL = (1, 3, 5, 10, 20, 35, 50, 75, 100, 150)
GENRE_BIG = (10, 25, 50, 100, 200, 350, 500, 750, 1000, 1500)

BADGES = (
    # Milestones
    _m("member", "Member", "cake", "Time since you joined Spool", "months", "{n}", (
        ("Teaser", 1), ("Trailer", 3), ("Pilot", 6), ("Season one", 12), ("Season two", 24), ("Season three", 36),
        ("Season four", 48), ("Season five", 60), ("Classic", 84), ("All-time classic", 120))),
    _m("hours", "Screen time", "clock", "Hours watched", "hours", "{n} hours", (
        ("Short film", 10), ("Feature", 50), ("Double feature", 100), ("Trilogy", 250), ("Miniseries", 500),
        ("Box set", 1000), ("Collection", 2500), ("Library", 5000), ("Archive", 7500), ("Vault", 10000))),
    _m("projectionist", "Projectionist", "film-slate", "Different movies watched", "movies", "{n} movies", (
        ("Ticket holder", 10), ("Front row", 50), ("Film fan", 100), ("Film buff", 250), ("Usher", 500),
        ("Projectionist", 1000), ("Festival guest", 1500), ("Festival jury", 2500), ("Movie palace", 4000),
        ("Hall of fame", 6000))),
    _m("credits_roll", "Credits roll", "television-simple", "Different episodes watched", "episodes", "{n} episodes", (
        ("One more", 50), ("Couch guest", 250), ("Season ticket", 500), ("Binge watcher", 1000), ("Prime time", 2500),
        ("Showrunner", 5000), ("Full schedule", 7500), ("Network", 10000), ("Reruns forever", 15000),
        ("Final credits", 25000))),
    _m("streak_keeper", "Streak keeper", "flame", "Longest run of days in a row", "days", "{n} days", (
        ("Spark", 3), ("Ember", 7), ("Candle", 14), ("Campfire", 30), ("Bonfire", 60), ("Blaze", 90),
        ("Wildfire", 120), ("Inferno", 180), ("Volcano", 270), ("Sun", 365))),
    _m("globetrotter", "Globetrotter", "globe-hemisphere-west", "Countries your titles come from", "countries",
       "{n} countries", (
           ("Hometown", 3), ("Road trip", 5), ("Border stamp", 10), ("Layover", 15), ("Backpacker", 25),
           ("Window seat", 40), ("World tour", 60), ("Ambassador", 80), ("Cartographer", 100), ("Whole globe", 150))),
    # Movies
    _b("studio_tour", "Studio tour", "movies", "buildings", "Movies from different studios",
       (3, 5, 10, 25, 50, 150, 400, 1000, 2500, 5000), "{n} studios", "studios"),
    _b("full_set", "Full set", "movies", "cards", "Watch every movie in a collection",
       (1, 3, 5, 10, 25, 50, 100, 175, 250, 400), "{n} collections", "collections"),
    _b("double_bill", "Double bill", "movies", "ticket", "Days with two different movies",
       (1, 5, 25, 50, 100, 200, 350, 500, 750, 1000), "{n} days", "days"),
    _b("festival", "Festival", "movies", "confetti", "Weekends with five movies",
       (1, 3, 5, 10, 20, 35, 50, 75, 100, 150), "{n} weekends", "weekends"),
    _b("epic_length", "Epic length", "movies", "hourglass-medium", "Movies over 2h 30m",
       (1, 10, 25, 50, 100, 150, 250, 400, 600, 1000), "{n} movies", "movies"),
    # TV shows
    _b("marathoner", "Marathoner", "tv", "lightning", "Most episodes in one day",
       (3, 5, 10, 20, 30, 35, 40, 50, 60, 75), "{n} episodes", "episodes"),
    _b("clean_season", "Clean season", "tv", "check-circle", "Finish whole seasons",
       (1, 5, 10, 25, 50, 100, 250, 500, 1000, 2000), "{n} seasons", "seasons"),
    _b("sunrise_to_sunset", "Sunrise to sunset", "tv", "sun-horizon", "Watch in the morning and at night",
       (1, 10, 25, 50, 100, 200, 350, 500, 750, 1000), "{n} days", "days"),
    _b("three_in_a_row", "Three in a row", "tv", "repeat", "Shows watched three days in a row",
       (1, 3, 5, 10, 25, 50, 75, 100, 150, 250), "{n} shows", "shows"),
    _b("long_runner", "Long runner", "tv", "mountains", "Finish shows with 100+ episodes",
       (1, 2, 3, 5, 10, 15, 20, 30, 40, 50), "{n} shows", "shows"),
    _b("up_to_date", "Up to date", "tv", "timer", "Airing shows you\u2019re caught up on",
       (1, 2, 3, 5, 10, 15, 20, 30, 40, 50), "{n} shows", "shows"),
    _b("series_finale", "Series finale", "tv", "flag-checkered", "Finish whole shows",
       (1, 5, 10, 25, 50, 100, 200, 350, 500, 1000), "{n} shows", "shows"),
    _b("one_sitting", "One sitting", "tv", "hourglass-high", "Finish a season in one day",
       (1, 3, 5, 10, 20, 35, 50, 75, 100, 150), "{n} seasons", "seasons"),
    _b("pilot_season", "Pilot season", "tv", "rocket-launch", "Start different shows",
       (10, 25, 50, 100, 250, 400, 600, 800, 1000, 1500), "{n} shows", "shows"),
    # Anime
    _b("filler_free", "Filler free", "anime", "fast-forward", "Finish anime, skipping the filler",
       (1, 3, 5, 10, 25, 50, 75, 100, 150, 200), "{n} anime", "anime"),
    _b("arc_runner", "Arc runner", "anime", "sword", "Watch anime episodes",
       (25, 100, 250, 500, 1000, 2000, 3500, 5000, 7500, 10000), "{n} episodes", "episodes"),
    _b("season_sweep", "Season sweep", "anime", "broom", "Seasons with 12+ episodes watched",
       (1, 3, 10, 25, 50, 75, 100, 150, 200, 300), "{n} seasons", "seasons"),
    _b("long_arc", "Long arc", "anime", "path", "Anime with 50+ episodes watched",
       (1, 2, 3, 5, 10, 15, 20, 30, 40, 50), "{n} anime", "anime"),
    _b("opening_theme", "Opening theme", "anime", "music-notes", "Start different anime",
       (5, 10, 25, 50, 100, 150, 200, 300, 400, 500), "{n} anime", "anime"),
    _b("simulcast", "Simulcast", "anime", "broadcast", "Days with three different anime",
       (1, 5, 10, 25, 50, 100, 150, 200, 300, 500), "{n} days", "days"),
    # People
    _b("saga_keeper", "Saga keeper", "people", "video-camera", "Directors with 3+ movies seen",
       (1, 3, 5, 10, 20, 50, 100, 250, 500, 1000), "{n} directors", "directors"),
    _b("directors_chair", "Director\u2019s chair", "people", "chair", "Movies by different directors",
       (5, 25, 50, 100, 250, 500, 1000, 1500, 2500, 4000), "{n} directors", "directors"),
    _b("writers_room", "Writers\u2019 room", "people", "pen-nib", "Titles by different writers",
       (10, 50, 100, 250, 500, 1000, 2000, 3000, 5000, 8000), "{n} writers", "writers"),
    _b("ensemble", "Ensemble", "people", "users-three", "See different actors",
       (50, 250, 500, 1000, 2500, 5000, 7500, 10000, 15000, 20000), "{n} actors", "actors"),
    _b("superfan", "Superfan", "people", "heart", "Most titles with one actor",
       (3, 5, 10, 15, 20, 30, 40, 50, 75, 100), "{n} titles", "titles"),
    _b("leading_role", "Leading role", "people", "mask-happy", "Actors seen in 10+ titles",
       (1, 3, 5, 10, 25, 50, 80, 125, 200, 300), "{n} actors", "actors"),
    # Genres
    _g("genre_action", "Full throttle", "crosshair", "Action", GENRE_BIG),
    _g("genre_thriller", "White knuckle", "knife", "Thriller", GENRE_BIG),
    _g("genre_adventure", "Uncharted", "compass", "Adventure", GENRE_BIG),
    _g("genre_scifi", "Far out", "planet", "Sci-fi", GENRE_BIG),
    _g("genre_comedy", "Belly laugh", "smiley", "Comedy", GENRE_BIG),
    _g("genre_horror", "Lights on", "ghost", "Horror", GENRE_BIG),
    _g("genre_drama", "Curtain call", "mask-sad", "Drama", GENRE_BIG),
    _g("genre_fantasy", "Dragons", "magic-wand", "Fantasy", GENRE_BIG),
    _g("genre_crime", "Case closed", "detective", "Crime", GENRE_BIG),
    _g("genre_mystery", "Whodunit", "magnifying-glass", "Mystery", GENRE_BIG),
    _g("genre_family", "Whole family", "baby", "Family", GENRE_BIG),
    _g("genre_history", "Period piece", "scroll", "History", GENRE_SMALL),
    _g("genre_war", "Front line", "medal-military", "War", GENRE_SMALL),
    _g("genre_animation", "Hand drawn", "paint-brush", "Animation", GENRE_BIG),
    _g("genre_music", "Soundtrack", "music-note", "Music", GENRE_SMALL),
    _g("genre_western", "Spurs", "horse", "Western", GENRE_SMALL),
    _g("genre_romance", "Meet cute", "heart", "Romance", GENRE_BIG),
    _g("genre_documentary", "True story", "camera", "Documentary", GENRE_SMALL),
    # Discovery
    _b("genre_explorer", "Genre explorer", "discovery", "compass", "Watch different genres",
       (3, 6, 10, 15, 19), "{n} genres", "genres"),
    _b("subtitle_reader", "Reads fast", "discovery", "translate", "Titles in different languages",
       (2, 4, 6, 8, 10, 15, 20, 30, 40, 50), "{n} languages", "languages"),
    _b("time_capsule", "Time capsule", "discovery", "clock-counter-clockwise", "Titles from different decades",
       (2, 4, 6, 8, 10, 11, 12), "{n} decades", "decades"),
    _b("silver_screen", "Silver screen", "discovery", "film-reel", "Titles from before 1970",
       (1, 5, 10, 25, 50, 100, 200, 350, 500, 1000), "{n} titles", "titles"),
    _b("critic", "Critic", "discovery", "star", "Rate what you watch",
       (1, 10, 25, 100, 250, 500, 1000, 2000, 3500, 5000), "{n} rated titles", "titles"),
    # Habits
    _b("encore", "Encore", "habits", "arrow-counter-clockwise", "Watch something again",
       (1, 10, 50, 100, 250, 500, 1000, 2500, 5000, 10000), "{n} plays", "plays"),
    _b("year_round", "Year round", "habits", "calendar-check", "Days with something watched",
       (7, 30, 60, 100, 200, 365, 730, 1000, 1500, 2500), "{n} days", "days"),
    _b("first_watch", "First watch", "habits", "champagne", "Log what you watch",
       (1, 10, 100, 500, 1000, 2500, 5000, 10000, 15000, 25000), "{n} watches", "watches"),
    _b("weekender", "Weekender", "habits", "couch", "Weekends watched on both days",
       (1, 4, 12, 26, 52, 104, 156, 208, 312, 520), "{n} weekends", "weekends"),
    _b("night_owl", "Night owl", "habits", "moon-stars", "Watches between 9pm and 5am",
       (1, 10, 25, 50, 100, 500, 1000, 2500, 5000, 10000), "{n} watches", "watches"),
    _b("matinee", "Matinee", "habits", "sun", "Watches between noon and 5pm",
       (5, 15, 50, 100, 250, 500, 1000, 2500, 5000, 10000), "{n} watches", "watches"),
    _b("early_bird", "Early bird", "habits", "bird", "Watches between 5am and 9am",
       (1, 10, 25, 50, 100, 200, 350, 500, 750, 1000), "{n} watches", "watches"),
    _b("comfort_title", "Comfort title", "habits", "armchair", "Plays of the same title",
       (2, 3, 5, 10, 20, 30, 40, 50, 75, 100), "{n} plays", "plays"),
    _b("premiere_night", "Premiere night", "habits", "sparkle", "Watch on the day it comes out",
       (1, 10, 25, 50, 100, 250, 500, 1000, 1500, 2500), "{n} titles", "titles"),
    # Household
    _b("movie_night", "Movie night", "household", "popcorn", "Movies watched on the same day",
       (1, 5, 10, 25, 50, 100, 150, 250, 400, 600), "{n} movies", "movies"),
    _b("group_binge", "Group binge", "household", "users-three", "Shows watched on the same day",
       (1, 3, 10, 25, 50, 75, 100, 150, 200, 300), "{n} shows", "shows"),
    _b("full_house", "Full house", "household", "house-line", "Titles three of you have seen",
       (1, 5, 10, 25, 50, 100, 200, 350, 500, 1000), "{n} titles", "titles"),
    _b("cheering_section", "Cheering section", "household", "megaphone", "Recommendations someone watched",
       (1, 5, 10, 25, 50, 75, 100, 150, 200, 300), "{n} recommendations", "recommendations"),
    _b("shared_taste", "Shared taste", "household", "heart", "Titles you both rated 8 or more",
       (1, 3, 5, 10, 25, 50, 75, 100, 200, 300), "{n} titles", "titles"),
    # One-offs
    _b("fright_night", "Fright night", "oneoffs", "skull", "Watch a horror title on October 31", (1,), "Once", "titles"),
    _b("fresh_reel", "Fresh reel", "oneoffs", "confetti", "Watch something on January 1", (1,), "Once", "days"),
    _b("hat_trick", "Hat trick", "oneoffs", "trophy", "A movie, a TV episode and an anime episode on one day",
       (1,), "Once", "days"),
    _b("completionist", "Completionist", "oneoffs", "seal-check", "Tier 1 of every badge with tiers",
       (69,), "{n} badges", "badges"),
    _b("clean_slate", "Clean slate", "oneoffs", "list-checks", "Watch 100 titles that were on your Watchlist first",
       (100,), "{n} titles", "titles"),
    _b("century", "Century", "oneoffs", "hourglass", "Watch a movie 100 or more years after it came out",
       (1,), "Once", "movies"),
    _b("all_gold", "All gold", "oneoffs", "medal", "A badge at tier 5 or higher in every category",
       (9,), "{n} categories", "categories"),
    _b("leap_day", "Leap day", "oneoffs", "calendar-plus", "Watch something on February 29", (1,), "Once", "days",
       hidden=True),
    _b("friday_13th", "Friday the 13th", "oneoffs", "cat", "Watch a horror title on a Friday the 13th", (1,), "Once",
       "titles", hidden=True),
    _b("midnight_reel", "Midnight reel", "oneoffs", "moon", "Start the year with a play between midnight and 1am",
       (1,), "Once", "plays", hidden=True),
    _b("triple_feature", "Triple feature", "oneoffs", "film-strip", "Three movies of one collection on one day",
       (1,), "Once", "days", hidden=True),
    _b("full_circle", "Full circle", "oneoffs", "arrows-clockwise",
       "Watch a title again on the same date, a year or more later", (1,), "Once", "titles", hidden=True),
)
BADGE_BY_KEY = {b.key: b for b in BADGES}
TIERED = tuple(b for b in BADGES if not b.one_off)
# Completionist and All gold are counted from the tiers held, after the others.
META_KEYS = ("completionist", "all_gold")
# A hidden badge nobody has earned is addressed by its place among the
# hidden ones ("hidden-2"), never by its key, so no page, link or popup
# gives its name away before it is earned.
HIDDEN_KEYS = [b.key for b in BADGES if b.hidden]

TOTAL_BADGES = len(BADGES)
TOTAL_TIERS = sum(b.tier_count for b in BADGES)

assert len(TIERED) == 69 and len(BADGES) - len(TIERED) == 12
assert BADGE_BY_KEY["completionist"].tiers == (len(TIERED),)
assert BADGE_BY_KEY["all_gold"].tiers == (len(TIERED_CATEGORIES),)


def hidden_token(key):
    return f"hidden-{HIDDEN_KEYS.index(key) + 1}"


def resolve_key(key):
    """A badge key from a URL: a real key, or a hidden badge's token."""
    if key.startswith("hidden-") and key[7:].isdigit() and 1 <= int(key[7:]) <= len(HIDDEN_KEYS):
        return HIDDEN_KEYS[int(key[7:]) - 1]
    return key


# What the tier ladder says next to the tier you are working on.
PROGRESS_LABELS = {"marathoner": "Your best day: {n:,}", "streak_keeper": "Your best streak: {n:,}"}


def months_text(n):
    if n < 12 or n % 12:
        return f"{n:,} month{'s' if n != 1 else ''}"
    years = n // 12
    return f"{years:,} year{'s' if years != 1 else ''}"


def amount_text(badge, n):
    """A count in words: "8 months", "2 years", "41"."""
    if badge.key == "member":
        return months_text(n)
    return f"{n:,}"


def goal_text(badge, tier):
    n = badge.tiers[tier - 1]
    if badge.key == "member":
        return months_text(n)
    if badge.one_off and n == 1:
        return "Once"
    return badge.goal.format(n=f"{n:,}").replace(f"{n:,} {badge.unit}", f"{n:,} {badge.unit_for(n)}")


def to_go_text(badge, n):
    """ "4 months", "2,088 hours", "1 day": what is left to the next tier."""
    if badge.key == "member":
        return months_text(n)
    return f"{n:,} {badge.unit_for(n)}"


# --- XP and rarity ------------------------------------------------------------


def base_xp(tier, badge=None):
    """A tier's XP: the table, half (rounded up) for a genre badge,
    ONE_OFF_XP for a one-off."""
    if badge is not None and badge.one_off:
        return ONE_OFF_XP
    xp = TIER_XP[tier - 1]
    if badge is not None and badge.category == "genres":
        return math.ceil(xp / 2)
    return xp


def household_size():
    return Profile.objects.count()


def tier_holders():
    """{(badge key, tier): profiles holding it}."""
    rows = ProfileBadgeTier.objects.values("badge_key", "tier").annotate(n=Count("profile", distinct=True))
    return {(r["badge_key"], r["tier"]): r["n"] for r in rows}


def tier_xp(tier, holders, size, badge=None):
    """What a tier pays: its base XP, however many in the household hold it.
    (Until 0.215.2 a tier under a quarter of the household paid 1.5x; a big
    household got it for almost everything and a profile alone never did.
    holders and size stay in the signature for the callers that show rarity.)"""
    return base_xp(tier, badge)


RARE_XP_NOTICE = "rare_xp"


def recount_without_rare_bonus(tier_model, profile_model):
    """0.215.2, once (migration 0107): every earned tier is set to its base XP,
    and each profile's total and seen level follow - quietly: no level-up rows,
    unlock pop-ups, notifications or feed posts. Tiers, dates and pins are
    untouched. A profile whose XP went down gets RARE_XP_NOTICE in
    pending_notices (one message on its badges page). Takes the models so the
    migration can pass its historical ones. Returns {profile id: (before,
    after)} for the profiles that changed."""
    changed = {}
    for row in tier_model.objects.all().only("pk", "badge_key", "tier", "xp").iterator():
        badge = BADGE_BY_KEY.get(row.badge_key)
        if badge is None or not 1 <= row.tier <= MAX_TIERS:
            continue
        xp = base_xp(row.tier, badge)
        if row.xp != xp:
            tier_model.objects.filter(pk=row.pk).update(xp=xp)
    totals = {}
    for profile_id, xp in tier_model.objects.values_list("profile_id", "xp"):
        totals[profile_id] = totals.get(profile_id, 0) + xp
    for profile in profile_model.objects.all().only("pk", "badge_xp", "badge_level_seen", "pending_notices"):
        before, after = profile.badge_xp, totals.get(profile.pk, 0)
        if before == after:
            continue
        fields = {"badge_xp": after}
        if profile.badge_level_seen:
            fields["badge_level_seen"] = level_info(after).level
        if after < before:
            notices = list(profile.pending_notices or [])
            if RARE_XP_NOTICE not in notices:
                fields["pending_notices"] = notices + [RARE_XP_NOTICE]
        profile_model.objects.filter(pk=profile.pk).update(**fields)
        changed[profile.pk] = (before, after)
    return changed


def rarity_text(holders, size):
    return f"{holders} of {size} profile{'s' if size != 1 else ''}"


# --- counting ---------------------------------------------------------------

Row = namedtuple("Row", "title_id kind episode_id season at rating unknown minutes")
TitleInfo = namedtuple(
    "TitleInfo",
    "kind runtime year studios countries directors genres language collection release status cast writers tmdb",
)
Other = namedtuple("Other", "title_id kind at rating profile_id")

# Genre badges: the genre names that count for each (TMDB's movie and TV
# names, and the spellings other sources use). TMDB's combined TV genres
# count for both halves.
GENRE_NAMES = {
    "genre_action": {"action", "action & adventure"},
    "genre_thriller": {"thriller"},
    "genre_adventure": {"adventure", "action & adventure"},
    "genre_scifi": {"science fiction", "science-fiction", "sci-fi", "scifi", "sci-fi & fantasy"},
    "genre_comedy": {"comedy"},
    "genre_horror": {"horror"},
    "genre_drama": {"drama"},
    "genre_fantasy": {"fantasy", "sci-fi & fantasy"},
    "genre_crime": {"crime"},
    "genre_mystery": {"mystery"},
    "genre_family": {"family"},
    "genre_history": {"history"},
    "genre_war": {"war", "war & politics"},
    "genre_animation": {"animation"},
    "genre_music": {"music"},
    "genre_western": {"western"},
    "genre_romance": {"romance"},
    "genre_documentary": {"documentary"},
}
HORROR = GENRE_NAMES["genre_horror"]
# Shows Up to date counts: still on the air.
AIRING_STATUSES = ("Returning Series", "In Production", "Planned", "Pilot")
TIME_OF_DAY_KEYS = ("night_owl", "matinee", "early_bird", "sunrise_to_sunset", "midnight_reel")


def _names(value):
    """Title.cast / directors / writers: a list of names (or of {"name": ...})."""
    out = []
    for item in value or []:
        name = item.get("name") if isinstance(item, dict) else item
        if name:
            out.append(name)
    return out


def months_between(start, end):
    """Whole calendar months from one date to another. A month after the
    31st is the last day of a shorter month; a year after February 29 is
    February 28."""
    months = (end.year - start.year) * 12 + end.month - start.month
    if end.day < min(start.day, calendar.monthrange(end.year, end.month)[1]):
        months -= 1
    return max(0, months)


class Counts:
    """Every counter for one profile, computed from the history loaded once
    (a handful of queries, never one per badge)."""

    def __init__(self, profile, before=None, now=None):
        self.profile = profile
        self.tz = selectors.profile_zoneinfo(profile)
        self.server_tz = timezone.get_default_timezone()
        self.before = before  # only plays watched before this (settle_imported_plays)
        self.now = now or timezone.now()
        self.dates = {}  # one-off key: the day it was first reached

    @cached_property
    def rows(self):
        events = WatchEvent.objects.filter(profile=self.profile)
        if self.before is not None:
            events = events.filter(watched_at__lt=self.before)
        raw = events.annotate(
            minutes=Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)
        ).values_list(
            "title_id", "title__media_type", "episode_id", "episode__season", "watched_at", "user_rating",
            "time_unknown", "minutes",
        )
        out = []
        for t, k, e, s, at, r, unknown, minutes in raw:
            # A play with no time of day keeps the date it was saved for, in
            # the zone the import used (the server's), not the profile's.
            out.append(Row(t, k, e, s, at.astimezone(self.server_tz if unknown else self.tz), r, unknown, minutes or 0))
        out.sort(key=lambda r: r.at)
        return out

    @cached_property
    def timed(self):
        """Plays whose time of day is known (the time-of-day badges)."""
        return [r for r in self.rows if not r.unknown]

    @cached_property
    def titles(self):
        ids = {r.title_id for r in self.rows}
        genre_names = dict(Genre.objects.values_list("id", "name"))
        genres = defaultdict(set)
        for title_id, genre_id in Title.genres.through.objects.filter(title_id__in=ids).values_list("title_id", "genre_id"):
            genres[title_id].add(genre_id)
        info = {}
        for (pk, kind, runtime, year, studio, country, directors, studios, countries, language, collection,
             release, status, cast, writers, external) in Title.objects.filter(id__in=ids).values_list(
            "id", "media_type", "runtime_minutes", "year", "studio", "country", "directors", "studios", "countries",
            "original_language", "collection_tmdb_id", "release_date", "show_status", "cast", "writers", "external_ids",
        ):
            info[pk] = TitleInfo(
                kind, runtime or 0, year or 0,
                [s for s in (studios or []) if s] or ([studio] if studio else []),
                [c for c in (countries or []) if c] or ([country] if country else []),
                _names(directors),
                {genre_names.get(g, "").lower(): g for g in genres[pk]},
                (language or "").lower(), collection, release, status or "",
                _names(cast), _names(writers), str((external or {}).get("tmdb") or ""),
            )
        return info

    def _of(self, *kinds):
        return [r for r in self.rows if r.kind in kinds]

    def _day(self, r):
        return r.at.date()

    def _first(self, key, rows):
        """Remembers the first day a one-off was reached; returns 1 or 0."""
        rows = list(rows)
        if rows:
            self.dates[key] = min(self._day(r) for r in rows)
            return 1
        return 0

    @cached_property
    def movie_ids(self):
        return {r.title_id for r in self._of(MediaType.MOVIE)}

    @cached_property
    def seasons(self):
        """{(title id, season): (episodes, aired)} from TMDB (TitleSeason), specials left out."""
        ids = {r.title_id for r in self.rows if r.kind != MediaType.MOVIE}
        return {
            (t, s): (n, aired)
            for t, s, n, aired in TitleSeason.objects.filter(title_id__in=ids, season__gte=1).values_list(
                "title_id", "season", "episode_count", "aired_count"
            )
        }

    @cached_property
    def episodes_by_season(self):
        """{(title id, season): {episode id: [days watched]}}."""
        out = defaultdict(lambda: defaultdict(list))
        for r in self.rows:
            if r.episode_id and r.season:
                out[(r.title_id, r.season)][r.episode_id].append(self._day(r))
        return out

    @cached_property
    def finished(self):
        """{media type: set of title ids} marked finished (WatchProgress completed)."""
        out = defaultdict(set)
        for title_id, kind in WatchProgress.objects.filter(
            profile=self.profile, status=WatchProgress.Status.COMPLETED
        ).values_list("title_id", "title__media_type"):
            out[kind].add(title_id)
        return out

    # Milestones
    def member(self):
        joined = timezone.localtime(self.profile.created_at, self.tz).date() if self.profile.created_at else None
        if joined is None:
            return 0
        return months_between(joined, timezone.localtime(self.now, self.tz).date())

    def hours(self):
        """The same watch time as the stats page (selectors.watch_time_breakdown)."""
        minutes = sum(r.minutes for r in self.rows if r.kind in (MediaType.MOVIE, MediaType.TV, MediaType.ANIME))
        return round(minutes / 60)

    def projectionist(self):
        return len(self.movie_ids)

    def credits_roll(self):
        return len({r.episode_id for r in self._of(MediaType.TV) if r.episode_id})

    def streak_keeper(self):
        return selectors.streaks(self.profile)[1]

    def globetrotter(self):
        return len({c for info in self.titles.values() for c in info.countries})

    # Movies
    def studio_tour(self):
        return len({s for t in self.movie_ids for s in self.titles[t].studios})

    @cached_property
    def watched_movie_tmdb(self):
        return {self.titles[t].tmdb for t in self.movie_ids if self.titles[t].tmdb}

    def full_set(self):
        ids = {self.titles[t].collection for t in self.movie_ids if self.titles[t].collection}
        if not ids:
            return 0
        done = 0
        for released in TmdbCollection.objects.filter(tmdb_id__in=ids).values_list("released_movie_ids", flat=True):
            parts = {str(i) for i in released or []}
            if len(parts) >= 2 and parts <= self.watched_movie_tmdb:
                done += 1
        return done

    def double_bill(self):
        per_day = defaultdict(set)
        for r in self._of(MediaType.MOVIE):
            per_day[self._day(r)].add(r.title_id)
        return sum(1 for ids in per_day.values() if len(ids) >= 2)

    def festival(self):
        """Weekends (a Saturday and the Sunday after it) with five or more different movies."""
        per_weekend = defaultdict(set)
        for r in self._of(MediaType.MOVIE):
            day = self._day(r)
            if day.weekday() >= 5:
                per_weekend[day - datetime.timedelta(days=day.weekday() - 5)].add(r.title_id)
        return sum(1 for ids in per_weekend.values() if len(ids) >= 5)

    def epic_length(self):
        return sum(1 for t in self.movie_ids if self.titles[t].runtime >= 150)

    # TV shows
    def marathoner(self):
        per_day = Counter(self._day(r) for r in self._of(MediaType.TV, MediaType.ANIME) if r.episode_id)
        return max(per_day.values(), default=0)

    def _tv_seasons(self):
        for (title_id, season), episodes in self.episodes_by_season.items():
            info = self.titles.get(title_id)
            known = self.seasons.get((title_id, season))
            if info and info.kind == MediaType.TV and known:
                yield title_id, season, episodes, known

    def clean_season(self):
        """Seasons with every aired episode watched (TV shows, no specials)."""
        return sum(1 for _, _, episodes, (_, aired) in self._tv_seasons() if aired and len(episodes) >= aired)

    def one_sitting(self):
        """Whole seasons (6 or more episodes, all aired) watched on one day."""
        total = 0
        for _, _, episodes, (count, aired) in self._tv_seasons():
            if aired < 6 or aired < count:
                continue
            per_day = Counter(day for days in episodes.values() for day in set(days))
            if per_day and max(per_day.values()) >= aired:
                total += 1
        return total

    def sunrise_to_sunset(self):
        morning, night = set(), set()
        for r in self.timed:
            if r.at.hour < 12:
                morning.add(r.at.date())
            if r.at.hour >= 21:
                night.add(r.at.date())
        return len(morning & night)

    def three_in_a_row(self):
        days_by_show = defaultdict(set)
        for r in self._of(MediaType.TV):
            days_by_show[r.title_id].add(self._day(r))
        total = 0
        for days in days_by_show.values():
            if any({d + datetime.timedelta(days=1), d + datetime.timedelta(days=2)} <= days for d in days):
                total += 1
        return total

    @cached_property
    def show_episodes(self):
        """{title id: (episodes on TMDB, aired, watched)} for TV shows, over their numbered seasons."""
        totals = defaultdict(lambda: [0, 0])
        for (title_id, _), (count, aired) in self.seasons.items():
            totals[title_id][0] += count
            totals[title_id][1] += aired
        watched = Counter()
        for (title_id, _), episodes in self.episodes_by_season.items():
            watched[title_id] += len(episodes)
        return {t: (n, aired, watched[t]) for t, (n, aired) in totals.items()}

    def long_runner(self):
        done = self.finished[MediaType.TV]
        return sum(1 for t, (n, _, _) in self.show_episodes.items() if t in done and n >= 100)

    def up_to_date(self):
        return sum(
            1 for t, (_, aired, seen) in self.show_episodes.items()
            if aired and seen >= aired and self.titles.get(t) and self.titles[t].kind == MediaType.TV
            and self.titles[t].status in AIRING_STATUSES
        )

    def series_finale(self):
        return len(self.finished[MediaType.TV])

    def pilot_season(self):
        return len({r.title_id for r in self._of(MediaType.TV)})

    # Anime
    def filler_free(self):
        return len(self.finished[MediaType.ANIME])

    def arc_runner(self):
        return len({r.episode_id for r in self._of(MediaType.ANIME) if r.episode_id})

    def season_sweep(self):
        episodes = defaultdict(set)
        for r in self._of(MediaType.ANIME):
            if r.episode_id:
                episodes[(r.title_id, r.season)].add(r.episode_id)
        return sum(1 for ids in episodes.values() if len(ids) >= 12)

    def long_arc(self):
        episodes = defaultdict(set)
        for r in self._of(MediaType.ANIME):
            if r.episode_id:
                episodes[r.title_id].add(r.episode_id)
        return sum(1 for ids in episodes.values() if len(ids) >= 50)

    def opening_theme(self):
        return len({r.title_id for r in self._of(MediaType.ANIME)})

    def simulcast(self):
        per_day = defaultdict(set)
        for r in self._of(MediaType.ANIME):
            per_day[self._day(r)].add(r.title_id)
        return sum(1 for ids in per_day.values() if len(ids) >= 3)

    # People (movies, shows and anime, except where it says movies)
    def saga_keeper(self):
        by_director = Counter()
        for t in self.movie_ids:
            for director in set(self.titles[t].directors):
                by_director[director] += 1
        return sum(1 for n in by_director.values() if n >= 3)

    def directors_chair(self):
        return len({d for t in self.movie_ids for d in self.titles[t].directors})

    def writers_room(self):
        return len({w for info in self.titles.values() for w in info.writers})

    @cached_property
    def actor_titles(self):
        per_actor = Counter()
        for info in self.titles.values():
            for actor in set(info.cast):
                per_actor[actor] += 1
        return per_actor

    def ensemble(self):
        return len(self.actor_titles)

    def superfan(self):
        return max(self.actor_titles.values(), default=0)

    def leading_role(self):
        return sum(1 for n in self.actor_titles.values() if n >= 10)

    # Genres: every title once
    def _genre(self, key):
        names = GENRE_NAMES[key]
        return sum(1 for info in self.titles.values() if names & info.genres.keys())

    # Discovery
    def genre_explorer(self):
        return len({g for info in self.titles.values() for g in info.genres.values()})

    def subtitle_reader(self):
        return len({info.language for info in self.titles.values() if info.language})

    def time_capsule(self):
        return len({info.year // 10 for info in self.titles.values() if info.year})

    def silver_screen(self):
        return sum(1 for info in self.titles.values() if 0 < info.year < 1970)

    def critic(self):
        return len({r.title_id for r in self.rows if r.rating})

    # Habits
    def encore(self):
        """Every play after the first of the same movie or episode."""
        plays = Counter()
        for r in self.rows:
            if r.episode_id:
                plays[("e", r.episode_id)] += 1
            elif r.kind == MediaType.MOVIE:
                plays[("t", r.title_id)] += 1
        return sum(n - 1 for n in plays.values())

    def year_round(self):
        return len({self._day(r) for r in self.rows})

    def first_watch(self):
        return len(self.rows)

    def weekender(self):
        days = defaultdict(set)
        for r in self.rows:
            day = self._day(r)
            if day.weekday() >= 5:
                days[day.isocalendar()[:2]].add(day.weekday())
        return sum(1 for d in days.values() if d == {5, 6})

    def night_owl(self):
        return sum(1 for r in self.timed if r.at.hour >= 21 or r.at.hour < 5)

    def matinee(self):
        return sum(1 for r in self.timed if 12 <= r.at.hour < 17)

    def early_bird(self):
        return sum(1 for r in self.timed if 5 <= r.at.hour < 9)

    def comfort_title(self):
        plays = Counter()
        for r in self.rows:
            plays[r.episode_id and ("e", r.episode_id) or ("t", r.title_id)] += 1
        return max(plays.values(), default=0)

    def premiere_night(self):
        """Movies watched on their release date, and episodes on their air date
        where Spool knows it (ReleaseSchedule), in the profile's time zone.
        Each movie or episode once."""
        seen = set()
        for r in self._of(MediaType.MOVIE):
            release = self.titles[r.title_id].release
            if release and self._day(r) == release:
                seen.add(("t", r.title_id))
        aired = {}
        rows = ReleaseSchedule.objects.filter(
            episode__isnull=False,
            release_type__in=(ReleaseSchedule.ReleaseType.EPISODE, ReleaseSchedule.ReleaseType.SEASON_PREMIERE),
            title_id__in=WatchEvent.objects.filter(profile=self.profile).values("title_id"),
        ).values_list("episode_id", "release_date", "has_exact_time")
        for episode_id, at, exact in rows:
            # Without a time the date is the day itself, whatever the zone.
            day = at.astimezone(self.tz).date() if exact else at.astimezone(datetime.timezone.utc).date()
            aired[episode_id] = min(day, aired.get(episode_id, day))
        for r in self.rows:
            if r.episode_id in aired and self._day(r) == aired[r.episode_id]:
                seen.add(("e", r.episode_id))
        return len(seen)

    # Household
    @cached_property
    def others(self):
        """Other profiles' watches of the titles this profile watched (only
        profiles that share their activity)."""
        ids = {r.title_id for r in self.rows}
        raw = (
            WatchEvent.objects.filter(title_id__in=ids, profile__share_activity=True)
            .exclude(profile=self.profile)
            .values_list("title_id", "title__media_type", "watched_at", "user_rating", "profile_id")
        )
        return [Other(t, k, at.astimezone(self.tz), r, p) for t, k, at, r, p in raw]

    def movie_night(self):
        mine = {(r.title_id, self._day(r)) for r in self._of(MediaType.MOVIE)}
        theirs = {(r.title_id, r.at.date()) for r in self.others if r.kind == MediaType.MOVIE}
        return len({title for title, _ in mine & theirs})

    def group_binge(self):
        kinds = (MediaType.TV, MediaType.ANIME)
        mine = {(r.title_id, self._day(r)) for r in self._of(*kinds)}
        theirs = {(r.title_id, r.at.date()) for r in self.others if r.kind in kinds}
        return len({title for title, _ in mine & theirs})

    def full_house(self):
        """Titles at least three people have watched, you included."""
        viewers = defaultdict(set)
        for r in self.others:
            viewers[r.title_id].add(r.profile_id)
        return sum(1 for people in viewers.values() if len(people) >= 2)

    def cheering_section(self):
        return Recommendation.objects.filter(from_profile=self.profile, status=Recommendation.Status.WATCHED).count()

    def shared_taste(self):
        mine = {r.title_id for r in self.rows if r.rating and r.rating >= 8}
        theirs = {r.title_id for r in self.others if r.rating and r.rating >= 8}
        return len(mine & theirs)

    # One-offs
    def _horror(self, r):
        info = self.titles.get(r.title_id)
        return bool(info and HORROR & info.genres.keys())

    def fright_night(self):
        return self._first("fright_night", (r for r in self.rows if self._horror(r) and (r.at.month, r.at.day) == (10, 31)))

    def fresh_reel(self):
        return self._first("fresh_reel", (r for r in self.rows if (r.at.month, r.at.day) == (1, 1)))

    def hat_trick(self):
        kinds = defaultdict(set)
        for r in self.rows:
            if r.kind == MediaType.MOVIE or r.episode_id:
                kinds[self._day(r)].add(r.kind)
        days = [d for d, k in kinds.items() if {MediaType.MOVIE, MediaType.TV, MediaType.ANIME} <= k]
        if days:
            self.dates["hat_trick"] = min(days)
        return 1 if days else 0

    def clean_slate(self):
        """Titles cleared from the Watchlist by finishing them (recorded since 0.205)."""
        rows = WatchlistClearing.objects.filter(profile=self.profile)
        if self.before is not None:
            rows = rows.filter(cleared_at__lt=self.before)
        cleared = sorted(rows.values_list("cleared_at", "title_id"))
        seen, n = set(), 0
        for at, title_id in cleared:
            if title_id not in seen:
                seen.add(title_id)
                n += 1
                if n == 100:
                    self.dates["clean_slate"] = timezone.localtime(at, self.tz).date()
        return n

    def century(self):
        def old_enough(r):
            info = self.titles.get(r.title_id)
            if not info:
                return False
            released = info.release or (datetime.date(info.year, 12, 31) if info.year else None)
            if released is None:
                return False
            day = self._day(r)
            try:
                hundred = released.replace(year=released.year + 100)
            except ValueError:  # February 29
                hundred = released.replace(year=released.year + 100, day=28)
            return day >= hundred

        return self._first("century", (r for r in self._of(MediaType.MOVIE) if old_enough(r)))

    def leap_day(self):
        return self._first("leap_day", (r for r in self.rows if (r.at.month, r.at.day) == (2, 29)))

    def friday_13th(self):
        return self._first(
            "friday_13th", (r for r in self.rows if r.at.day == 13 and r.at.weekday() == 4 and self._horror(r))
        )

    def midnight_reel(self):
        return self._first("midnight_reel", (r for r in self.timed if (r.at.month, r.at.day, r.at.hour) == (1, 1, 0)))

    def triple_feature(self):
        per_day = defaultdict(set)
        for r in self._of(MediaType.MOVIE):
            collection = self.titles[r.title_id].collection
            if collection:
                per_day[(self._day(r), collection)].add(r.title_id)
        days = [day for (day, _), ids in per_day.items() if len(ids) >= 3]
        if days:
            self.dates["triple_feature"] = min(days)
        return 1 if days else 0

    def full_circle(self):
        days = defaultdict(set)
        for r in self.rows:
            days[r.title_id].add(self._day(r))
        found = []
        for title_days in days.values():
            by_date = defaultdict(list)
            for d in title_days:
                by_date[(d.month, d.day)].append(d)
            for same in by_date.values():
                if len({d.year for d in same}) >= 2:
                    found.append(sorted(same)[1])
        if found:
            self.dates["full_circle"] = min(found)
        return 1 if found else 0

    # Completionist and All gold: counted from the tiers held.
    def meta(self, held, size):
        """{"completionist", "all_gold"} from {(badge key, tier)} held. With
        one profile the Household badges count as done (nobody to share them with)."""
        alone = size <= 1
        top = defaultdict(int)
        for key, tier in held:
            top[key] = max(top[key], tier)
        completionist = sum(1 for b in TIERED if top[b.key] >= 1 or (alone and b.category == "household"))
        all_gold = sum(
            1 for c in TIERED_CATEGORIES
            if (alone and c == "household") or any(top[b.key] >= 5 for b in TIERED if b.category == c)
        )
        return {"completionist": completionist, "all_gold": all_gold}

    def all(self, held=None, size=None):
        counts = {}
        for badge in BADGES:
            if badge.key in META_KEYS:
                continue
            if badge.category == "genres":
                counts[badge.key] = self._genre(badge.key)
            else:
                counts[badge.key] = int(getattr(self, badge.key)())
        if held is None:
            held = set(ProfileBadgeTier.objects.filter(profile=self.profile).values_list("badge_key", "tier"))
        counts.update(self.meta(held, household_size() if size is None else size))
        return counts


def compute_counts(profile, before=None):
    """{badge key: running count} for a profile's whole history (or only the
    plays watched before `before`)."""
    return Counts(profile, before=before).all()


# The counts a page shows, left in the cache by the last rebuild (no timeout:
# replaced by the next rebuild), so a page never recounts. CACHE_VERSION
# changes whenever the registry does.
CACHE_VERSION = "0214"


def counts_cache_key(profile_id):
    return f"badge-counts:{CACHE_VERSION}:{profile_id}"


def _store_counts(profile, counts, dates):
    try:
        cache.set(counts_cache_key(profile.pk), {"counts": counts, "dates": {k: d.isoformat() for k, d in dates.items()}},
                  None)
    except Exception:
        logger.warning("Could not cache the badge counts of profile %s", profile.pk)


def cached_counts(profile):
    """(counts, one-off dates) as the last rebuild left them. Only on a miss
    (a fresh cache) are they counted here, read-only (nothing is awarded),
    and stored for the next page."""
    try:
        hit = cache.get(counts_cache_key(profile.pk))
    except Exception:
        hit = None
    if hit:
        return hit["counts"], {k: datetime.date.fromisoformat(v) for k, v in hit["dates"].items()}
    c = Counts(profile)
    counts = c.all()
    _store_counts(profile, counts, c.dates)
    return counts, c.dates


# --- rebuilding -------------------------------------------------------------


@dataclass
class RebuildResult:
    new_tiers: list
    level_before: int
    level_after: int
    silent: bool


def visible_to(viewer, target):
    """May `viewer` see `target`'s badge data? Always their own; someone else's
    only when they show their badges and share their activity (the badges are
    derived from the watch history, so a private history keeps them private)."""
    return viewer.pk == target.pk or (target.show_badges and target.share_activity)


def visible_q(viewer, field="profile"):
    """visible_to as a query filter on `field` (a Profile foreign key, or ""
    for Profile itself): the profiles whose badge data `viewer` may see.
    With no viewer, only those who show their badges and share activity."""
    prefix = f"{field}__" if field else ""
    q = Q(**{f"{prefix}show_badges": True, f"{prefix}share_activity": True})
    if viewer is not None:
        q |= Q(**{field or "pk": viewer.pk})
    return q


def mark_stale(profile_id):
    """Cheap: flag a profile for a rebuild on the next page that needs one."""
    Profile.objects.filter(pk=profile_id, badges_stale=False).update(badges_stale=True)


def mark_all_stale():
    Profile.objects.filter(badges_stale=False).update(badges_stale=True)


def refresh_all():
    """Recount every profile now (Q4). For when title data changed under the
    history - a backfill, the nightly job - which no watch marks stale, so a
    badge whose count already passed its goal ("32 / 1") gets awarded. Never
    raises (ensure_fresh). Returns how many profiles were rebuilt.

    What this awards comes from old plays, so it is awarded quietly (no
    unlock pop-up, feed post or level-up); a new Member tier is the
    exception (rebuild). A profile a new watch already flagged is rebuilt as
    usual, so that watch's own unlock still shows."""
    watched_since = set(Profile.objects.filter(badges_stale=True).values_list("pk", flat=True))
    mark_all_stale()
    rebuilt = 0
    for profile in Profile.objects.all():
        if ensure_fresh(profile, quiet=profile.pk not in watched_since) is not None:
            rebuilt += 1
    return rebuilt


def refresh_profiles(profile_ids):
    """refresh_all for just these profiles (title_details, after a batch):
    recounted quietly; a profile a new watch already flagged gets its normal
    rebuild, in which what the old plays reach is still quiet (rebuild,
    _details_filling). Returns how many were rebuilt."""
    profiles = list(Profile.objects.filter(pk__in=profile_ids))
    watched_since = {p.pk for p in profiles if p.badges_stale}
    Profile.objects.filter(pk__in=profile_ids, badges_stale=False).update(badges_stale=True)
    rebuilt = 0
    for profile in profiles:
        profile.badges_stale = True
        if ensure_fresh(profile, quiet=profile.pk not in watched_since) is not None:
            rebuilt += 1
    return rebuilt


def _details_filling():
    """Is the title-details fill (title_details.py) still filling in titles?
    While it is, what old plays newly reach must not make a sound."""
    try:
        from . import title_details

        return title_details.first_pass().exists()
    except Exception:
        return False


# Tiers that are announced even in a quiet rebuild (but not in the first,
# silent one): they come from the calendar, not from old plays.
CALENDAR_KEYS = ("member",)


def rebuild(profile, quiet=False, before=None, now=None):
    """Recount the history and award every tier newly reached. Never removes
    one. The first rebuild of a profile backfills silently, and so does a
    quiet one (refresh_all, settle_imported_plays, the title-details fill),
    except for a new Member tier. before: count only the plays watched before
    then."""
    now = now or timezone.now()
    backfill = profile.badge_level_seen == 0
    silent = backfill or quiet
    if not silent and before is None and _details_filling():
        # Titles are still getting their details: what the older plays reach
        # with them is awarded quietly first, so only the newer plays announce.
        rebuild(profile, quiet=True, before=now - OLD_PLAY_AGE, now=now)
        profile.refresh_from_db(fields=["badge_xp", "badge_level_seen"])
    counter = Counts(profile, before=before, now=now)
    size = household_size()
    holders = tier_holders()
    have = set(ProfileBadgeTier.objects.filter(profile=profile).values_list("badge_key", "tier"))
    counts = {}
    new_tiers = []

    def award(badge, count):
        for tier, threshold in enumerate(badge.tiers, start=1):
            if count < threshold or (badge.key, tier) in have:
                continue
            quiet_row = silent and not (not backfill and badge.key in CALENDAR_KEYS)
            xp = tier_xp(tier, holders.get((badge.key, tier), 0), size, badge)
            try:
                with transaction.atomic():
                    row = ProfileBadgeTier.objects.create(
                        profile=profile, badge_key=badge.key, tier=tier, xp=xp,
                        earned_at=None if quiet_row else now, notified=quiet_row,
                    )
            except IntegrityError:  # a concurrent rebuild got there first
                continue
            have.add((badge.key, tier))
            holders[(badge.key, tier)] = holders.get((badge.key, tier), 0) + 1
            new_tiers.append(row)

    for badge in BADGES:
        if badge.key in META_KEYS:
            continue
        count = counter._genre(badge.key) if badge.category == "genres" else int(getattr(counter, badge.key)())
        counts[badge.key] = count
        award(badge, count)
    meta = counter.meta(have, size)
    for key in META_KEYS:
        counts[key] = meta[key]
        award(BADGE_BY_KEY[key], meta[key])
    if before is None:
        _store_counts(profile, counts, counter.dates)
    total_xp = sum(ProfileBadgeTier.objects.filter(profile=profile).values_list("xp", flat=True))
    level_before = level_info(profile.badge_xp).level
    level_after = level_info(total_xp).level
    if not silent:
        for level in range(level_before + 1, level_after + 1):
            ProfileLevelUp.objects.get_or_create(
                profile=profile, level=level, scale=LEVEL_SCALE,
                defaults={"xp_total": total_xp, "rank_name": level_name(level)},
            )
    fields = {"badge_xp": total_xp, "badges_checked_at": now, "badge_level_seen": level_after}
    if before is None:
        fields["badges_stale"] = False
    Profile.objects.filter(pk=profile.pk).update(**fields)
    profile.badge_xp, profile.badges_checked_at, profile.badge_level_seen = total_xp, now, level_after
    if before is None:
        profile.badges_stale = False
    return RebuildResult(new_tiers, level_before, level_after, silent)


# An imported or synced play older than this was not "earned today".
OLD_PLAY_AGE = datetime.timedelta(hours=48)


def settle_imported_plays(profile, now=None):
    """After an import or a sync (import_pipeline, tasks._run_sync): whatever
    the plays older than OLD_PLAY_AGE reach is awarded quietly now - no
    unlock pop-up, feed post or level-up - and the profile is marked stale so
    the next page's normal rebuild shows only what the newer plays add on
    top. Never raises."""
    now = now or timezone.now()
    try:
        # 0.214.0: a date-only import's plays have no time of day; mark them
        # before counting, and fill in the details of the titles it brought.
        from . import title_details

        title_details.flag_time_unknown(profile.pk)
        title_details.queue_fill()
    except Exception:
        logger.exception("Marking imported plays / queueing title details for profile %s failed", profile.pk)
    try:
        rebuild(profile, quiet=True, before=now - OLD_PLAY_AGE, now=now)
    except Exception:
        logger.exception("Settling imported plays for profile %s failed", profile.pk)
    mark_stale(profile.pk)


def needs_rebuild(profile):
    if profile.badges_stale or profile.badge_level_seen == 0:
        return True
    checked = profile.badges_checked_at
    return checked is None or timezone.now() - checked > RECHECK_AFTER


def ensure_fresh(profile, quiet=False):
    """Rebuild when the history moved (or it has been a while). Never raises:
    a badge problem must not take a page down. Pages don't call this (they
    queue it, ensure_fresh_in_background); the worker and the jobs do."""
    if profile is None or not needs_rebuild(profile):
        return None
    try:
        return rebuild(profile, quiet=quiet)
    except Exception:
        logger.exception("Rebuilding badges for profile %s failed", profile.pk)
        return None


# How long a queued rebuild keeps further page loads from queueing another.
REBUILD_QUEUED_SECONDS = 120


def rebuild_queued_key(profile_id):
    return f"badges-rebuild-queued:{profile_id}"


def release_rebuild_slot(profile_id):
    try:
        cache.delete(rebuild_queued_key(profile_id))
    except Exception:
        logger.warning("Could not clear the queued-rebuild marker for profile %s", profile_id)


def ensure_fresh_in_background(profile):
    """What every full page calls: when the badges are out of date, queue the
    rebuild (tasks.rebuild_badges) instead of making this request wait for it.
    The page shows the badges as they were; the next one has the new ones. One
    queued rebuild per profile at a time. Never raises. With
    BADGE_REBUILD_IN_BACKGROUND off (the test suite, which has no broker) it
    just rebuilds on the spot like ensure_fresh."""
    if profile is None or not needs_rebuild(profile):
        return
    if not getattr(settings, "BADGE_REBUILD_IN_BACKGROUND", True):
        ensure_fresh(profile)
        return
    key = rebuild_queued_key(profile.pk)
    try:
        if not cache.add(key, 1, REBUILD_QUEUED_SECONDS):
            return
        try:
            from .tasks import rebuild_badges

            rebuild_badges.apply_async(args=[profile.pk], retry=False)
        except Exception:
            release_rebuild_slot(profile.pk)
            raise
    except Exception:
        logger.exception("Queueing a badge rebuild for profile %s failed", profile.pk)


# --- what the pages show ----------------------------------------------------

STATES = ("new", "complete", "earned", "progress", "locked", "hidden")


def _earned_by_badge(profile):
    earned = defaultdict(dict)
    for row in ProfileBadgeTier.objects.filter(profile=profile):
        earned[row.badge_key][row.tier] = row
    return earned


def tier_name(badge, tier):
    """A Milestone's name for a tier; "Tier N" for the rest."""
    if badge.tier_names and 1 <= tier <= len(badge.tier_names):
        return badge.tier_names[tier - 1]
    return f"Tier {tier}"


def badge_card(badge, counts, earned_tiers, holders, size, now=None, dates=None):
    """Everything a page needs to draw one badge for one profile."""
    now = now or timezone.now()
    tiers_done = max(earned_tiers, default=0) if earned_tiers else 0
    tiers_done = min(tiers_done, badge.tier_count)
    count = counts.get(badge.key, 0)
    total = badge.tier_count
    complete = tiers_done >= total
    recent = any(
        t.earned_at and now - t.earned_at < datetime.timedelta(hours=NEW_TIER_HOURS) for t in earned_tiers.values()
    )
    if badge.hidden and tiers_done == 0:
        state = "hidden"
    elif complete:
        state = "complete"
    elif recent:
        state = "new"
    elif tiers_done:
        state = "earned"
    elif count > 0:
        state = "progress"
    else:
        state = "locked"
    masked = state == "hidden"
    target = None if complete else badge.tiers[tiers_done]
    floor = badge.tiers[tiers_done - 1] if tiers_done else 0
    rarest = None
    if earned_tiers:
        rarest = min(holders.get((badge.key, t), 0) for t in earned_tiers)
    to_go = max(0, target - count) if target else 0
    if masked:
        caption = "Keep watching"
    elif complete:
        caption = "All tiers done" if total > 1 else "Earned"
    elif recent and tiers_done == 1 and count <= badge.tiers[0]:
        caption = "Just now"
    else:
        caption = f"{count:,} / {target:,}"
    earned_on = None
    if badge.one_off and tiers_done:
        row = earned_tiers.get(1)
        earned_on = (timezone.localtime(row.earned_at).date() if row and row.earned_at else None) or (dates or {}).get(badge.key)
    current_name = tier_name(badge, tiers_done) if tiers_done else tier_name(badge, 1)
    next_name = None if complete else tier_name(badge, tiers_done + 1)
    return {
        "key": hidden_token(badge.key) if masked else badge.key,
        "name": "Hidden" if masked else badge.name,
        "badge_name": "Hidden" if masked else badge.name,
        "unit": "" if masked else badge.unit_for(target if target is not None else count),
        # "57 of 60 countries", "8 months of 1 year": Almost there.
        "of_text": "" if masked or target is None else (
            f"{amount_text(badge, count)} of {amount_text(badge, target)}" if badge.key == "member"
            else f"{count:,} of {target:,} {badge.unit_for(target)}"),
        "category": badge.category,
        "icon": "lock" if masked else badge.icon,
        "description": "" if masked else badge.description,
        "state": state,
        "masked": masked,
        "milestone": badge.milestone,
        "one_off": badge.one_off,
        "tiers_done": tiers_done,
        "tier_total": total,
        "next_tier": None if complete else tiers_done + 1,
        "pips": [
            "complete" if complete and i <= tiers_done else ("earned" if i <= tiers_done else "empty")
            for i in range(1, total + 1)
        ],
        "count": count,
        "count_text": "" if masked else amount_text(badge, count),
        "target": target,
        "target_text": "" if masked or target is None else amount_text(badge, target),
        "to_go": to_go,
        "to_go_text": "" if masked or target is None else to_go_text(badge, to_go),
        "caption": caption,
        "percent": 100 if complete else min(100, int(count / target * 100)) if target else 0,
        # How far into the current tier (from the last goal reached to the next).
        "tier_percent": 100 if complete else (
            min(100, max(0, int((count - floor) / (target - floor) * 100))) if target and target > floor else 0),
        "complete": complete,
        "tier_name": "Hidden" if masked else current_name,
        "next_name": None if masked else next_name,
        "earned_on": earned_on,
        "rarest_holders": rarest,
        "rarest_text": rarity_text(rarest, size) if rarest is not None else "",
        "xp_earned": sum(t.xp for t in earned_tiers.values()),
        "xp_total": sum(base_xp(t, badge) for t in range(1, total + 1)),
    }


def profile_cards(profile, now=None):
    """Every badge for a profile, grouped by category, plus the page's stats.
    Reads the counts the last rebuild left (cached_counts): the recount, if
    one is due, is queued for the worker."""
    ensure_fresh_in_background(profile)
    counts, dates = cached_counts(profile)
    earned = _earned_by_badge(profile)
    holders = tier_holders()
    size = household_size()
    now = now or timezone.now()
    cards = [badge_card(b, counts, earned.get(b.key, {}), holders, size, now, dates) for b in BADGES]
    by_category = []
    for category in CATEGORIES:
        items = [c for c in cards if c["category"] == category.key]
        by_category.append({
            "category": category,
            "cards": items,
            "tiers_done": sum(c["tiers_done"] for c in items),
            "tiers_total": sum(c["tier_total"] for c in items),
            "badges_done": sum(1 for c in items if c["tiers_done"]),
            "badges_total": len(items),
        })
    held = [(holders.get((b.key, t), 0), b, t) for b in BADGES for t in earned.get(b.key, {})]
    rarest = None
    if held:
        n, badge, tier = min(held, key=lambda h: (h[0], -h[2]))
        rarest = {"badge": badge, "tier": tier, "holders": n, "text": rarity_text(n, size),
                  "share": f"{n} in {size}",
                  "note": f"Tier {tier}, {n} of {size} profile{'s' if size != 1 else ''} {'have' if n != 1 else 'has'} it"}
    info = level_info(profile.badge_xp)
    earned_count = sum(1 for c in cards if c["tiers_done"])
    return {
        "level": info,
        "levels": [{"level": i * LEVELS_PER_RANK + 1, "name": n, "floor": f, "rank": i + 1,
                    "reached": info.level >= i * LEVELS_PER_RANK + 1} for i, (n, f) in enumerate(LEVELS)],
        "categories": by_category,
        "cards": cards,
        "level_block": level_block(info),
        "badges_earned": earned_count,
        "badges_total": TOTAL_BADGES,
        "badges_unit": f"of {TOTAL_BADGES}",
        "tiers_unit": f"of {TOTAL_TIERS}",
        "not_earned_note": f"{TOTAL_BADGES - earned_count} not earned yet",
        "tiers_earned": sum(c["tiers_done"] for c in cards),
        "tiers_total": TOTAL_TIERS,
        "xp": profile.badge_xp,
        "xp_text": f"{profile.badge_xp:,}",
        "rarest": rarest,
        "household_size": size,
        "pin_limit": pin_limit(info.level),
    }


def badge_detail(profile, key, viewer=None):
    """The detail popup's data for one badge: its tier ladder, the profile's
    progress and who else in the household has reached which tier. A hidden
    badge not earned yet answers masked however it is asked for (its token or
    its real key)."""
    key = resolve_key(key)
    badge = BADGE_BY_KEY.get(key)
    if badge is None:
        return None
    ensure_fresh_in_background(profile)
    counts, dates = cached_counts(profile)
    earned = _earned_by_badge(profile).get(key, {})
    holders = tier_holders()
    size = household_size()
    card = badge_card(badge, counts, earned, holders, size, dates=dates)
    count = counts.get(key, 0)
    ladder = []
    for tier, threshold in enumerate(badge.tiers, start=1):
        row = earned.get(tier)
        masked = card["masked"]
        ladder.append({
            "tier": tier,
            "name": "Hidden" if masked else tier_name(badge, tier),
            "goal": "Hidden" if masked else goal_text(badge, tier),
            "xp": row.xp if row else tier_xp(tier, holders.get((key, tier), 0), size, badge),
            "base_xp": base_xp(tier, badge),
            "earned": row is not None or tier <= card["tiers_done"],
            "earned_at": row.earned_at if row else None,
            "current": tier == card["tiers_done"],
            "next": tier == card["tiers_done"] + 1,
            "progress": f"{count:,}",
            "locked": tier > card["tiers_done"],
        })
    members = []
    by_profile = defaultdict(int)
    if not card["masked"]:
        for pk, tier in ProfileBadgeTier.objects.filter(badge_key=key).values_list("profile_id", "tier"):
            by_profile[pk] = max(by_profile[pk], tier)
        for other in Profile.objects.filter(visible_q(viewer or profile, ""), pk__in=by_profile).order_by("display_name"):
            members.append({"profile": other, "tier": by_profile[other.pk],
                            "tier_name": tier_name(badge, by_profile[other.pk])})
        members.sort(key=lambda m: (-m["tier"], m["profile"].display_name.lower()))
    viewer_tiers = card["tiers_done"]
    ref = max(1, viewer_tiers)
    holding = sum(1 for tier in by_profile.values() if tier >= ref)
    next_xp = ladder[card["tiers_done"]]["xp"] if not card["complete"] else 0
    if card["complete"]:
        done_text = "All tiers" if badge.tier_count > 1 else "Earned"
        block = {"percent": 100, "headline": "100%", "sub": done_text, "side_title": "Complete",
                 "side_sub": f"{card['xp_earned']} XP earned", "fill": TEAL_FILL, "label": f"{done_text} earned"}
    else:
        to_go = card["to_go"]
        block = {
            "percent": card["percent"], "headline": f"{card['percent']}%",
            "sub": f"{card['count_text']} / {card['target_text']} {'' if badge.key == 'member' else badge.unit}".strip(),
            "side_title": f"Next: {card['next_name']}",
            "side_sub": f"{to_go:,} to go, +{next_xp} XP", "fill": TEAL_FILL,
            "label": f"{card['percent']}%: {count} of {card['target']} {badge.unit}",
        }
    if card["complete"]:
        to_go_line = "All tiers done" if badge.tier_count > 1 else ""
    elif card["masked"]:
        to_go_line = "Keep watching"
    elif badge.milestone:
        to_go_line = f"{card['to_go_text']} to {card['next_name']}"
    else:
        to_go_line = f"{card['to_go_text']} to tier {card['next_tier']}"
    return {
        "badge": badge,
        "card": card,
        "category": CATEGORY_BY_KEY[badge.category],
        "ladder": ladder,
        "count": count,
        "next_xp": next_xp,
        "block": block,
        "progress_line": "" if card["masked"] else f"{badge.description}: {card['count_text']}",
        "to_go_line": to_go_line,
        "progress_label": PROGRESS_LABELS.get(key, "You have {n:,} so far").format(n=count),
        "household_text": f"{holding} of {size} profile{'s' if size != 1 else ''} {'have' if holding != 1 else 'has'} tier {ref} or higher",
        "to_go": card["to_go"],
        "members": members,
        "household_size": size,
        "household_holding": len(by_profile),
        "viewer_tier": viewer_tiers,
    }


def pinned_cards(profile, limit=None):
    """The profile's pinned badges as cards (only ones it has earned)."""
    keys = [k for k in (profile.pinned_badges or []) if k in BADGE_BY_KEY]
    if not keys:
        return []
    earned = _earned_by_badge(profile)
    out = []
    for key in keys:
        tiers = earned.get(key)
        if not tiers:
            continue
        badge = BADGE_BY_KEY[key]
        card = badge_card(badge, {key: 0}, tiers, {}, 1)
        card["tier_label"] = tier_name(badge, card["tiers_done"]) if badge.milestone else f"Tier {card['tiers_done']}"
        out.append(card)
    return out[:limit] if limit else out


def latest_cards(profile, limit=7):
    """The profile's most recently earned badges as cards, newest first, each
    with "Tier N" and the day its latest tier came. Tiers with no known date
    (the first backfill) come after the dated ones."""
    earned = _earned_by_badge(profile)
    rows = []
    for key, tiers in earned.items():
        badge = BADGE_BY_KEY.get(key)
        if badge is None or not tiers:
            continue
        dates = [t.earned_at for t in tiers.values() if t.earned_at]
        card = badge_card(badge, {key: 0}, tiers, {}, 1)
        card["tier_label"] = tier_name(badge, card["tiers_done"]) if badge.milestone else f"Tier {card['tiers_done']}"
        card["latest_at"] = max(dates) if dates else None
        rows.append(card)
    epoch = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    rows.sort(key=lambda c: (c["latest_at"] is not None, c["latest_at"] or epoch), reverse=True)
    return rows[:limit]


def pin_badge(profile, key, pinned):
    """Pin or unpin an earned badge. Returns (ok, message). Badges pinned
    before a lower limit applied stay pinned; only new pins are refused."""
    if key not in BADGE_BY_KEY:
        return False, "Unknown badge."
    keys = [k for k in (profile.pinned_badges or []) if k in BADGE_BY_KEY]
    if not pinned:
        keys = [k for k in keys if k != key]
    else:
        if not ProfileBadgeTier.objects.filter(profile=profile, badge_key=key).exists():
            return False, "Earn a tier of this badge first."
        if key not in keys:
            if len(keys) >= pin_limit(level_info(profile.badge_xp).level):
                return False, "You have no pins left."
            keys.append(key)
    profile.pinned_badges = keys
    profile.save(update_fields=["pinned_badges"])
    return True, ""


def pending_unlocks(profile):
    """Tier unlocks and level-ups not yet shown, marking them shown. Returns
    ([tier rows], [level-up rows]); empty when the profile turned badge
    notifications off (they are still marked, so turning it on later doesn't
    replay old ones). A level-up from the old ten-level scale is never shown
    with the new medals: it is just marked."""
    tiers = list(ProfileBadgeTier.objects.filter(profile=profile, notified=False).order_by("earned_at", "id"))
    levels = list(ProfileLevelUp.objects.filter(profile=profile, shown=False).order_by("level"))
    if tiers:
        ProfileBadgeTier.objects.filter(pk__in=[t.pk for t in tiers]).update(notified=True)
    if levels:
        ProfileLevelUp.objects.filter(pk__in=[lv.pk for lv in levels]).update(shown=True)
    levels = [lv for lv in levels if lv.scale == LEVEL_SCALE]
    if not profile.badge_notifications:
        return [], []
    return tiers, levels


def popup_context(viewer, target):
    """The quick profile's badge section: the level, its progress block, the
    pinned badges and the count. Nothing for someone who keeps badges private
    (the viewer's own always shows)."""
    if not visible_to(viewer, target):
        return {"badges_shown": False}
    ensure_fresh_in_background(target)
    info = level_info(target.badge_xp)
    return {
        "badges_shown": True,
        "level": info,
        "level_block": level_block(info, LEVEL_FILL),
        "levels_total": MAX_LEVEL,
        "pinned": pinned_cards(target),
        "badges_earned": ProfileBadgeTier.objects.filter(profile=target).values("badge_key").distinct().count(),
        "badges_link": f"?profile={target.pk}" if viewer.pk != target.pk else "",
    }


def feed_items(limit=30, profile_id=None, since=None, until=None, viewer=None):
    """Activity-feed entries for tier unlocks and level-ups, for profiles that
    opted in (Settings → Badges: post to the feed) and share their activity.
    Silent first-rebuild tiers (earned_at NULL) never appear. profile_id /
    since / until narrow it in the query (the Activity page's member and day).
    A level-up keeps the rank name it had when it was reached. Who may see
    whose: visible_to (the viewer's own always show)."""
    items = []
    tiers = ProfileBadgeTier.objects.filter(
        visible_q(viewer),
        profile__badges_to_feed=True,
        earned_at__isnull=False,
    )
    levels = ProfileLevelUp.objects.filter(visible_q(viewer), profile__badges_to_feed=True)
    if profile_id is not None:
        tiers, levels = tiers.filter(profile_id=profile_id), levels.filter(profile_id=profile_id)
    if since is not None:
        tiers, levels = tiers.filter(earned_at__gte=since), levels.filter(reached_at__gte=since)
    if until is not None:
        tiers, levels = tiers.filter(earned_at__lt=until), levels.filter(reached_at__lt=until)
    tiers = tiers.select_related("profile").order_by("-earned_at")[:limit]
    for row in tiers:
        badge = BADGE_BY_KEY.get(row.badge_key)
        if badge is None:
            continue
        items.append(
            {
                "profile": row.profile,
                "timestamp": row.earned_at,
                "kind": "badge_tier",
                "badge_key": badge.key,
                "badge_name": badge.name,
                "tier": row.tier,
                "tier_name": tier_name(badge, row.tier),
                "previous_name": tier_name(badge, row.tier - 1) if badge.milestone and row.tier > 1 else "",
                "milestone": badge.milestone,
                "one_off": badge.one_off,
                "xp": row.xp,
            }
        )
    levels = levels.select_related("profile").order_by("-reached_at")[:limit]
    for row in levels:
        items.append(
            {
                "profile": row.profile,
                "timestamp": row.reached_at,
                "kind": "level_up",
                "level": row.level,
                "level_name": level_up_name(row),
                "old_scale": row.scale != LEVEL_SCALE,
            }
        )
    return items
