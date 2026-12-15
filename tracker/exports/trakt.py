"""Trakt's "Export now" ZIP, in the file names and shapes of a real export:
watched-history-N.json (250 plays a file), watched-movies-N.json,
watched-shows.json, ratings-*.json, lists-watchlist.json, lists-lists.json
and lists-list-<id>-<slug>.json. Account, social and collection files are
left out: they are not tracking data Spool has."""

from django.utils.text import slugify

from .common import Result, external, imdb_id, is_movie, tmdb_id, utc_iso

PART_SIZE = 250


def _ids(title):
    ids = {}
    trakt = external(title, "trakt")
    if trakt.isdigit():
        ids["trakt"] = int(trakt)
    imdb = imdb_id(title)
    if imdb:
        ids["imdb"] = imdb
    tmdb = tmdb_id(title)
    if tmdb:
        ids["tmdb"] = int(tmdb)
    tvdb = external(title, "tvdb")
    if tvdb.isdigit():
        ids["tvdb"] = int(tvdb)
    return ids


def _title_obj(title):
    return {"title": title.name, "year": title.year, "ids": _ids(title)}


def _item(title, **extra):
    """A movie or show entry, named for what it is as Trakt's files do."""
    return {**extra, ("movie" if is_movie(title) else "show"): _title_obj(title)}


def _parts(writer, stem, entries):
    for number, start in enumerate(range(0, len(entries), PART_SIZE), start=1):
        writer.json(f"{stem}-{number}.json", entries[start : start + PART_SIZE])


def build(data, writer, zone=None):
    result = Result(writer)
    series = {}

    # Plays, one entry each (a rewatch is its own entry), oldest first.
    history, play_id = [], 0
    for event in data.events:
        if event.episode_id is None and not is_movie(event.title):
            continue  # a whole-show watch has no episode to name
        play_id += 1
        entry = {"id": play_id, "watched_at": utc_iso(event.watched_at), "action": "watch"}
        if event.episode_id is None:
            entry.update({"type": "movie", "movie": _title_obj(event.title)})
        else:
            entry.update(
                {
                    "type": "episode",
                    "episode": {
                        "season": event.episode.season,
                        "number": event.episode.episode,
                        "title": event.episode.name,
                        "ids": {},
                    },
                    "show": _title_obj(event.title),
                }
            )
            series[event.title_id] = event.title
        history.append(entry)
        result.add("rewatches" if event.is_rewatch else "history")
        result.add("watch_dates")
    _parts(writer, "watched-history", history)

    # What is watched, in totals: movies by play count, shows by episode plays.
    movies, shows = {}, {}
    for event in data.events:
        if event.episode_id is None and not is_movie(event.title):
            continue
        bucket = movies if event.episode_id is None else shows
        row = bucket.setdefault(event.title_id, {"title": event.title, "plays": 0, "last": event.watched_at})
        row["plays"] += 1
        row["last"] = max(row["last"], event.watched_at)
    _parts(
        writer,
        "watched-movies",
        [
            {
                "plays": row["plays"],
                "last_watched_at": utc_iso(row["last"]),
                "last_updated_at": utc_iso(row["last"]),
                "movie": _title_obj(row["title"]),
            }
            for row in movies.values()
        ],
    )
    writer.json(
        "watched-shows.json",
        [
            {
                "plays": row["plays"],
                "last_watched_at": utc_iso(row["last"]),
                "last_updated_at": utc_iso(row["last"]),
                "reset_at": None,
                "show": _title_obj(row["title"]),
            }
            for row in shows.values()
        ],
    )

    # Ratings: a movie's and a show's are the latest rated watch; seasons
    # have their own. Trakt's episode ratings file is written empty.
    rated_movies, rated_shows = [], []
    for title, rating, event in data.movie_ratings.values():
        rated_movies.append({"rated_at": utc_iso(event.watched_at), "rating": rating, "type": "movie", "movie": _title_obj(title)})
        result.add("movie_ratings")
    for title, rating, event in data.show_ratings.values():
        rated_shows.append({"rated_at": utc_iso(event.watched_at), "rating": rating, "type": "show", "show": _title_obj(title)})
        result.add("show_ratings")
        series[title.id] = title
    rated_seasons = []
    for sr in data.season_ratings:
        rated_seasons.append(
            {
                "rated_at": utc_iso(sr.updated_at),
                "rating": sr.rating,
                "type": "season",
                "season": {"number": sr.season, "ids": {}},
                "show": _title_obj(sr.title),
            }
        )
        result.add("season_ratings")
        series[sr.title_id] = sr.title
    writer.json("ratings-movies.json", rated_movies)
    writer.json("ratings-shows.json", rated_shows)
    writer.json("ratings-seasons.json", rated_seasons)
    writer.json("ratings-episodes.json", [])

    # The Watchlist and every list.
    entry_id = 0

    def list_entries(items):
        nonlocal entry_id
        entries = []
        for rank, li in enumerate(items, start=1):
            entry_id += 1
            entries.append(
                {
                    "rank": rank,
                    "id": entry_id,
                    "listed_at": utc_iso(li.added_at),
                    "notes": None,
                    "type": "movie" if is_movie(li.title) else "show",
                    **_item(li.title),
                    "my_rating": None,
                }
            )
            if not is_movie(li.title):
                series[li.title_id] = li.title
        return entries

    watchlist = list_entries(data.watchlist)
    writer.json("lists-watchlist.json", watchlist)
    result.add("watchlist", len(watchlist))

    meta, taken_slugs = [], set()
    for wl, items in data.lists:
        slug = slugify(wl.name) or "list"
        base, number = slug, 2
        while slug in taken_slugs:
            slug, number = f"{base}-{number}", number + 1
        taken_slugs.add(slug)
        entries = list_entries(items)
        writer.json(f"lists-list-{wl.id}-{slug}.json", entries)
        meta.append(
            {
                "name": wl.name,
                "description": None,
                "privacy": "private",
                "type": "personal",
                "display_numbers": False,
                "allow_comments": True,
                "sort_by": "rank",
                "sort_how": "asc",
                "created_at": utc_iso(wl.created_at),
                "updated_at": utc_iso(wl.created_at),
                "item_count": len(entries),
                "ids": {"slug": slug},
            }
        )
        result.add("lists", len(entries))
    writer.json("lists-lists.json", meta)
    result.extra["lists"] = len(meta)

    result.add("tv_anime", len(series))
    return result

