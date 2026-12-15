"""Letterboxd's import layout: a diary file (one row per film watch, with the
date, a star rating and the rewatch flag) and a watchlist file. Films only -
Letterboxd has no TV - and anime films are films. Rows are matched by
Letterboxd on imdbID or tmdbID, then title and year."""

from .common import Result, csv_safe, imdb_id, is_movie, local_date, profile_zone, tmdb_id

DIARY_HEADER = ["Title", "Year", "imdbID", "tmdbID", "WatchedDate", "Rating", "Rewatch", "Tags"]
WATCHLIST_HEADER = ["Title", "Year", "imdbID", "tmdbID"]


def stars(rating):
    """Spool's 1-10 as Letterboxd's 0.5-5 stars (7 -> 3.5, 8 -> 4)."""
    return f"{rating / 2:g}"


def build(data, writer, zone=None):
    zone = zone or profile_zone(data.profile)
    result = Result(writer)

    rows = []
    for event in data.events:
        title = event.title
        if event.episode_id is not None or not is_movie(title):
            continue
        rows.append(
            [
                csv_safe(title.name),
                title.year or "",
                imdb_id(title),
                tmdb_id(title),
                local_date(event.watched_at, zone),
                stars(event.user_rating) if event.user_rating else "",
                "true" if event.is_rewatch else "",
                "",
            ]
        )
        result.add("rewatches" if event.is_rewatch else "history")
        result.add("watch_dates")
    result.add("movie_ratings", len(data.movie_ratings))
    writer.csv("diary.csv", DIARY_HEADER, rows)

    watchlist = []
    for item in data.watchlist:
        title = item.title
        if not is_movie(title):
            continue
        watchlist.append([csv_safe(title.name), title.year or "", imdb_id(title), tmdb_id(title)])
    writer.csv("watchlist.csv", WATCHLIST_HEADER, watchlist)
    result.add("watchlist", len(watchlist))
    return result
