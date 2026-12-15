"""The kinds of data an export can carry, in one place.

Everything here is defined once so the preview and the file cannot disagree:
KINDS names them, ProfileData counts what a profile has of each, COVERAGE
says what each format can carry, and summary() sets a build's per-kind
numbers against the totals."""

from tracker.models import SeasonRating, WatchEvent, WatchList

from .common import is_movie

KINDS = (
    ("history", "Watch history", "plays"),
    ("rewatches", "Rewatches", "rewatches"),
    ("watch_dates", "Watch dates", "dated plays"),
    ("movie_ratings", "Movie ratings", "ratings"),
    ("show_ratings", "Show ratings", "ratings"),
    ("season_ratings", "Season ratings", "ratings"),
    ("episode_ratings", "Episode ratings", "ratings"),
    ("watchlist", "Watchlist", "titles"),
    ("lists", "Lists", "items"),
    ("tv_anime", "TV and anime series", "series"),
)
KIND_LABELS = {key: label for key, label, _noun in KINDS}
KIND_NOUNS = {key: noun for key, _label, noun in KINDS}

FORMATS = ("trakt", "letterboxd", "imdb")
FORMAT_LABELS = {"trakt": "Trakt", "letterboxd": "Letterboxd", "imdb": "IMDb"}

_ONE_RATING = "Spool keeps one rating per show, on its latest watch, so there are no separate episode ratings"

# format -> kind -> (carries, why not / what is left out). "{left}" is the
# number of that kind the file does not hold. A kind that is carried in full
# has no reason to give.
COVERAGE = {
    "trakt": {
        "history": (True, "{left} plays of a whole show (no episode) cannot be written as Trakt plays"),
        "rewatches": (True, "{left} rewatches of a whole show (no episode) left out"),
        "watch_dates": (True, "{left} plays have no place in this format"),
        "movie_ratings": (True, ""),
        "show_ratings": (True, ""),
        "season_ratings": (True, ""),
        "episode_ratings": (False, _ONE_RATING),
        "watchlist": (True, ""),
        "lists": (True, ""),
        "tv_anime": (True, "{left} series only have whole-show watches (no episodes) and are not in the file"),
    },
    "letterboxd": {
        "history": (True, "Letterboxd has no TV: {left} episode plays left out"),
        "rewatches": (True, "Letterboxd has no TV: {left} episode rewatches left out"),
        "watch_dates": (True, "Letterboxd has no TV: {left} episode plays left out"),
        "movie_ratings": (True, ""),
        "show_ratings": (False, "Letterboxd is movies only"),
        "season_ratings": (False, "Letterboxd is movies only"),
        "episode_ratings": (False, "Letterboxd is movies only"),
        "watchlist": (True, "Letterboxd is movies only: {left} series left out"),
        "lists": (False, "Letterboxd's import has no lists"),
        "tv_anime": (False, "Letterboxd is movies only"),
    },
    "imdb": {
        "history": (False, "IMDb's format holds ratings and lists, not watch history"),
        "rewatches": (False, "IMDb's format has no plays"),
        "watch_dates": (False, "IMDb's format has none (only the date a rating was given)"),
        "movie_ratings": (True, ""),
        "show_ratings": (True, ""),
        "season_ratings": (False, "IMDb rows have no season number"),
        "episode_ratings": (False, "IMDb rows have no season or episode number"),
        "watchlist": (True, ""),
        "lists": (True, ""),
        "tv_anime": (True, "only the series in your ratings and lists, as IMDb holds no watch history"),
    },
}


class ProfileData:
    """One profile's data, read once: its plays, the ratings that follow from
    them, the Watchlist and the lists. Totals count each kind in the same
    terms the builders count what they write."""

    def __init__(self, profile):
        self.profile = profile
        self.events = list(
            WatchEvent.objects.filter(profile=profile).select_related("title", "episode").order_by("watched_at", "id")
        )
        self.season_ratings = list(SeasonRating.objects.filter(profile=profile).select_related("title"))
        self.watchlist = []
        self.lists = []
        wl_qs = WatchList.objects.filter(profile=profile).prefetch_related("items__title").order_by("-is_watchlist", "name", "id")
        for wl in wl_qs:
            items = sorted(wl.items.all(), key=lambda i: (i.position, i.id))
            if wl.is_watchlist:
                self.watchlist.extend(items)
            elif items:
                self.lists.append((wl, items))
        self._ratings()

    def _ratings(self):
        """A movie's rating and a show's rating are each the latest rated
        watch; a show's lives on an episode watch as often as not, so the
        other rated episode watches are not separate episode ratings."""
        self.movie_ratings = {}  # title id -> (title, rating, event)
        self.show_ratings = {}
        rated_episode_watches = 0
        for event in self.events:
            if not event.user_rating:
                continue
            target = self.movie_ratings if is_movie(event.title) else self.show_ratings
            target[event.title_id] = (event.title, event.user_rating, event)
            if event.episode_id is not None:
                rated_episode_watches += 1
        shows_rated_on_episodes = sum(
            1 for _t, _r, event in self.show_ratings.values() if event.episode_id is not None
        )
        self.folded_episode_ratings = max(0, rated_episode_watches - shows_rated_on_episodes)

    def series_titles(self):
        """Distinct TV and anime series anywhere in the data."""
        seen = {}
        for event in self.events:
            if not is_movie(event.title):
                seen[event.title_id] = event.title
        for item in self.watchlist:
            if not is_movie(item.title):
                seen[item.title_id] = item.title
        for _wl, items in self.lists:
            for item in items:
                if not is_movie(item.title):
                    seen[item.title_id] = item.title
        for title, _r, _e in self.show_ratings.values():
            seen[title.id] = title
        for rating in self.season_ratings:
            seen[rating.title_id] = rating.title
        return seen

    def totals(self):
        return {
            "history": sum(1 for e in self.events if not e.is_rewatch),
            "rewatches": sum(1 for e in self.events if e.is_rewatch),
            "watch_dates": len(self.events),
            "movie_ratings": len(self.movie_ratings),
            "show_ratings": len(self.show_ratings),
            "season_ratings": len(self.season_ratings),
            "episode_ratings": self.folded_episode_ratings,
            "watchlist": len(self.watchlist),
            "lists": sum(len(items) for _wl, items in self.lists),
            "tv_anime": len(self.series_titles()),
        }


def summary(fmt, totals, result):
    """The preview: each kind with data as exported, partly exported or left
    out (with why); kinds the profile has none of are not counted against
    the format."""
    items, done, counted = [], 0, 0
    for key, label, noun in KINDS:
        total = totals.get(key, 0)
        carries, reason = COVERAGE[fmt][key]
        exported = result.exported.get(key, 0) if carries else 0
        item = {"kind": key, "label": label, "total": total, "exported": exported, "reason": ""}
        if total == 0:
            item["status"] = "nothing"
            item["text"] = "nothing to export"
            items.append(item)
            continue
        counted += 1
        left = max(0, total - exported)
        missing = result.missing_ids.get(key, 0)
        if not carries:
            item["status"] = "no"
            item["text"] = f"{total:,} {noun} left out"
            item["reason"] = reason
        else:
            if key == "tv_anime" and fmt == "imdb" and exported:
                left = max(left, 1)  # always partial: only series that are in ratings or lists
            notes = []
            if left and reason:
                notes.append(reason.format(left=f"{left:,}"))
            if missing:
                notes.append(f"{missing:,} have no IMDb ID and are skipped")
            if exported == 0:
                item["status"] = "no"
                item["text"] = f"{total:,} {noun} left out"
                item["reason"] = "; ".join(notes) or "nothing could be written"
            elif left or missing:
                item["status"] = "partly"
                item["text"] = _count_text(key, noun, exported, result)
                item["reason"] = "; ".join(notes)
                done += 1
            else:
                item["status"] = "yes"
                item["text"] = _count_text(key, noun, exported, result)
                done += 1
        items.append(item)
    return {"items": items, "done": done, "counted": counted}


def _count_text(key, noun, exported, result):
    if key == "lists":
        lists = result.extra.get("lists", 0)
        return f"{lists:,} list{'s' if lists != 1 else ''}, {exported:,} {noun}"
    return f"{exported:,} {noun}"
