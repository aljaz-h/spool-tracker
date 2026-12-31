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
                 poster_url="", backdrop_url="", episode_label="", cast_genders=None, tmdb_id="", release_year=None, is_rewatch=False,
                 countries=None, studios=None, time_unknown=False, title_id=None, networks=None):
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
        # 0.219.0: every country and studio of the title (saved since 0.214.0;
        # older titles fall back to the one stored above), and whether the
        # time of day is known (a date-only import is not).
        self.countries = list(dict.fromkeys(normalize_country(c) for c in (countries or ([country] if country else [])) if c))
        self.studios = list(dict.fromkeys(s for s in (studios or ([studio] if studio else [])) if s))
        self.networks = list(dict.fromkeys(n for n in (networks or ([network] if network else [])) if n))
        self.time_unknown = bool(time_unknown)
        self.title_id = title_id


def profile_tz(profile):
    """The profile's own timezone; blank or unknown: the server's TIME_ZONE,
    as everywhere else in Spool (until 0.219.0 Wrapped fell back to UTC,
    so its days could differ from Stats' and the badges')."""
    from django.conf import settings

    for name in (profile.timezone, settings.TIME_ZONE, "UTC"):
        try:
            if name:
                return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return ZoneInfo("UTC")


def history_entries(profile, since, until):
    """Every watch in the half-open range [since, until) of dates, resolved
    in the profile's own timezone so a "January" recap doesn't clip the
    last hours of Jan 31 for someone west of UTC."""
    from tracker.models import WatchEvent

    tz = profile_tz(profile)
    since_dt = datetime.combine(since, time.min, tzinfo=tz)
    until_dt = datetime.combine(until, time.min, tzinfo=tz)
    from tracker.models import Title

    # 0.219.0: the plays as plain rows and every title once (with its genres
    # and backdrop). Loading the title with each play decoded its cast JSON
    # once per play: 0.8 s of an all-time page at 10k plays.
    rows = list(
        WatchEvent.objects.filter(profile=profile, watched_at__gte=since_dt, watched_at__lt=until_dt)
        .order_by("watched_at", "pk")
        .values_list(
            "title_id", "watched_at", "user_rating", "is_rewatch", "time_unknown",
            "episode__runtime_minutes", "episode__season", "episode__episode", "episode_id",
        )
    )
    titles = {
        t.pk: t
        for t in Title.objects.filter(pk__in={r[0] for r in rows})
        .select_related("fanart_cache")
        .prefetch_related("genres")
    }
    per_title = {}
    for pk, title in titles.items():
        try:
            backdrop = title.fanart_cache.backdrop_url
        except Exception:  # no Fanart row for this title
            backdrop = ""
        per_title[pk] = dict(
            title=title.name, type=title.media_type, genres=[g.name for g in title.genres.all()],
            country=title.country or None, studio=title.studio or None, network=title.network or None,
            cast=title.cast, directors=title.directors, writers=title.writers,
            poster_url=title.poster_url, backdrop_url=backdrop,
            cast_genders=title.cast_genders, tmdb_id=str((title.external_ids or {}).get("tmdb") or ""),
            release_year=title.year, countries=title.countries, studios=title.studios, title_id=pk,
        )
    entries = []
    for title_id, watched_at, rating, rewatch, unknown, ep_runtime, season, number, episode_id in rows:
        title = titles[title_id]
        # Per-entry runtime: the episode's own first, then the title's, else
        # 0 (a missing figure just doesn't add to the total).
        runtime = (ep_runtime if episode_id else None) or title.runtime_minutes or 0
        entries.append(
            HistoryEntry(
                rating=rating, watched_at=watched_at.isoformat(), runtime_minutes=runtime,
                episode_label=f"{season}x{number:02d}" if episode_id else "",
                is_rewatch=rewatch, time_unknown=unknown, **per_title[title_id],
            )
        )
    return entries
