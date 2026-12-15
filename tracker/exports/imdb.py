"""IMDb's own export layout: ratings.csv (rated films and series), watchlist.csv
and one CSV per list. IMDb's format has no watch dates and no unrated
watches, and its rows carry no season or episode, so only rated titles, the
Watchlist and lists go in. A title without an IMDb id cannot be named and is
skipped (and counted)."""

from tracker.models import Title

from .common import Result, csv_safe, imdb_id, is_movie, local_date, profile_zone

SHARED = ["Title", "URL", "Title Type", "IMDb Rating", "Runtime (mins)", "Year", "Genres", "Num Votes", "Release Date", "Directors"]
RATINGS_HEADER = ["Const", "Your Rating", "Date Rated"] + SHARED
LIST_HEADER = ["Position", "Const", "Created", "Modified", "Description"] + SHARED


def _genres_by_title(title_ids):
    names = {}
    through = Title.genres.through
    for title_id, name in through.objects.filter(title_id__in=title_ids).values_list("title_id", "genre__name").order_by("genre__name"):
        names.setdefault(title_id, []).append(name)
    return names


def _shared(title, genres):
    const = imdb_id(title)
    return [
        csv_safe(title.name),
        f"https://www.imdb.com/title/{const}/",
        "Movie" if is_movie(title) else "TV Series",
        "",  # IMDb Rating: not something Spool has
        title.runtime_minutes if is_movie(title) and title.runtime_minutes else "",
        title.year or "",
        csv_safe(", ".join(genres.get(title.id, []))),
        "",  # Num Votes
        "",  # Release Date
        csv_safe(", ".join(title.directors or [])),
    ]


def build(data, writer, zone=None):
    zone = zone or profile_zone(data.profile)
    result = Result(writer)
    title_ids = {t.id for t, _r, _e in data.movie_ratings.values()} | {t.id for t, _r, _e in data.show_ratings.values()}
    title_ids |= {i.title_id for i in data.watchlist}
    for _wl, items in data.lists:
        title_ids |= {i.title_id for i in items}
    genres = _genres_by_title(title_ids)
    series = {}

    rows = []
    for kind, ratings in (("movie_ratings", data.movie_ratings), ("show_ratings", data.show_ratings)):
        for title, rating, event in ratings.values():
            if not imdb_id(title):
                result.miss(kind)
                continue
            rows.append([imdb_id(title), rating, local_date(event.watched_at, zone)] + _shared(title, genres))
            result.add(kind)
            if not is_movie(title):
                series[title.id] = title
    writer.csv("ratings.csv", RATINGS_HEADER, rows)

    def list_rows(items, kind):
        out = []
        for position, item in enumerate(items, start=1):
            title = item.title
            if not imdb_id(title):
                result.miss(kind)
                continue
            added = local_date(item.added_at, zone) if item.added_at else ""
            out.append([position, imdb_id(title), added, added, ""] + _shared(title, genres))
            result.add(kind)
            if not is_movie(title):
                series[title.id] = title
        return out

    writer.csv("watchlist.csv", LIST_HEADER, list_rows(data.watchlist, "watchlist"))
    for wl, items in data.lists:
        writer.csv(writer.unique_csv_name(wl.name), LIST_HEADER, list_rows(items, "lists"))
    result.extra["lists"] = len(data.lists)
    result.add("tv_anime", len(series))
    return result
