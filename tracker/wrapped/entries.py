"""Watch history for one profile and period, in the shape the Wrapped stats
(stats.py, year_stats.py) work on - the same fields api/routers/reports.py
serves to external callers, read directly from the database here."""

from datetime import datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# TMDB names the same country differently by endpoint (a film's production
# country vs a show's origin country); one name per country keeps the
# "countries" counts from splitting.
_COUNTRY_ALIASES = {
    "united states of america": "United States",
    "usa": "United States",
    "russian federation": "Russia",
    "korea, republic of": "South Korea",
    "republic of korea": "South Korea",
    "czech republic": "Czechia",
    "viet nam": "Vietnam",
    "türkiye": "Turkey",
    "united kingdom of great britain and northern ireland": "United Kingdom",
    "uk": "United Kingdom",
    "great britain": "United Kingdom",
    "korea, democratic people's republic of": "North Korea",
    "iran, islamic republic of": "Iran",
    "taiwan, province of china": "Taiwan",
    "hong kong sar china": "Hong Kong",
    "netherlands, kingdom of the": "Netherlands",
    "the netherlands": "Netherlands",
}


def normalize_country(name):
    if not name:
        return name
    return _COUNTRY_ALIASES.get(name.strip().lower(), name)


def split_countries(raw):
    """A title's stored country text ("United States, United States of
    America") as one name per country, in order, each once. Names that hold
    a comma themselves ("Korea, Republic of") are joined back first. The
    stored text is never changed."""
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    names, i = [], 0
    while i < len(parts):
        pair = f"{parts[i]}, {parts[i + 1]}" if i + 1 < len(parts) else None
        if pair and pair.lower() in _COUNTRY_ALIASES:
            names.append(_COUNTRY_ALIASES[pair.lower()])
            i += 2
        else:
            names.append(normalize_country(parts[i]))
            i += 1
    return list(dict.fromkeys(names))


class HistoryEntry:
    def __init__(self, title, type, genres, rating, watched_at, runtime_minutes,
                 country=None, studio=None, network=None, cast=None, directors=None, writers=None,
                 poster_url="", backdrop_url="", episode_label="", cast_genders=None, tmdb_id="", release_year=None, is_rewatch=False):
        self.title = title
        self.type = type
        self.genres = genres
        self.rating = rating
        self.watched_at = watched_at
        self.runtime_minutes = runtime_minutes
        # Year in Review only; the compact card never reads these.
        self.country = normalize_country(country)
        self.studio = studio
        self.network = network
        self.cast = cast or []
        self.directors = directors or []
        self.writers = writers or []
        # Artwork for the Year in Review page (the compact card has none).
        self.poster_url = poster_url or ""
        self.backdrop_url = backdrop_url or ""
        # "1x04" for an episode, "" for a movie.
        self.episode_label = episode_label
        self.cast_genders = cast_genders or {}
        self.tmdb_id = tmdb_id
        self.release_year = release_year
        self.is_rewatch = bool(is_rewatch)


def profile_tz(profile):
    """The profile's own timezone, UTC when blank or unknown."""
    try:
        return ZoneInfo(profile.timezone) if profile.timezone else ZoneInfo("UTC")
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def history_entries(profile, since, until):
    """Every watch in the half-open range [since, until) of dates, resolved
    in the profile's own timezone so a "January" recap doesn't clip the
    last hours of Jan 31 for someone west of UTC."""
    from tracker.models import WatchEvent

    tz = profile_tz(profile)
    since_dt = datetime.combine(since, time.min, tzinfo=tz)
    until_dt = datetime.combine(until, time.min, tzinfo=tz)
    events = (
        WatchEvent.objects.filter(profile=profile, watched_at__gte=since_dt, watched_at__lt=until_dt)
        .select_related("title", "episode", "title__fanart_cache")
        .prefetch_related("title__genres")
        .order_by("watched_at")
    )
    entries = []
    for event in events:
        title = event.title
        episode = event.episode
        # Per-entry runtime: the episode's own first, then the title's, else
        # 0 (a missing figure just doesn't add to the total).
        runtime = (episode.runtime_minutes if episode else None) or title.runtime_minutes or 0
        try:
            backdrop = title.fanart_cache.backdrop_url
        except Exception:  # no Fanart row for this title
            backdrop = ""
        entries.append(
            HistoryEntry(
                title=title.name, type=title.media_type, genres=[g.name for g in title.genres.all()],
                rating=event.user_rating, watched_at=event.watched_at.isoformat(), runtime_minutes=runtime,
                country=title.country or None, studio=title.studio or None, network=title.network or None,
                cast=title.cast, directors=title.directors, writers=title.writers,
                poster_url=title.poster_url, backdrop_url=backdrop,
                episode_label=f"{episode.season}x{episode.episode:02d}" if episode else "",
                cast_genders=title.cast_genders, tmdb_id=str((title.external_ids or {}).get("tmdb") or ""),
                release_year=title.year, is_rewatch=event.is_rewatch,
            )
        )
    return entries
