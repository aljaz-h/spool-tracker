import calendar as calendar_stdlib
import csv
import functools
import hashlib
import json
from types import SimpleNamespace
import logging
import os
import random
import re
import secrets
import threading
import time
import uuid
import zipfile
import zoneinfo
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from functools import lru_cache
from io import StringIO
import itertools
from itertools import groupby
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

import django
import requests
from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout, update_session_auth_hash
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core import signing
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Q, prefetch_related_objects
from django.db.models.functions import TruncDate
from django.http import FileResponse, Http404, HttpResponse, HttpResponseNotFound, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import requires_csrf_token
from django.template import loader as template_loader
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.cache import patch_vary_headers
from django.utils.formats import date_format
from django.views import View
from django.views.decorators.http import require_GET, require_POST
from itsdangerous import URLSafeTimedSerializer

from .formatting import episode_code
from .templatetags.tracker_extras import media_label, runtime_hm
from .redact import redact as redact_secrets
from . import live, undo_play
from . import (
    badges,
    completion,
    crypto,
    csv_import,
    ical,
    imdb_import,
    import_pipeline,
    list_stats,
    instance_config,
    letterboxd_import,
    list_alerts,
    notification_prefs,
    notifications,
    other_sources,
    planner,
    push,
    ratelimit,
    recommendations,
    rewatches,
    schedule_views,
    scheduling,
    selectors,
    show_progress,
    stats_page,
    sync_direction,
    tasks,
    tmdb_copies,
    wetrakr_pull,
    wetrakr_push,
    wetrakr_score,
    totp,
    tvtime_import,
    viewing,
)
from .integrations import anifiller, animelist, fanart, mdblist, myanimelist, nuvio, simkl, tenrai, tmdb, tmdb_account, trakt, wetrakr
from .watchlists import WATCHLIST_NAME, ensure_watchlist
from .models import (
    AVATAR_COLOR_CHOICES,
    ContentWarnings,
    ContentWarningTopicList,
    Genre,
    PROFILE_AVATAR_COLORS,
    avatar_tone,
    PROFILE_BIO_MAX_LENGTH,
    PROFILE_NAME_MAX_LENGTH,
    AdminAuditLogEntry,
    ApiToken,
    BackupDestination,
    DataLog,
    Episode,
    ExportJob,
    ExternalAccount,
    ExternalRating,
    IMPORTED_TITLES_LOG_CAP,
    ImportCandidate,
    ImportSession,
    InstanceConfig,
    MediaType,
    Notification,
    NuvioConnection,
    Profile,
    Recommendation,
    ReleaseSchedule,
    SchedulePlan,
    SeasonRating,
    ServiceAPIKey,
    Title,
    external_ids_q,
    PreviewFanartCache,
    PreviewRatingsCache,
    TitleFanartCache,
    TitleRatingsCache,
    WatchEvent,
    WatchList,
    WatchListItem,
    WatchProgress,
    attach_genres,
    attach_reports_metadata,
)

MOVIE_TV_TYPES = [MediaType.MOVIE, MediaType.TV]
HISTORY_PAGE_SIZE = 150  # rows per page for the most/least-watched title list - one row is already one tile there, no day-grouping involved
HISTORY_DATES_PER_PAGE = 10  # dates per page for the default day-grouped History view - see _paginate_history_by_day
LOGS_PAGE_SIZE = 20  # rows per page for Settings' Logs tab (flat view) - see selectors.combined_logs
LOGS_GROUPS_PER_PAGE = 10  # runs per page in the grouped view - see selectors.combined_log_groups
# Settings' Logs tab Provider filter - ExternalAccount.Provider covers
# trakt/simkl/nuvio (the connectable accounts); TMDB isn't one (just an
# API key) but backfill_posters/genres/completion tag their DataLog rows
# with it anyway (see views.MAINTENANCE_TASKS), so it needs to be a
# choice here too.
LOG_PROVIDER_CHOICES = list(ExternalAccount.Provider.choices) + [("tmdb", "TMDB")]
HISTORY_PERIODS = {"today", "yesterday", "7", "30", "365"}
# "most_watched"/"least_watched" switch History from its usual day-grouped
# listing to a title-grouped one, ordered by how many WatchEvents (plays -
# every logged episode counts on its own, same convention history_group_tile.html's
# own per-day ×N badge already uses, not the poster card's more conservative
# "full rewatch" figure) exist for each title within the current filters -
# see _history_context.
HISTORY_SORTS = {"new", "old", "most_watched", "least_watched"}
# History's "Show status" filter (SPL-60): shows set to one of these.
HISTORY_SHOW_STATUSES = {"on_hold", "dropped"}
DISCOVER_CATEGORIES = {"trending", "popular", "upcoming", "airing", "top_rated", "next_season"}
# Tiles per Movies/TV/Anime page: 8 columns x 5 rows at desktop width
# (0.213.0, was 7 x 5). Fewer columns just leave the last row short.
DISCOVER_PAGE_ITEMS = 40
# The phones' filter sheet button, "Show 214 movies" (0.217.0): one, many.
# Above this the phones' "Show N movies" says just "Show movies" (0.217.0).
DISCOVER_COUNT_MAX = 1000
DISCOVER_COUNT_NOUNS = {"movie": ("movie", "movies"), "tv": ("show", "shows"), "anime": ("anime", "anime")}
# The Discover grid's poster width for the browser's srcset choice (0.213.0,
# measured): 3 across on a phone; 150-180px from 640 to 1599px wide (4 to 8
# columns); about 11vw up to the page's widest (211px at 1920); 222px past
# that. 170px keeps a 2x laptop on the w342 file and a 1x one on w185.
DISCOVER_GRID_SIZES = "(max-width: 639px) calc((100vw - 5.5rem) / 3), (max-width: 1599px) 170px, (max-width: 1999px) 11vw, 222px"
# discover()'s normal raw-TMDB-page pool (tmdb.RESULTS_PAGE_SIZE) is sized
# for the common case. When the Display filter is hiding watched/watchlisted
# titles, a profile that's already watched most of what's popular can filter
# that normal pool down to a handful of tiles or fewer per page (reported
# live: pages with 6 items, sometimes 1) - tripling the pool specifically in
# that case makes a near-empty page far less likely without touching
# pagination's page-number math at all (still a plain, reversible multiple
# of tmdb.RESULTS_PAGE_SIZE, just a bigger one).
DISCOVER_HIDE_MODE_ITEMS = DISCOVER_PAGE_ITEMS * 2
# Movie-only, and deliberately not composable with the filter panel (see
# tmdb.collections()'s own docstring for why) - excluded from Anime's own
# category set in discover() below rather than living in DISCOVER_CATEGORIES
# itself, so it's still one shared "is this a valid category" set to check.
COLLECTIONS_CATEGORY = "collections"
# Turned off for now (not enough distinct collections surfaced yet to feel
# worth a permanent nav tab) without ripping out the feature - flip back to
# True to restore the tab and re-enable the category/detail routes. Every
# other piece (tmdb.collections()/get_collection_details(), the view
# branches, the templates, the tests) is untouched and ready to go.
COLLECTIONS_ENABLED = False
# ISO 639-1 codes TMDB's with_original_language accepts - not exhaustive,
# just the languages common enough in a movie/TV catalog to be worth a
# dedicated dropdown entry instead of making everyone type a code.
DISCOVER_LANGUAGES = [
    ("en", "English"), ("ja", "Japanese"), ("ko", "Korean"), ("zh", "Chinese"),
    ("es", "Spanish"), ("fr", "French"), ("de", "German"), ("it", "Italian"),
    ("pt", "Portuguese"), ("hi", "Hindi"), ("ru", "Russian"), ("tr", "Turkish"),
    ("ar", "Arabic"), ("th", "Thai"), ("sv", "Swedish"), ("da", "Danish"),
    ("no", "Norwegian"), ("fi", "Finnish"), ("pl", "Polish"), ("nl", "Dutch"),
    ("cs", "Czech"), ("el", "Greek"), ("he", "Hebrew"), ("id", "Indonesian"),
    ("vi", "Vietnamese"), ("uk", "Ukrainian"), ("ro", "Romanian"), ("hu", "Hungarian"),
]
# Settings → Preferences' Region select (Profile.preferred_region) - which
# TMDB watch_region scopes the provider catalog picker and the Availability
# filter. Same "curated list, not a live TMDB catalog fetch" convention as
# DISCOVER_LANGUAGES above - a manageable picker, not TMDB's full ~230-country
# /configuration/countries list. US first/default, matching AVAILABILITY_WATCH_REGION.
DISCOVER_REGIONS = [
    ("US", "United States"), ("GB", "United Kingdom"), ("CA", "Canada"), ("AU", "Australia"),
    ("IE", "Ireland"), ("NZ", "New Zealand"), ("DE", "Germany"), ("FR", "France"),
    ("ES", "Spain"), ("IT", "Italy"), ("NL", "Netherlands"), ("SE", "Sweden"),
    ("NO", "Norway"), ("DK", "Denmark"), ("FI", "Finland"), ("PL", "Poland"),
    ("BR", "Brazil"), ("MX", "Mexico"), ("JP", "Japan"), ("KR", "South Korea"),
    ("IN", "India"),
]
# tmdb.AVAILABILITY_CHOICES' keys, paired with their filter-panel labels.
def _discover_rating_set(request):
    """The rating filter counts only when the slider was moved off 0 to 10
    (the Filters form always sends both ends)."""
    rating_from, rating_to = request.GET.get("rating_from"), request.GET.get("rating_to")
    return (rating_from or "0") not in ("0", "0.0") or (rating_to or "10") not in ("10", "10.0")


def _discover_active_filter_names(context, request):
    """Mockup 27: the active Discover filters named in one line for the
    "No matches" state, in the same order as the chips above the grid."""
    names = [g["name"] if isinstance(g, dict) else g.name for g in context["genres"]
             if (g["id"] if isinstance(g, dict) else g.id) in context["selected_genres"]]
    names += [f"{d}s" for d, _ in context["decade_options"] if d in context["selected_decades"]]
    names += [label for key, label, *_ in context["runtime_buckets"] if key == context["selected_runtime_bucket"]]
    if _discover_rating_set(request):
        names.append(f"rated {request.GET.get('rating_from') or 0}–{request.GET.get('rating_to') or 10}")
    names += [name for code, name in context["languages"] if code == context["selected_language"]]
    names += [label for value, label in context["availability_choices"] if value == context["selected_availability"]]
    names += [p["name"] if isinstance(p, dict) else p.name for p in context["providers"]
              if (p["id"] if isinstance(p, dict) else p.id) in context["selected_providers"]]
    if context["selected_certification"]:
        names.append(f"rated {context['selected_certification']}")
    if context["selected_status"]:
        names.append(context["selected_status"])
    if context["selected_origin_country_name"]:
        names.append(f"from {context['selected_origin_country_name']}")
    return ", ".join(str(n) for n in names)


DISCOVER_AVAILABILITY_LABELS = [
    ("streaming", "Streaming now"),
    ("digital", "All digital releases"),
]
# The Filters panel's Runtime row - 4 single-select preset bands instead of
# a free dual-range slider (a runtime is one number, so "under 90 or over
# 150" doesn't need genre-style multi-select the way Year's decades do -
# see tmdb.discover_by_decades' own docstring for why Year is different).
# (key, label, runtime_from, runtime_to) - runtime_from/to feed straight
# into tmdb.discover()'s own existing with_runtime.gte/.lte params, so no
# changes needed there; only how the panel collects the two numbers
# changed. Bounds are non-overlapping (120min lands in the "2-2.5h" band,
# not "90-120min") so a title can only ever match exactly one.
DISCOVER_RUNTIME_BUCKETS = [
    ("under_90", "Under 90 min", None, 89),
    ("90_120", "90–120 min", 90, 120),
    ("120_150", "120–150 min", 121, 150),
    ("150_plus", "Over 150 min", 151, None),
    # Discover's "Under two hours" shelf (mockup 04) links here.
    ("under_120", "Under 2 hours", None, 119),
]

# Settings → Appearance's personal Timezone dropdown (Profile.timezone,
# activated per-request by middleware.ProfileTimezoneMiddleware). Sourced
# from the stdlib rather than a hand-maintained list - filtered to
# region/city zones only (excludes bare "UTC" and the fixed-offset
# "Etc/GMT+N" entries), which is what every other app's timezone picker
# shows.
PROFILE_TIMEZONES = sorted(
    tz for tz in zoneinfo.available_timezones() if "/" in tz and not tz.startswith("Etc/")
)


def _cache_only_click(view):
    """0.211.0: an instant click (marking one episode or movie, watch again, remove last, rating, lists)
    never waits for TMDB: it answers from TMDB's cache only and saves at once; whatever wasn't cached
    (an episode's name, the next episode's dates) is fetched afterwards (tasks.fill_title_after_click),
    and the page's blocks pick it up when they refresh. "On release date" may wait: it needs the date."""

    @functools.wraps(view)
    def inner(request, *args, **kwargs):
        if request.POST.get("when") == "release":
            return view(request, *args, **kwargs)
        with tmdb.cache_only() as misses:
            response = view(request, *args, **kwargs)
        title_pk = kwargs.get("pk") or live.title_from_post(request, kwargs)
        if misses and title_pk and getattr(response, "status_code", 500) < 400:
            _dispatch_sync_task_safely(tasks.fill_title_after_click, [int(title_pk), kwargs.get("season")], timeout=0.05)
        return response

    return inner


def timezone_city(tz):
    """The place a zone is named after, as people say it: "Ljubljana" for
    Europe/Ljubljana, "Buenos Aires (Argentina)" for
    America/Argentina/Buenos_Aires. The zone itself when it has no region."""
    parts = tz.split("/")
    if len(parts) < 2:
        return tz
    city = parts[-1].replace("_", " ")
    return f"{city} ({parts[1].replace('_', ' ')})" if len(parts) > 2 else city


def _timezone_groups():
    """[(region, [(zone, city), ...]), ...] for the Time zone menu (mockup 49:
    group headings, city names only), regions and cities in A to Z order."""
    groups = {}
    for tz in PROFILE_TIMEZONES:
        groups.setdefault(tz.split("/")[0], []).append((tz, timezone_city(tz)))
    return [(region, sorted(zones, key=lambda z: z[1].lower())) for region, zones in sorted(groups.items())]


PROFILE_TIMEZONE_GROUPS = _timezone_groups()


_SERVICE_WORKER_PATH = Path(__file__).resolve().parent / "templates" / "sw.js"


@lru_cache(maxsize=1)
def _service_worker_source():
    return _SERVICE_WORKER_PATH.read_bytes()


def service_worker(request):
    """Served at the true site root (/sw.js, see urls.py) rather than
    under /static/ - a service worker's default scope is its own URL's
    directory and below, so serving it from /static/ would only ever let
    it control requests under /static/, not the actual page navigations a
    PWA install needs. Not behind @login_required - the browser registers
    this before any login-gated page has necessarily loaded, and it has
    no user-specific content of its own (see templates/sw.js).

    Deliberately NOT render(request, "sw.js", ...) - that runs the full
    RequestContext context processor chain (active_profile alone costs a
    Profile lookup, an unread-notification count, a Profile.objects.count(),
    and an owner's version check) for a response with zero template tags
    in it. Confirmed live via django-silk: ~10 DB queries and 70-120ms on
    every single call - and the browser re-registers the worker on every
    full-page load, so this was comfortably the single most-hit endpoint
    in the whole app. _service_worker_source() reads the file once per
    worker process (lru_cache) and every request after that is pure
    in-memory - no template engine, no context processors, no queries.
    Trade-off: a local dev server needs restarting to pick up an edited
    sw.js, since this bypasses Django's auto-reloading template loader too
    - acceptable for a file that changes about as often as a reverse-proxy
    config does."""
    return HttpResponse(_service_worker_source(), content_type="application/javascript")


_OFFLINE_PAGE_PATH = Path(__file__).resolve().parent / "templates" / "offline.html"


@lru_cache(maxsize=1)
def _offline_page_source():
    return _OFFLINE_PAGE_PATH.read_bytes()


def offline_page(request):
    """The page sw.js shows when a page can't load for lack of a connection
    (mockup 29). Served as a plain file like service_worker above: no
    login, no context processors, nothing about any profile, so the copy
    the browser keeps holds no personal data."""
    return HttpResponse(_offline_page_source(), content_type="text/html; charset=utf-8")


@login_required
def dashboard(request):
    """Home (mockups 01 and 26). Nothing here waits on TMDB: the hero and the
    Continue watching row are built inside tmdb.cache_only() from local data
    plus whatever TMDB data is already cached, and if anything was missing
    the block reloads itself once from dashboard_top with the full data.
    Every other TMDB-backed tile loads on its own afterwards (lazy blocks).
    A profile with no history and nothing in progress gets the new-profile
    version (image 26)."""
    profile = Profile.objects.filter(user=request.user).first()
    context = {"profile": profile}
    if profile is not None:
        has_history = (
            WatchEvent.objects.filter(profile=profile).exists()
            or WatchProgress.objects.filter(profile=profile).exists()
        )
        context["is_new"] = not has_history
        context["schedule_enabled"] = SchedulePlan.objects.filter(profile=profile, enabled=True).exists()
        stats = selectors.quick_stats(profile)
        # Newest first, one row; the full list is on Lists. watchlist_count
        # keeps the header's true total.
        watchlist_qs = selectors.library_watchlist(profile, [MediaType.MOVIE, MediaType.TV, MediaType.ANIME])
        watchlist_count = watchlist_qs.count()
        watchlist_items = list(watchlist_qs[:12])
        # "Genre, Year" under each poster (mockup 01): one query for them all.
        prefetch_related_objects([getattr(i, "title", i) for i in watchlist_items], "genres")
        top = {}
        if has_history:
            with tmdb.cache_only() as misses:
                top = _dashboard_top_context(profile)
            top["top_pending"] = bool(misses)
        else:
            context["household_popular"] = selectors.household_popular(profile)
            context["household_popular_from"] = selectors.names_phrase(
                sorted({n for i in context["household_popular"] for n in i["name_list"]}, key=str.lower)
            )
            context["poster_stack"] = [
                i["title"] for i in context["household_popular"] if i["title"].poster_url
            ][:5]
        all_titles = (
            [item["title"] for item in top.get("continue_watching", [])]
            + [item.title for item in watchlist_items]
            + [i["title"] for i in context.get("household_popular", [])]
        )
        context.update(
            {
                **top,
                "watchlist_items": watchlist_items,
                "watchlist_count": watchlist_count,
                # The tile's See all opens the Watchlist itself (mockup 01 -> 10).
                "watchlist_pk": WatchList.objects.filter(profile=profile, is_watchlist=True).values_list("pk", flat=True).first(),
                "up_next": selectors.up_next(profile, limit=4),
                "stats": stats,
                "monthly_stats": selectors.monthly_stats(profile),
                "milestone": selectors.milestone_message(stats["streak"], stats["movies_this_year"]),
                "recommended_types": [
                    (MediaType.MOVIE, "Movies"),
                    (MediaType.TV, "TV"),
                    (MediaType.ANIME, "Anime"),
                ],
                "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")),
                "featured_lists": selectors.featured_lists(),
                "has_household": Profile.objects.exclude(pk=profile.pk).exists(),
                **_recommendations_context(profile),
                **selectors.poster_action_context(profile, all_titles),
            }
        )
    if context.get("hero"):
        context["page_has_hero"] = True
    return render(request, "tracker/dashboard.html", context)


def _dashboard_hero(profile, item):
    """The hero for the first Continue watching item: the show's (or movie's)
    wide artwork, what is next, the meta line, the overview and how far
    through the season you are. None when there is no wide artwork. Reads
    TMDB through whatever mode the caller set (cache-only on the first
    render)."""
    title = item["title"]
    is_movie = title.media_type == MediaType.MOVIE
    tmdb_id = (title.external_ids or {}).get("tmdb")
    details = None
    if tmdb_id:
        try:
            details = tmdb.get_full_details("movie" if is_movie else "tv", tmdb_id)
        except Exception:
            details = None
    details = details or {}
    try:
        fanart_backdrop = title.fanart_cache.backdrop_url
    except Exception:
        fanart_backdrop = ""
    art = fanart_backdrop or details.get("backdrop_url") or ""
    if not art:
        return None
    genres = [g.name for g in title.genres.all()][:2] or list(details.get("genres") or [])[:2]
    score = ""
    for r in title.ratings.all():
        if r.source == "tmdb":
            score = r.score
    if not score and details.get("vote_average"):
        score = f"{details['vote_average']:.1f}"
    # The transparent title logo the title page shows (Fanart.tv, filled in by
    # the title page and the daily sweep); the text title when there is none.
    # fanart_missing: never fetched (the title was never opened, only
    # watched or synced), so _dashboard_top_context queues the fetch.
    try:
        logo = title.fanart_cache.clearlogo_url or ""
        fanart_missing = False
    except Exception:
        logo = ""
        fanart_missing = bool(tmdb_id)
    hero = {
        "title": title, "item": item, "art": art, "logo": logo, "fanart_missing": fanart_missing,
        "overview": details.get("overview") or "",
        "score": score, "year": title.year, "genres": ", ".join(genres), "is_movie": is_movie,
    }
    season, number = item.get("season"), item.get("episode_number")
    if is_movie:
        hero["runtime"] = f"{title.runtime_minutes} min" if title.runtime_minutes else ""
    elif season:
        # 0.210.3: no amber line above the title; the next episode is its own
        # line above the progress bar ("S1E4 Final Selection  23 min"), and
        # the season and length leave the fact row.
        episode = Episode.objects.filter(title=title, season=season, episode=number).first()
        minutes = episode.runtime_minutes if episode and episode.runtime_minutes else None
        hero["next_ep"] = {"code": f"S{season}E{number}", "name": item.get("episode_name") or "", "minutes": minutes}
        season_data = None
        if tmdb_id:
            try:
                season_data = tmdb.get_season_details(tmdb_id, season)
            except Exception:
                season_data = None
        # TMDB's season (0.208.2: never the local Episode rows, which are not the whole season).
        total = len((season_data or {}).get("episodes") or [])
        watched = (
            WatchEvent.objects.filter(profile=profile, title=title, episode__season=season)
            .values("episode_id").distinct().count()
        )
        if total:
            hero["season_done"], hero["season_total"] = min(watched, total), total
            hero["season_percent"] = round(min(watched, total) / total * 100)
    return hero


DASHBOARD_HERO_SLIDES = 5  # 0.213.0: the hero turns through this many Continue watching items


def _queue_missing_fanart(title_ids):
    """Queue the Fanart.tv fetch (logo and artwork) for hero titles that never
    had one: the daily sweep only refreshes titles fetched before, and the
    title page is the only other place that starts a first fetch. Each
    title is queued at most once per 10 minutes (Home loads twice when its
    first render missed the TMDB cache), all from one background thread so
    the page waits 2 seconds at most however many there are."""
    from django.core.cache import cache

    due = [pk for pk in title_ids if cache.add(f"fanart-queued:{pk}", 1, 600)]
    if not due:
        return

    def _dispatch():
        for pk in due:
            try:
                tasks.fetch_fanart_images.apply_async(args=[pk], retry=False)
            except Exception:
                logging.getLogger(__name__).exception("Background dispatch of fetch_fanart_images failed")

    thread = threading.Thread(target=_dispatch, daemon=True)
    thread.start()
    thread.join(timeout=2.0)


def _dashboard_top_context(profile):
    """The hero plus the Continue watching row. Used by the Dashboard (inside
    tmdb.cache_only()) and by dashboard_top (full data).

    0.213.0: the hero turns through the first DASHBOARD_HERO_SLIDES items
    that have wide artwork (heroes), newest first; an item without art is
    skipped, not shown bare. Only the newest few are tried, so one show
    with no artwork can't make Home read the whole list. 0.221.0: the row
    has every item, newest first, the ones in the hero too: the hero turns,
    so an item left out of the row could not be seen once it moved on."""
    items = selectors.continue_watching(profile, limit=None)
    candidates = items[: DASHBOARD_HERO_SLIDES * 2]
    # Each slide reads its title's Fanart row, genres and ratings: one query
    # each for all the candidates, not three per slide.
    prefetch_related_objects([i["title"] for i in candidates], "fanart_cache", "genres", "ratings")
    heroes = []
    for item in candidates:
        built = _dashboard_hero(profile, item)
        if built:
            heroes.append(built)
            if len(heroes) == DASHBOARD_HERO_SLIDES:
                break
    _queue_missing_fanart([h["title"].pk for h in heroes if h["fanart_missing"]])
    hero = heroes[0] if heroes else None
    return {
        "continue_watching": items,
        "hero": hero,
        "heroes": heroes,
        "row_items": items,
    }


@login_required
def dashboard_top(request):
    """The Dashboard's hero and Continue watching row with full TMDB data:
    loaded once after the page when its first render missed the TMDB cache,
    and again after the hero's Mark watched."""
    profile = _dashboard_profile(request)
    context = _dashboard_top_context(profile)
    context.update(selectors.poster_action_context(profile, [i["title"] for i in context["continue_watching"]]))
    context["profile"] = profile
    return render(request, "tracker/partials/dashboard_top.html", context)


@login_required
def dashboard_trending(request):
    """Trending this week (movies and shows, TMDB, cached). Nothing when
    TMDB has nothing, so the tile goes away."""
    profile = _dashboard_profile(request)
    results = []
    try:
        movies = (tmdb.discover("movie", "trending") or {}).get("results") or []
        shows = (tmdb.discover("tv", "trending") or {}).get("results") or []
    except Exception:
        movies, shows = [], []
    for pair in itertools.zip_longest(movies[:6], shows[:6]):
        results.extend(r for r in pair if r)
    results = results[:12]
    context = {
        "items": _stamp_genre_names(results),
        "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")),
        **selectors.discover_action_context(profile, results),
    }
    return render(request, "tracker/partials/dashboard_trending.html", context)


@login_required
def discover_shelf(request, media_type):
    """The row under the Discover grid (mockups 04-06), loaded after the page.
    Movies: films under two hours that are already out, with their runtime
    (TMDB discover plus each film's cached details, fetched side by side;
    the shelf loads after the page, so they never hold it up). TV: the shows you are watching (local, TMDB cache only). Anime:
    the next anime episodes out (local release schedule). Nothing to show, or
    TMDB failing, renders nothing, so the tile goes away."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    profile = _dashboard_profile(request)
    context = {"media_type": media_type, "items": [], "progress_items": []}
    if media_type == "movie":
        try:
            # runtime_from leaves out films whose runtime TMDB doesn't know yet.
            results = (tmdb.discover("movie", "popular", runtime_from=40, runtime_to=119) or {}).get("results") or []
            genre_names = {g["id"]: g["name"] for g in tmdb.genres("movie") or []}
        except Exception:
            results, genre_names = [], {}
        candidates = [r for r in results if r.get("backdrop_url") or r.get("poster_url")][:8]
        details = {}
        if candidates:
            def _details(tmdb_id):
                try:
                    return tmdb.get_full_details("movie", tmdb_id)
                except Exception:
                    return None
            with ThreadPoolExecutor(max_workers=4) as pool:
                details = dict(zip([r["tmdb_id"] for r in candidates], pool.map(_details, [r["tmdb_id"] for r in candidates])))
        today = timezone.localdate()
        items = []
        for r in candidates:
            d = details.get(r["tmdb_id"]) or {}
            released = _parse_tmdb_date(d.get("release_date"))
            runtime = d.get("runtime")
            if not runtime or runtime >= 120 or released is None or released > today:
                continue
            genre = next((genre_names[g] for g in r.get("genre_ids") or [] if g in genre_names), "")
            items.append({
                "name": r["name"], "url": reverse("title_preview", args=["movie", r["tmdb_id"]]),
                "art": r.get("backdrop_url") or r.get("poster_url"),
                "sub": ", ".join(x for x in (genre, runtime_hm(runtime)) if x),
            })
        context["items"] = items[:4]
        context["heading"] = "Under two hours"
        context["see_all"] = reverse("movies", args=["popular"]) + "?runtime_bucket=under_120"
    elif media_type == "tv" and profile is not None:
        with tmdb.cache_only():
            items = selectors.continue_watching(profile, media_types=[MediaType.TV])
        context["progress_items"] = items[:4]
        context["heading"] = "Continue watching"
        context["see_all"] = reverse("dashboard")
        context.update(selectors.poster_action_context(profile, [i["title"] for i in items[:4]]))
    elif profile is not None:
        rows = [u for u in selectors.up_next(profile, limit=12) if u["title"].media_type == MediaType.ANIME][:4]
        fanart = {
            f.title_id: f.backdrop_url
            for f in TitleFanartCache.objects.filter(title__in=[u["title"] for u in rows]).exclude(backdrop_url="")
        }
        # "S3E8, The Ninth Gate" (mockup 06); the day it airs sits on the art.
        items = []
        for u in rows:
            episode = (u.get("episodes") or [None])[0]
            name = getattr(episode, "name", "") or ""
            sub = f'{u["short_caption"]}, {name}' if name and u.get("short_caption") else (
                f'{u["short_caption"]}, {date_format(u["day"], "D j")}' if u.get("day") and not name else u["caption"]
            )
            items.append({
                "name": u["title"].name, "url": reverse("title_detail", args=[u["title"].pk]),
                "art": fanart.get(u["title"].pk) or u["title"].poster_url, "sub": sub,
                "when": date_format(u["day"], "D j") if u.get("day") and name else "",
            })
        context["items"] = items
        context["heading"] = "Airing next"
        context["see_all"] = reverse("calendar")
    return render(request, "tracker/partials/discover_shelf.html", context)


@login_required
def dashboard_start_watching(request):
    """Start watching: watchlist titles worth starting now (TMDB trending or a
    recent release, see selectors.start_watching). Loaded after the page."""
    profile = _dashboard_profile(request)
    titles = selectors.start_watching(profile, [MediaType.MOVIE, MediaType.TV, MediaType.ANIME])
    prefetch_related_objects(list(titles), "genres")
    context = {"start_watching": titles, "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")),
               **selectors.poster_action_context(profile, titles)}
    return render(request, "tracker/partials/dashboard_start_watching.html", context)


DASHBOARD_RECOMMENDED_TITLES = {
    MediaType.MOVIE: "Recommended Movies", MediaType.TV: "Recommended TV", MediaType.ANIME: "Recommended Anime",
}
DASHBOARD_MEDIA_TYPES = [MediaType.MOVIE, MediaType.TV, MediaType.ANIME]


def _dashboard_profile(request):
    """The signed-in user's profile for one of the Dashboard's lazy blocks -
    the same "no profile, nothing to show" the Dashboard itself has."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    return profile


def _stamp_genre_names(results, api_key=None):
    """Puts genre_name (the first of its TMDB genres, by name) on TMDB-shaped
    results, for the home tiles' "Genre, Year" line under a poster. TMDB's
    genre lists are cached; on a failure the line shows the year alone."""
    names = {}
    for kind in ("movie", "tv"):
        try:
            names[kind] = {g["id"]: g["name"] for g in (tmdb.genres(kind, api_key=api_key) if api_key else tmdb.genres(kind)) or []}
        except Exception:
            names[kind] = {}
    for r in results:
        table = names["movie" if r.get("media_type") == "movie" else "tv"]
        r.setdefault("genre_name", next((table[g] for g in r.get("genre_ids") or [] if g in table), ""))
    return results


DASHBOARD_RECOMMENDED_TYPES = [(MediaType.MOVIE, "Movies"), (MediaType.TV, "TV"), (MediaType.ANIME, "Anime")]


@login_required
def dashboard_because(request):
    """The Dashboard's "Because you finished X" tile (mockup 01), loaded
    after the page: TMDB's recommendations for the title finished last,
    nothing already watched or dropped. Recommended for you (Movies / TV /
    Anime) instead when nothing was finished or nothing is left to offer."""
    profile = _dashboard_profile(request)
    because = selectors.because_you_finished(profile) if profile is not None else None
    if not because:
        return render(request, "tracker/partials/dashboard_recommended_tile.html",
                      {"recommended_types": DASHBOARD_RECOMMENDED_TYPES})
    results = _stamp_genre_names(because["results"])
    context = {
        "because": because,
        "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")),
        **selectors.discover_action_context(profile, results),
    }
    return render(request, "tracker/partials/dashboard_because.html", context)


@login_required
def dashboard_recommended(request, media_type):
    """One Recommended row, loaded after the Dashboard (its TMDB calls are the
    slowest thing on the page). Empty when there is nothing to recommend."""
    if media_type not in DASHBOARD_RECOMMENDED_TITLES:
        raise Http404
    profile = _dashboard_profile(request)
    row = selectors.recommended_for_you_batch(profile, [media_type])[media_type]
    if row and row.get("results"):
        # Never anything already watched, finished or dropped (0.208.0).
        row = {**row, "results": _stamp_genre_names(selectors.drop_seen(row["results"], selectors.seen_tmdb_keys(profile)))}
    context = {
        "row_title": DASHBOARD_RECOMMENDED_TITLES[media_type],
        "row": row,
        "bare": request.GET.get("bare") == "1",
        "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")),
        **selectors.discover_action_context(profile, row["results"] if row else []),
    }
    return render(request, "tracker/partials/dashboard_recommended_row.html", context)


@login_required
def dashboard_recently_watched(request):
    profile = _dashboard_profile(request)
    # Recently Watched uses watch_event_card.html (episode stills, no
    # watched-toggle/list-popover action bar), so it needs no action context.
    context = {"recently_watched": selectors.recently_watched(profile, DASHBOARD_MEDIA_TYPES)}
    return render(request, "tracker/partials/dashboard_recently_watched.html", context)


@login_required
def dashboard_on_this_day(request):
    profile = _dashboard_profile(request)
    return render(
        request, "tracker/partials/dashboard_on_this_day.html", {"on_this_day": selectors.on_this_day(profile)}
    )


@login_required
def dashboard_featured_lists(request):
    """Home's Featured lists tile, loaded when it comes into view (0.217.0:
    never on phones, where the tile is left out). Nothing when no list is
    featured, so the tile goes away."""
    _dashboard_profile(request)
    return render(
        request, "tracker/partials/dashboard_featured_lists.html", {"featured_lists": selectors.featured_lists()}
    )


@login_required
def dashboard_social_activity(request):
    profile = _dashboard_profile(request)
    return render(
        request, "tracker/partials/dashboard_social_activity.html",
        {"social_activity": selectors.social_activity(profile)},
    )


@login_required
def profile_popup(request, profile_id):
    viewer = Profile.objects.filter(user=request.user).first()
    if viewer is None:
        raise Http404
    target = get_object_or_404(Profile, pk=profile_id)
    context = selectors.profile_popup_context(viewer, target)
    context.update(badges.popup_context(viewer, target))
    return render(request, "tracker/partials/profile_popup.html", context)


def _discover_int_param(request, name):
    value = request.GET.get(name)
    return int(value) if value and value.lstrip("-").isdigit() else None


def _apply_display_modes(items, discover_watched, discover_list_membership, profile, watched_display, watchlisted_display):
    """Stamps each discover_tile.html item dict with a "display_mode" key
    ("show"/"dim"/"hide") per the Filters panel's Display toggle (a
    persisted Profile preference, not a GET param - see discover.html)
    - watched comes from discover_watched, watchlisted from
    membership in *the* auto-managed Watchlist specifically (not any
    custom list - same distinction completion.py's sync_watchlist_removal
    already makes via WatchList.is_watchlist). When a title matches both a
    watched and a watchlisted rule that disagree, hide wins over dim wins
    over show - either rule alone asking to hide/dim isn't something the
    other rule being milder should silently override."""
    if watched_display == "show" and watchlisted_display == "show":
        for item in items:
            item["display_mode"] = "show"
        return
    watchlist_id = (
        WatchList.objects.filter(profile=profile, is_watchlist=True).values_list("id", flat=True).first()
    )
    for item in items:
        key = f"{item['media_type']}:{item['tmdb_id']}"
        modes = []
        if discover_watched.get(key):
            modes.append(watched_display)
        if watchlist_id and watchlist_id in discover_list_membership.get(key, set()):
            modes.append(watchlisted_display)
        item["display_mode"] = "hide" if "hide" in modes else "dim" if "dim" in modes else "show"


def _collections_view(request):
    """Movies' "Collections" tab - movie franchises (John Wick, Indiana
    Jones, ...), movie-only and not composable with the filter panel/
    pagination the other categories share (see tmdb.collections()'s own
    docstring for why: there's nothing in TMDB's API to filter or
    paginate here, just a single best-effort derived list)."""
    profile = Profile.objects.filter(user=request.user).first()
    context = {
        "profile": profile,
        "page_title": "Movies",
        "is_anime": False,
        "library_url_name": "movies",
        "category": COLLECTIONS_CATEGORY,
        "is_collections": True,
        "media_type": "movie",
        "results": tmdb.collections(),
        "current_page": 1,
        "total_pages": 1,
        "my_lists": [],
    }
    context["category_tabs"] = _discover_category_tabs("movie", COLLECTIONS_CATEGORY)
    return render(request, "tracker/discover.html", context)


DISCOVER_PAGE_TITLES = {"movie": "Movies", "tv": "TV shows", "anime": "Anime"}
# The page's one-line description and its third tab differ per type.
DISCOVER_PAGE_BLURBS = {
    "movie": "Browse what is trending, popular, upcoming and top rated on TMDB.",
    "tv": "Browse what is trending, popular, airing today and top rated on TMDB.",
    "anime": "Browse what is trending, popular, airing now and top rated.",
}
DISCOVER_THIRD_TAB = {
    "movie": ("upcoming", "Upcoming"),
    "tv": ("airing", "Airing today"),
    "anime": ("airing", "This season"),
}


def _kit_genre_counts(title_ids):
    """[(name, count)] for the genres of these titles, the most common
    first, plus one genre none of them has (shown disabled, mockup 49)."""
    from django.db.models import Count

    rows = list(
        Genre.objects.filter(titles__pk__in=title_ids).annotate(n=Count("titles", distinct=True)).order_by("-n", "name").values_list("name", "n")[:5]
    )
    unused = Genre.objects.exclude(titles__pk__in=title_ids).order_by("name").values_list("name", flat=True).first()
    if unused:
        rows.append((unused, 0))
    return rows


@login_required
def ui_kit(request):
    """Every shared UI component on one page (templatetags/ui.py and the
    partials under templates/tracker/ui/): the reference a page is checked
    against. Everything a component shows about a title, an episode or a
    person comes from this profile's own library and household; a control
    shown in a given state (a pressed tile, a filled rating) is labelled as
    a state, not passed off as a fact."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    import datetime as _dt

    tz = selectors.profile_zoneinfo(profile)
    now = timezone.now()
    today = now.astimezone(tz).date()

    own_ids = set(WatchEvent.objects.filter(profile=profile).values_list("title_id", flat=True)[:500])
    own_ids |= set(WatchProgress.objects.filter(profile=profile).values_list("title_id", flat=True))
    titles = list(
        Title.objects.filter(pk__in=own_ids).exclude(poster_url="").select_related("fanart_cache").prefetch_related("genres", "ratings")[:12]
    )
    poster_ctx = selectors.poster_action_context(profile, titles[:7])

    progress = {
        p.title_id: p
        for p in WatchProgress.objects.filter(profile=profile).select_related("title__fanart_cache", "current_episode")
    }

    def art(title):
        cache = getattr(title, "fanart_cache", None)
        return (cache.backdrop_url if cache and cache.backdrop_url else "") or title.poster_url

    def first_with(status):
        return next((p.title for p in progress.values() if p.status == status and p.title.poster_url), None)

    show_status_examples = [
        {"status": "not_started", "text": "No badge. The card stays as it is.",
         "title": next((t for t in titles if t.media_type != "movie" and t.pk not in progress), None)},
        {"status": "watching", "text": "Turns on with the first episode you watch.", "title": first_with(WatchProgress.Status.WATCHING)},
        {"status": "completed", "text": "You have seen every episode that is out.", "title": first_with(WatchProgress.Status.COMPLETED)},
        {"status": "new_season", "text": "A completed show has a new season out. Starting it turns this back to Watching.", "title": None},
    ]

    continue_cards = []
    for p in [p for p in progress.values() if p.status == WatchProgress.Status.WATCHING][:2]:
        ep = p.current_episode
        line = f"S{ep.season}E{ep.episode}{', ' + ep.name if ep.name else ''}" if ep else ""
        percent = round(p.position_seconds * 100 / p.duration_seconds) if p.duration_seconds else None
        continue_cards.append({"title": p.title, "art_url": art(p.title), "line": line, "percent": percent})

    # Episode rows: the show in progress, a few episodes around where you are.
    episode_rows, episode_show = [], None
    show_progress_row = next(
        (p for p in progress.values() if p.title.media_type != "movie" and p.status == WatchProgress.Status.WATCHING), None
    ) or next((p for p in progress.values() if p.title.media_type != "movie"), None)
    if show_progress_row:
        episode_show = show_progress_row.title
        eps = list(Episode.objects.filter(title=episode_show).order_by("season", "episode"))
        watched = set(WatchEvent.objects.filter(profile=profile, title=episode_show, episode__isnull=False).values_list("episode_id", flat=True))
        airs = {
            r.episode_id: r.release_date
            for r in ReleaseSchedule.objects.filter(title=episode_show, episode__isnull=False)
        }
        watchers = {}
        for ev in WatchEvent.objects.filter(title=episode_show, episode__isnull=False).select_related("profile"):
            if ev.profile.pk == profile.pk or ev.profile.share_activity:
                watchers.setdefault(ev.episode_id, {})[ev.profile.pk] = ev.profile
        nxt = next((i for i, e in enumerate(eps) if e.pk not in watched), len(eps) - 1)
        shown = eps[max(0, nxt - 1):nxt + 2]
        # Stills and descriptions from TMDB's season data (cached; the same
        # call the show page's episode list makes). Skipped if it fails.
        season_eps = {}
        show_tmdb_id = (episode_show.external_ids or {}).get("tmdb")
        if show_tmdb_id:
            for season in sorted({e.season for e in shown}):
                try:
                    data = tmdb.get_season_details(show_tmdb_id, season)
                except Exception:
                    data = None
                for d in (data or {}).get("episodes") or []:
                    season_eps[(season, d.get("episode_number"))] = d
        for i, e in enumerate(shown, start=max(0, nxt - 1)):
            aired = airs.get(e.pk)
            tm = season_eps.get((e.season, e.episode), {})
            # TMDB's season data fills what the library doesn't keep: the air
            # date, the episode's own name and its score (all real, all cached).
            tm_date = None
            if not aired and tm.get("air_date"):
                try:
                    tm_date = _dt.date.fromisoformat(tm["air_date"])
                except ValueError:
                    tm_date = None
            later = (aired is not None and aired > now) or (tm_date is not None and tm_date > today)
            state = "done" if e.pk in watched else ("later" if later else ("next" if i == nxt else "open"))
            generic = not e.name or e.name.strip().lower() == f"episode {e.episode}"
            vote = tm.get("vote_average") or 0
            episode_rows.append({
                "number": e.episode, "name": (tm.get("name") if generic and tm.get("name") else e.name),
                "date": aired.astimezone(tz) if aired else tm_date,
                "sub": (f"Airs {(aired.astimezone(tz).date() if aired else tm_date):%b} {(aired.astimezone(tz).date() if aired else tm_date).day}"
                        if later else ""),
                "rating": f"{vote:.1f}" if vote else "",
                "runtime": e.runtime_minutes, "art_url": art(episode_show), "state": state,
                "still_url": tm.get("still_url"), "overview": "" if later else tm.get("overview", ""),
                "people": list(watchers.get(e.pk, {}).values())[:3],
            })
        if episode_rows and not any(r["still_url"] or r["overview"] for r in episode_rows):
            # No TMDB data here (no key, or offline): fill the rows with a
            # labelled sample so the layout can still be checked. /ui-kit/ only.
            for r in episode_rows:
                r["sample"] = True
                r["overview"] = (
                    "Sample description. On a real page this is the episode's short summary from "
                    "TMDB's season data, two lines at most."
                )

    scores_title = next((t for t in titles if t.ratings.all()), None)
    scores = [{"value": r.score, "source": r.get_source_display()} for r in scores_title.ratings.all()] if scores_title else []

    month_start = today.replace(day=1)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    counts = {}
    for r in ReleaseSchedule.objects.filter(release_date__gte=_dt.datetime.combine(month_start, _dt.time(), tzinfo=tz),
                                            release_date__lt=_dt.datetime.combine(next_month, _dt.time(), tzinfo=tz),
                                            title_id__in=own_ids):
        d = r.release_date.astimezone(tz).date()
        counts[d] = counts.get(d, 0) + 1
    picked = today + timedelta(days=3)
    cal = selectors.month_grid(today.year, today.month, today, counts, picked if picked.month == today.month else None)

    lists_by_title = set(WatchListItem.objects.filter(title__in=titles[:3]).values_list("title_id", flat=True))
    search_results = [
        {"title": t, "kind": t.get_media_type_display(), "url": reverse("title_detail", args=[t.pk]),
         "note": "Watched" if poster_ctx["watched_by_title"].get(t.pk) else ("On a list" if t.pk in lists_by_title else "")}
        for t in titles[:3]
    ]

    others = [p for p in Profile.objects.exclude(pk=profile.pk).order_by("pk")]
    guide = planner.household_guide(profile, [profile, *others])
    counts_nav = selectors.nav_counts(profile)

    return render(
        request,
        "tracker/ui_kit.html",
        {
            "kit_profile": profile,
            "kit_titles": titles,
            "poster_titles": titles[:7],
            **poster_ctx,
            "show_status_examples": show_status_examples,
            "continue_cards": continue_cards,
            "episode_rows": episode_rows,
            "episode_show": episode_show,
            "scores": scores,
            "sample_scores": [{"value": "8.4", "source": "TMDB"}, {"value": "8.7", "source": "IMDb"},
                              {"value": "94%", "source": "Rotten Tomatoes"}, {"value": "82", "source": "Metacritic"}],
            "scores_title": scores_title,
            "cal": cal,
            "search_results": search_results,
            "recommend_to": others[0] if others else None,
            "guide": guide,
            "nav": counts_nav,
            "toast_title": titles[0] if titles else None,
            "swatches": [
                ("Background", "#111112", "Page", "bg-page"), ("Surface", "#1b1b1d", "Cards, menus", "bg-surface"),
                ("Raised", "#28282b", "Buttons, hover", "bg-raised"), ("Track", "#3a3a3e", "Progress, borders", "bg-track"),
                ("Text", "#f1f1f2", "Text", "bg-ink"), ("Secondary", "#a0a1a6", "Metadata", "bg-ink-dim"),
                ("Accent", "#e8a63c", "Next up, main action", "bg-amber"), ("Completed", "#6fbf8b", "Watched, completed", "bg-watched"),
                ("Watching", "#8ec5f2", "Watching badge", "bg-watching"), ("Danger", "#ef8b80", "Remove, errors", "bg-danger"),
            ],
            "kit_icons": [
                "home", "clapperboard", "tv", "sparkles", "calendar-days", "history", "list-checks", "bar-chart-3", "users",
                "search", "bell", "settings", "plus", "check", "star", "play", "eye", "filter", "chevron-down",
                "chevron-left", "chevron-right", "x", "ellipsis", "clock", "flame", "sort", "layout-grid", "list",
                "trash-2", "pencil", "heart", "share",
            ],
            "sort_options": [
                {"value": "", "label": "Popularity", "icon": "flame"}, {"value": "newest", "label": "Newest", "icon": "calendar-days"},
                {"value": "rating", "label": "Rating", "icon": "star"}, {"value": "name", "label": "Name, A to Z", "icon": "sort"},
            ],
            "year_options": [{"value": str(today.year), "label": str(today.year)}, {"value": str(today.year - 1), "label": str(today.year - 1)}],
            # Mockup 49's dropdown section, from this profile's own data: the
            # list sort menu, the household, genres with how many of the
            # profile's titles have them, the time zone menu and two form
            # menus from Settings.
            "kit_list_sorts": [("manual", "Manual order"), ("added_new", "Date added"), ("added_old", "Oldest added"),
                               ("name", "Name, A to Z"), ("year", "Release year"), ("time_left", "Shortest to watch")],
            "kit_people": [profile, *others][:6],
            "kit_genres": _kit_genre_counts(own_ids),
            "timezone_groups": PROFILE_TIMEZONE_GROUPS,
            "server_time_zone": django_settings.TIME_ZONE,
            "server_time_zone_city": timezone_city(django_settings.TIME_ZONE),
            "landing_pages": [(v, "Home" if v == Profile.LandingPage.DASHBOARD else lbl) for v, lbl in Profile.LandingPage.choices],
            "languages": DISCOVER_LANGUAGES,
            "kit_list": WatchList.objects.filter(profile=profile).exclude(name="").order_by("pk").first(),
            # One medal per rank (its first level), and 100 to show three digits fit.
            "medal_levels": [{"level": i * badges.LEVELS_PER_RANK + 1, "name": n, "floor": f"{f:,}"}
                             for i, (n, f) in enumerate(badges.LEVELS)]
            + [{"level": badges.MAX_LEVEL, "name": badges.RANKS[-1], "floor": f"{badges.LEVEL_FLOORS[-1]:,}"}],
            "kit_badges": [
                {"key": c.key, "name": c.name, "cards": [
                    {"key": first.key, "category": c.key, "tiers_done": t, "masked": False}
                    for t in range(first.tier_count + 1)
                ]}
                for c in badges.CATEGORIES
                for first in [next(b for b in badges.BADGES if b.category == c.key)]
            ],
            "kit_hidden": {"key": "hidden-1", "category": "oneoffs", "tiers_done": 0, "masked": True},
            "tabs": [
                {"label": "Trending", "url": "#", "active": True}, {"label": "Popular", "url": "#"},
                {"label": "Top rated", "url": "#"},
            ],
            "ranges": [{"label": "Week", "url": "#", "active": True}, {"label": "3 days", "url": "#"}, {"label": "Day", "url": "#"}],
            "types": [
                {"label": "All", "url": "#"}, {"label": "Movies", "url": "#", "active": True},
                {"label": "TV", "url": "#"}, {"label": "Anime", "url": "#"},
            ],
            "select_options": [("new", "Newest first"), ("old", "Oldest first"), ("rated", "Highest rated")],
        },
    )


def _discover_category_tabs(media_type, category):
    """The Movies / TV shows / Anime pages' section tabs, for {% ui_tabs %}:
    Trending, Popular, the type's third tab, Top rated and (Movies and TV
    shows, when it is on) Collections."""
    url_name = "movies" if media_type == "movie" else media_type
    third_category, third_label = DISCOVER_THIRD_TAB[media_type]
    tabs = [("trending", "Trending"), ("popular", "Popular"), (third_category, third_label), ("top_rated", "Top rated")]
    if media_type == "anime":
        # Mockup 06: This season, next season ("Winter 2027"), Popular, Top rated; Trending stays first.
        tabs = [("trending", "Trending"), (third_category, third_label), ("next_season", tmdb.next_anime_season()[0]),
                ("popular", "Popular"), ("top_rated", "Top rated")]
    if media_type != "anime" and COLLECTIONS_ENABLED:
        tabs.append((COLLECTIONS_CATEGORY, "Collections"))
    return [
        {"label": label, "url": reverse(url_name, kwargs={"category": key}), "active": key == category}
        for key, label in tabs
    ]


# The Sort select: "" keeps the tab's own order (named per tab below).
DISCOVER_SORTS = {"rating": "Rating", "newest": "Newest", "name": "Name, A to Z"}
DISCOVER_DEFAULT_SORT_LABELS = {"top_rated": "Top rated", "upcoming": "Release date"}
DISCOVER_SORT_LABELS = {
    "trending": "Sorted by popularity", "popular": "Sorted by popularity", "airing": "Sorted by popularity",
    "upcoming": "Sorted by release date", "top_rated": "Sorted by rating", "next_season": "Sorted by popularity",
}


def _discover_hero(tmdb_media_type, is_anime, api_key):
    """The hero's rotating top ten titles (see tmdb.hero_titles): the most popular
    ones for the page's type, whatever filters are active - the hero is
    "what's trending", not a result of the filters. Kept for
    DISCOVER_HERO_TTL under _discover_hero_key so the next page load can
    render it inline (see discover)."""
    filters = {"genre_ids": [tmdb.ANIMATION_GENRE_ID], "origin_country": "JP"} if is_anime else {}
    items = tmdb.hero_titles(tmdb_media_type, api_key=api_key, **filters)
    if items:
        from django.core.cache import cache

        try:
            cache.set(_discover_hero_key(tmdb_media_type, is_anime), items, DISCOVER_HERO_TTL)
        except Exception:
            logging.getLogger(__name__).warning("Could not cache the Discover hero", exc_info=True)
    return items


# The Discover hero's last answer. Rendering it inline (instead of behind
# the ?_part=hero request) lets its first backdrop start with the page,
# preloaded from <head>, so a phone doesn't wait for the page, then htmx,
# then the part, before the largest image even starts. Only ever read from
# the cache: a page load never waits on TMDB for it.
DISCOVER_HERO_TTL = 30 * 60


def _discover_hero_key(tmdb_media_type, is_anime):
    return f"discover:hero:{tmdb_media_type}:{'anime' if is_anime else 'all'}"


def _cached_discover_hero(tmdb_media_type, is_anime):
    from django.core.cache import cache

    try:
        return cache.get(_discover_hero_key(tmdb_media_type, is_anime)) or []
    except Exception:
        logging.getLogger(__name__).warning("Could not read the cached Discover hero", exc_info=True)
        return []


@login_required
def discover(request, media_type, category):
    """Movies / TV / Anime pages - browsing what's trending/popular/
    upcoming/top-rated on TMDB, with a genre/year/runtime/rating filter
    panel. Replaced the old Watching/Watchlist/History tabs (moved to the
    Dashboard) once this page became a discovery surface instead of a
    library view. media_type is always exactly one of "movie"/"tv"/
    "anime" (fixed per URL - see urls.py), never user-supplied - Movies
    and TV used to be a single combined page with a client-side type
    toggle (?type=movie|tv), split into two real pages/nav entries since
    almost nobody actually wants both mixed in one feed."""
    is_anime = media_type == "anime"
    if category == COLLECTIONS_CATEGORY:
        if media_type != "movie" or not COLLECTIONS_ENABLED:
            raise Http404
        return _collections_view(request)
    if category not in DISCOVER_CATEGORIES or (category == "next_season" and not is_anime):
        raise Http404

    tmdb_media_type = "tv" if is_anime else media_type
    profile = Profile.objects.filter(user=request.user).first()

    # Unlike preferred_language below, a plain request.GET.get(key, default)
    # can't tell "genre/provider key absent" (first visit, apply the
    # profile's own preference) apart from "present but every chip
    # unchecked" (an explicit, deliberate clear) - getlist() returns []
    # either way. filters_submitted is a hidden marker always present
    # once the Filters form/Clear-all link has been used once, so it's
    # the actual signal for "has this profile's own default already been
    # superseded this visit" instead.
    filters_submitted = "filters_submitted" in request.GET
    if filters_submitted:
        genre_ids = [int(g) for g in request.GET.getlist("genre") if g.isdigit()]
        provider_ids = [int(p) for p in request.GET.getlist("provider") if p.isdigit()]
    else:
        genre_ids = list(profile.preferred_genre_ids) if profile else []
        provider_ids = list(profile.preferred_provider_ids) if profile else []
    if is_anime:
        genre_ids = list({*genre_ids, tmdb.ANIMATION_GENRE_ID})
    region = profile.preferred_region if profile else "US"
    # The provider catalog is cached for hours, so it is read first here: what is
    # picked is a service ("Paramount Plus"), and TMDB needs every plan's id behind it.
    api_key = instance_config.get_tmdb_api_key()
    providers = tmdb.watch_provider_catalog(tmdb_media_type, region=region, api_key=api_key)
    selected_providers = {p["id"] for p in providers if set(tmdb.provider_ids_of(p)) & set(provider_ids)}

    # request.GET.get's own default only kicks in when the key is missing
    # entirely - an explicit ?language= (including "" for "Any language",
    # deliberately chosen after landing here with a preferred_language
    # default already applied) always wins over the profile's preference.
    default_language = profile.preferred_language if profile else ""
    # Movies-only - TMDB's /discover/tv has no certification filter param
    # at all (see tmdb.MOVIE_CERTIFICATIONS), so a ?certification= carried
    # over from a Movies search is simply dropped rather than erroring
    # once the type toggle switches to TV.
    selected_certification = request.GET.get("certification", "") if tmdb_media_type == "movie" else ""
    if selected_certification not in tmdb.MOVIE_CERTIFICATIONS:
        selected_certification = ""
    # TV-only - the mirror image of certification above (see tmdb.TV_STATUSES).
    selected_status = request.GET.get("status", "") if tmdb_media_type == "tv" else ""
    if selected_status not in tmdb.TV_STATUSES:
        selected_status = ""
    selected_availability = request.GET.get("availability", "")
    if selected_availability not in tmdb.AVAILABILITY_CHOICES:
        selected_availability = ""
    selected_runtime_bucket = request.GET.get("runtime_bucket", "")
    runtime_from = runtime_to = None
    for bucket_key, _, bucket_from, bucket_to in DISCOVER_RUNTIME_BUCKETS:
        if bucket_key == selected_runtime_bucket:
            runtime_from, runtime_to = bucket_from, bucket_to
            break
    else:
        selected_runtime_bucket = ""
    decades = sorted({int(d) for d in request.GET.getlist("decade") if d.isdigit()})
    filters = {
        "genre_ids": genre_ids,
        "runtime_from": runtime_from,
        "runtime_to": runtime_to,
        "rating_from": _discover_int_param(request, "rating_from"),
        "rating_to": _discover_int_param(request, "rating_to"),
        "original_language": request.GET.get("language", default_language) or None,
        "certification": selected_certification or None,
        "status": selected_status or None,
        "availability": selected_availability or None,
        "watch_providers": tmdb.expand_provider_ids(provider_ids, providers) or None,
        "region": region,
    }
    selected_sort = request.GET.get("sort", "")
    if selected_sort not in DISCOVER_SORTS:
        selected_sort = ""
    filters["sort"] = selected_sort or None
    if is_anime:
        filters["origin_country"] = "JP"
    else:
        # Movies/TV only - Anime's own origin_country is a fixed part of
        # what makes that page "Anime" at all (above), not something a
        # url param should override. Powers title_detail's own "click a
        # country to see everything from there" chips (see
        # tmdb.get_full_details's countries_display) - a plain query
        # param, so it naturally doesn't persist once someone leaves this
        # page and comes back to a plain, unfiltered /movies//tv/ URL.
        origin_country_param = request.GET.get("origin_country", "").strip().upper()
        if origin_country_param:
            filters["origin_country"] = origin_country_param

    # "Display" preference - Show/Dim/Hide for titles already watched or on
    # the watchlist. A persisted per-profile rendering preference (Settings
    # → Preferences), not a TMDB query param or a shareable filter -
    # applied below after TMDB's own results come back.
    watched_display = profile.discover_watched_display if profile else Profile.DiscoverDisplay.SHOW
    watchlisted_display = profile.discover_watchlisted_display if profile else Profile.DiscoverDisplay.SHOW
    hide_active = "hide" in (watched_display, watchlisted_display)
    item_count = DISCOVER_HIDE_MODE_ITEMS if hide_active else DISCOVER_PAGE_ITEMS

    # TMDB refuses page requests beyond 500 regardless of total_pages.
    page_num = min(_discover_int_param(request, "page") or 1, 500)
    # The three TMDB calls below are independent of each other (discover's
    # own results, the genre catalog used to annotate them, the provider
    # catalog used only later in context) - run together instead of one
    # after another. api_key resolved once here, not by each of the three
    # worker threads independently - same reasoning as every other
    # parallel-TMDB-call site in this app.
    # The page itself (filters, tabs, heading) is answered straight away from cached
    # catalogs; the two slow, network-bound blocks - the hero and the results grid - are
    # separate requests to this same view (?_part=hero / ?_part=grid, same query string),
    # fetched by the page behind skeletons.
    active_filter_count = sum(
        1
        for active in (
            genre_ids, selected_providers, decades, selected_runtime_bucket,
            _discover_rating_set(request),
            filters["original_language"], selected_availability, selected_certification,
            selected_status, filters.get("origin_country") if not is_anime else None,
        )
        if active
    )
    part = request.GET.get("_part")
    if part not in ("hero", "grid", "count"):
        part = ""
    # The phones' Load more asks for the next page's grid alone (0.217.0).
    if not part and request.headers.get("X-Spool-Grid") == "1":
        part = "grid"
    if part == "count":
        # 0.217.0, phones: the filter sheet's "Show 214 movies", for the
        # filters as they are set in the sheet right now (one TMDB page,
        # cached like the grid's). The number only shows when it helps: not
        # without filters, not above 1,000, and not while Hide is on for
        # watched or watchlisted titles (TMDB doesn't know what was watched,
        # so its number would be too high); then it's just "Show movies".
        plural = DISCOVER_COUNT_NOUNS[media_type][1]
        # Anime always has the Animation genre: that one isn't a filter anyone set.
        if not active_filter_count - (1 if is_anime and set(genre_ids) == {tmdb.ANIMATION_GENRE_ID} else 0):
            return JsonResponse({"count": None, "label": f"Show {plural}"})
        found = tmdb.discover_by_decades(
            tmdb_media_type, category=category, page=1, decades=decades, item_count=20,
            api_key=api_key, air_days=7 if is_anime else 0, **filters,
        )
        total = found.get("total_results") or 0
        if not total:
            return JsonResponse({"count": 0, "label": f"No {plural} match"})
        if hide_active or total > DISCOVER_COUNT_MAX:
            return JsonResponse({"count": None, "label": f"Show {plural}"})
        noun = DISCOVER_COUNT_NOUNS[media_type][0 if total == 1 else 1]
        return JsonResponse({"count": total, "label": f"Show {total:,} {noun}"})
    # 0.217.0, phones: coming back to the page after opening a title loads
    # every page that was loaded before in one go (?upto=N, at most 10), so
    # the page can scroll back to the same place.
    upto = min(_discover_int_param(request, "upto") or 1, 10) if part == "grid" else 1
    if upto > 1 and page_num != 1:
        upto = 1
    genre_catalog = tmdb.genres(tmdb_media_type, api_key=api_key)
    hero_items = []
    page = {"results": [], "total_pages": 1}
    if part == "hero" and page_num == 1:
        hero_items = _discover_hero(tmdb_media_type, is_anime, api_key)
    elif not part and page_num == 1:
        # Copies, so the genre names added below never touch the cached list.
        hero_items = [dict(item) for item in _cached_discover_hero(tmdb_media_type, is_anime)]
    elif part == "grid":
        page = tmdb.discover_by_decades(
            tmdb_media_type, category=category, page=page_num, decades=decades, item_count=item_count * upto,
            api_key=api_key, air_days=7 if is_anime else 0, **filters,
        )
        if upto > 1:
            total = page.get("total_results") or 0
            page = {**page, "total_pages": -(-total // item_count) if total else 0}
            page_num = upto

    # Every result carries genre_ids, not names (see tmdb._normalize_result's
    # own comment) - resolved here against the same genre catalog the
    # filter panel already needs, capped at 2 per tile so the hover
    # overlay's "year • genres" line stays one line for a title with a
    # long genre list.
    genre_names_by_id = {g["id"]: g["name"] for g in genre_catalog}
    for item in page["results"]:
        item["genre_names"] = [
            genre_names_by_id[gid] for gid in item.get("genre_ids") or [] if gid in genre_names_by_id
        ][:2]

    query_without_page = request.GET.copy()
    query_without_page.pop("page", None)
    query_without_page.pop("_part", None)
    query_without_page.pop("upto", None)
    part_query = query_without_page.copy()
    if page_num > 1:
        part_query["page"] = str(page_num)

    def part_url(name):
        part_query["_part"] = name
        return f"{request.path}?{part_query.urlencode()}"

    # The origin_country filter banner's own "×" link - clears just that
    # one param (e.g. landed here from a title_detail country chip)
    # while keeping every other active filter untouched.
    query_without_origin_country = query_without_page.copy()
    query_without_origin_country.pop("origin_country", None)

    context = {
        "profile": profile,
        "page_title": DISCOVER_PAGE_TITLES[media_type],
        "page_blurb": DISCOVER_PAGE_BLURBS[media_type],
        "third_tab_category": DISCOVER_THIRD_TAB[media_type][0],
        "third_tab_label": DISCOVER_THIRD_TAB[media_type][1],
        "sort_label": DISCOVER_SORT_LABELS.get(category, "Sorted by popularity"),
        "type_key": media_type,
        "hero_items": hero_items,
        "hero_lazy": not part and page_num == 1 and not hero_items,
        "hero_url": part_url("hero"),
        "grid_lazy": not part,
        "grid_url": part_url("grid"),
        "count_noun": DISCOVER_COUNT_NOUNS[media_type][1],
        "grid_sizes": DISCOVER_GRID_SIZES,
        "is_anime": is_anime,
        "library_url_name": "movies" if media_type == "movie" else media_type,
        "category": category,
        "media_type": tmdb_media_type,
        "results": page["results"],
        "current_page": page_num,
        "total_pages": min(page["total_pages"], 500),
        "genres": genre_catalog,
        "selected_genres": set(genre_ids),
        "providers": providers,
        "selected_providers": selected_providers,
        "decade_options": tmdb.decades_through_now(),
        "selected_decades": set(decades),
        "runtime_buckets": DISCOVER_RUNTIME_BUCKETS,
        "selected_runtime_bucket": selected_runtime_bucket,
        "languages": DISCOVER_LANGUAGES,
        "selected_language": filters["original_language"] or "",
        # Anime's own forced "JP" (is_anime, above) is never surfaced
        # here - that one's a fixed part of what makes the page "Anime"
        # at all, not a removable filter someone landed on by clicking a
        # title_detail country chip, so it gets no dismissible banner.
        "selected_origin_country": filters.get("origin_country") if not is_anime else "",
        "selected_origin_country_name": (
            tmdb.country_name(filters["origin_country"]) if not is_anime and filters.get("origin_country") else ""
        ),
        "query_without_origin_country": query_without_origin_country.urlencode(),
        "certifications": tmdb.MOVIE_CERTIFICATIONS,
        "selected_certification": selected_certification,
        "tv_statuses": list(tmdb.TV_STATUSES),
        "selected_status": selected_status,
        "availability_choices": DISCOVER_AVAILABILITY_LABELS,
        "selected_availability": selected_availability,
        "selected_sort": selected_sort,
        "sort_options": [("", DISCOVER_DEFAULT_SORT_LABELS.get(category, "Popularity"))] + list(DISCOVER_SORTS.items()),
        "watched_display": watched_display,
        "watchlisted_display": watchlisted_display,
        "base_query": query_without_page.urlencode(),
        "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")) if profile else [],
        "collections_enabled": COLLECTIONS_ENABLED,
        "category_tabs": _discover_category_tabs(media_type, category),
    }
    for item in context["hero_items"]:
        item["genre_name"] = next((genre_names_by_id[g] for g in item.get("genre_ids") or [] if g in genre_names_by_id), "")
    # The hero's own watched and list buttons (0.213.0): the same batched
    # lookup as the grid's tiles, from the database only.
    context["hero_actions"] = (
        selectors.discover_action_context(profile, context["hero_items"]) if profile and context["hero_items"] else {}
    )
    # The Filters button's badge and the drawer's "N active": one per filter
    # that has a value (genres count once however many are picked).
    context["active_filter_count"] = active_filter_count
    context["rating_set"] = _discover_rating_set(request)
    context["active_filter_names"] = _discover_active_filter_names(context, request)
    if part == "hero":
        return render(request, "tracker/partials/discover_hero.html", context)
    if part == "grid":
        # Only this block needs the user's watched/list state for the tiles.
        if profile is not None:
            context.update(selectors.discover_action_context(profile, page["results"]))
            _apply_display_modes(
                page["results"], context["discover_watched"], context["discover_list_membership"],
                profile, watched_display, watchlisted_display,
            )
        return render(request, "tracker/partials/discover_grid.html", context)
    return render(request, "tracker/discover.html", context)


@login_required
def collection_detail(request, collection_id):
    """A single franchise's movies (John Wick 1-4, ...) - reached by
    clicking a tile on the Collections tab. Read-only against TMDB, same
    as title_preview; the movies within it are themselves ordinary
    discover_tile.html previews, so watching/listing one works exactly
    like it does everywhere else that renders that partial."""
    if not COLLECTIONS_ENABLED:
        raise Http404
    collection = tmdb.get_collection_details(collection_id)
    if collection is None:
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()
    context = {
        "profile": profile,
        "collection": collection,
        "results": collection["parts"],
        "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")) if profile else [],
    }
    if profile is not None:
        context.update(selectors.discover_action_context(profile, collection["parts"]))
    return render(request, "tracker/collection_detail.html", context)


SEARCH_LIBRARY_LIMIT = 24

# "all" plus every value Title.media_type/a normalized TMDB result's own
# category (see _search_result_category) can actually take - a bad/stale
# ?type= just falls back to "all" rather than raising or silently matching
# nothing.
SEARCH_TYPES = ("all", "movie", "tv", "anime", "episodes", "people")
SEARCH_SORTS = {"": "Best match", "newest": "Newest", "oldest": "Oldest", "rating": "Highest rated"}


def _search_result_category(result):
    """A normalized TMDB search result (tmdb.search()'s own shape) doesn't
    carry a MediaType-style category directly - "anime" isn't a real TMDB
    media_type, it's tv or movie with is_anime=True layered on top (see
    tmdb._normalize_result). Title.media_type already stores "anime" as
    its own value, so library results don't need this - only tmdb_results
    do."""
    return "anime" if result.get("is_anime") else result["media_type"]


@login_required
def search(request):
    """The topbar search box's results page - two sections: titles already
    in the library (rendered as ordinary poster_card.html cards, full
    watched/list-picker actions) and everything else TMDB has for the
    query that isn't tracked yet (rendered as discover_tile.html preview
    cards, same as Movies & TV/Anime's own discovery grid). Library
    matching normalises case, accents and punctuation and needs every
    query word (selectors.search_library); typo tolerance, spelling
    variants and year-qualified matching for the TMDB half live in
    tmdb.search itself, and both halves are ranked the same way. When a
    spelling correction produced the top TMDB hit the page says so and
    offers the typed text back (?autocorrect=0).
    ?type= (all/movie/tv/anime) filters both sections the same way."""
    profile = Profile.objects.filter(user=request.user).first()
    query = request.GET.get("q", "").strip()
    selected_type = request.GET.get("type", "all")
    if selected_type not in SEARCH_TYPES:
        selected_type = "all"
    library_results = []
    tmdb_results = []
    # ?autocorrect=0 is the "Search instead for ..." link - run exactly what
    # was typed, no spelling correction.
    autocorrect = request.GET.get("autocorrect") != "0"
    context = {
        "profile": profile,
        "query": query,
        "selected_type": selected_type,
        "autocorrect": autocorrect,
        "corrected_query": None,
        "library_results": library_results,
        "tmdb_results": tmdb_results,
        "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")) if profile else [],
        "search_tabs": [("all", "All"), ("movie", "Movies"), ("tv", "TV"), ("anime", "Anime"),
                        ("episodes", "Episodes"), ("people", "People")],
        "type_counts": {}, "sort": "", "sort_options": list(SEARCH_SORTS.items()),
        "episodes": [], "people": [], "best": None,
        # No TMDB key: only the library is searched; the empty tile says so.
        "tmdb_missing": not tmdb._api_key(),
    }
    if query:
        # The Episodes and People tabs show only their own tile.
        # Every tab's count comes from the unfiltered results (Q19: the
        # People tab used to show 0 for the others); the tab then filters.
        title_type = selected_type if selected_type in ("all", "movie", "tv", "anime") else None
        all_library = selectors.search_library(
            query, "all", limit=SEARCH_LIBRARY_LIMIT, variants=tmdb._query_variants(query)
        )
        library_results = [t for t in all_library if title_type == "all" or t.media_type == title_type] if title_type else []
        if profile is not None and library_results:
            context.update(selectors.poster_action_context(profile, library_results))
        tmdb_response = tmdb.search(query, autocorrect=autocorrect)
        raw_results = tmdb_response["results"]
        context["corrected_query"] = tmdb_response.get("corrected_query")
        # A title already in the library shouldn't also show up as a
        # "not tracked yet" TMDB preview card - same per-id
        # already-exists check title_preview itself does
        # (Title.objects.filter(external_ids__tmdb=str(tmdb_id),
        # external_ids__tmdb_kind=media_type) - the tmdb_kind half matters
        # here too, not just for title_preview's redirect: movie and tv
        # ids are separate TMDB namespaces, so without it a tv result
        # could get silently dropped from these results because an
        # unrelated movie happens to already be tracked under the same
        # numeric id). One query per result rather than a single __in
        # lookup deliberately - a JSONField key-transform's value
        # round-trips through SQLite's json_extract typed (a stored JSON
        # string like "42" comes back as the Python int 42, not "42"),
        # which silently breaks a str-vs-set-of-ids membership check
        # after the fact. Equality comparison against a str RHS, as used
        # here and everywhere else this pattern appears, doesn't hit that.
        all_tmdb = [
            r
            for r in raw_results
            if not Title.objects.filter(
                external_ids_q({"tmdb": str(r["tmdb_id"]), "tmdb_kind": r["media_type"]})
            ).exists()
        ]
        tmdb_results = [r for r in all_tmdb if selected_type == "all" or _search_result_category(r) == selected_type]
        context["library_results"] = library_results
        context["tmdb_results"] = tmdb_results
        context.update(_search_page_extras(
            request, profile, query, selected_type, library_results, tmdb_results, all_library, all_tmdb
        ))
    return render(request, "tracker/search.html", context)


def _search_page_extras(request, profile, query, selected_type, library_results, tmdb_results,
                        all_library=None, all_tmdb=None):
    """Mockup 16's additions to the results page: the sort, the Best match
    tile, matching episodes from the library, people (one TMDB person search
    per submit, cached; nothing on failure) and the per-type counts on the
    tabs. Only local data and cached TMDB data apart from the person search."""
    sort = request.GET.get("sort", "")
    if sort not in SEARCH_SORTS:
        sort = ""
    if sort:
        def year_of(x):
            return int(getattr(x, "year", None) or (x.get("year") if isinstance(x, dict) else 0) or 0)
        if sort in ("newest", "oldest"):
            library_results.sort(key=year_of, reverse=sort == "newest")
            tmdb_results.sort(key=year_of, reverse=sort == "newest")
        else:
            tmdb_results.sort(key=lambda r: r.get("vote_average") or 0, reverse=True)
    episodes = []
    if profile is not None and len(query) >= 2:
        mine = WatchEvent.objects.filter(profile=profile).values("title_id")
        matches = (
            Episode.objects.filter(name__icontains=query, title_id__in=mine)
            .select_related("title", "title__fanart_cache")
            .order_by("title__name", "season", "episode")[:4]
        )
        watched_ids = set(
            WatchEvent.objects.filter(profile=profile, episode__in=matches).values_list("episode_id", flat=True)
        )
        for ep in matches:
            fanart = getattr(ep.title, "fanart_cache", None)
            episodes.append({
                "episode": ep,
                "art": (fanart.backdrop_url if fanart else "") or ep.title.poster_url,
                "watched": ep.pk in watched_ids,
            })
    people = []
    if len(query) >= 2:
        if selected_type in ("all", "people"):
            people = tmdb.search_people(query)
        else:
            # Only the count is needed here: what an earlier search cached, no new request.
            with tmdb.cache_only():
                people = tmdb.search_people(query)
    all_library = library_results if all_library is None else all_library
    all_tmdb = tmdb_results if all_tmdb is None else all_tmdb
    counts = {"movie": 0, "tv": 0, "anime": 0}
    for t in all_library:
        counts[t.media_type] = counts.get(t.media_type, 0) + 1
    for r in all_tmdb:
        cat = _search_result_category(r)
        counts[cat] = counts.get(cat, 0) + 1
    counts["episodes"] = len(episodes)
    counts["people"] = len(people)
    counts["all"] = len(all_library) + len(all_tmdb) + len(episodes) + len(people)
    # Each tab shows only its own tiles; the counts above still cover them all.
    if selected_type not in ("all", "episodes"):
        episodes = []
    if selected_type not in ("all", "people"):
        people = []
    best = None
    if selected_type in ("all", "movie", "tv", "anime"):
        if library_results:
            title = library_results[0]
            details = {}
            tmdb_id = (title.external_ids or {}).get("tmdb")
            if tmdb_id:
                with tmdb.cache_only():
                    try:
                        details = tmdb.get_full_details("movie" if title.media_type == MediaType.MOVIE else "tv", tmdb_id) or {}
                    except Exception:
                        details = {}
            wp = (
                WatchProgress.objects.filter(profile=profile, title=title).select_related("current_episode").first()
                if profile else None
            )
            next_ep = wp.current_episode if wp and wp.status == WatchProgress.Status.WATCHING else None
            # "8 of 10" with a bar (mockup 16): episodes seen of the next episode's season.
            progress = None
            if next_ep is not None:
                season_total = show_progress.season_total(title, next_ep.season)
                if season_total:
                    seen = min(season_total, WatchEvent.objects.filter(
                        profile=profile, title=title, episode__season=next_ep.season
                    ).values("episode_id").distinct().count())
                    progress = {"seen": seen, "total": season_total, "pct": round(seen * 100 / season_total)}
            best = {
                "title": title, "name": title.name, "url": reverse("title_detail", args=[title.pk]),
                "poster": title.poster_url, "kind": title.media_type, "year": title.year,
                "genres": ", ".join(g.name for g in title.genres.all()[:2]) or ", ".join(list(details.get("genres") or [])[:2]),
                "overview": details.get("overview") or "",
                "score": f"{details['vote_average']:.1f}" if details.get("vote_average") else "",
                "next_episode": next_ep,
                "progress": progress,
            }
        elif tmdb_results:
            r = tmdb_results[0]
            kind = _search_result_category(r)
            best = {
                "title": None, "name": r["name"], "url": reverse("title_preview", args=[kind, r["tmdb_id"]]),
                "poster": r.get("poster_url"), "kind": kind, "year": r.get("year"), "genres": "",
                "overview": r.get("overview") or "",
                "score": f"{r['vote_average']:.1f}" if r.get("vote_average") else "", "next_episode": None,
            }
    return {
        "sort": sort, "sort_options": list(SEARCH_SORTS.items()), "episodes": episodes, "people": people,
        "type_counts": counts, "best": best,
    }


QUICK_SEARCH_TYPES = ("all", "movie", "tv", "anime", "people", "lists")


@login_required
def search_quick(request):
    """The search overlay's rows (partials/search_quick_results.html, mockup
    15), asked for while typing (debounced in the browser). The library and
    lists are local; TMDB titles come from tmdb.search (cached). People are
    never looked up per keystroke: the People tab offers the full search
    instead, where one person search runs on submit."""
    profile = Profile.objects.filter(user=request.user).first()
    query = request.GET.get("q", "").strip()
    selected = request.GET.get("type", "all")
    if selected not in QUICK_SEARCH_TYPES:
        selected = "all"
    context = {"query": query, "selected": selected, "library": [], "tmdb_rows": [], "lists": [],
               "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")) if profile else []}
    if len(query) < 2 or profile is None:
        return render(request, "tracker/partials/search_quick_results.html", context)
    media = selected if selected in ("movie", "tv", "anime") else "all"
    if selected in ("all", "movie", "tv", "anime"):
        titles = selectors.search_library(query, media, limit=5, variants=tmdb._query_variants(query))
        progress = {
            wp.title_id: wp
            for wp in WatchProgress.objects.filter(profile=profile, title__in=titles).select_related("current_episode")
        }
        watchlisted = set(
            WatchListItem.objects.filter(watchlist__profile=profile, watchlist__is_watchlist=True, title__in=titles)
            .values_list("title_id", flat=True)
        )
        watched = set(
            WatchEvent.objects.filter(profile=profile, title__in=titles).values_list("title_id", flat=True)
        )
        for t in titles:
            wp = progress.get(t.pk)
            bits = [media_label(t.media_type)] + ([str(t.year)] if t.year else [])
            state = ""
            nxt = None
            if wp and wp.status == WatchProgress.Status.WATCHING:
                # The Continue watching card's next episode, from cached TMDB data only.
                with tmdb.cache_only():
                    nxt = next(iter(selectors.continue_watching(profile, title_id=t.pk)), None)
            aside = runtime_hm(t.runtime_minutes) if t.media_type == MediaType.MOVIE and t.runtime_minutes else ""
            if nxt and nxt.get("season") and nxt.get("episode_number"):
                state = f"Up next: S{nxt['season']}E{nxt['episode_number']}"
                if nxt.get("episode_name"):
                    state += f", {nxt['episode_name']}"
                # "8 of 10" at the right (mockup 15): episodes seen of that season's.
                season_total = show_progress.season_total(t, nxt["season"])
                if season_total:
                    season_seen = (
                        WatchEvent.objects.filter(profile=profile, title=t, episode__season=nxt["season"])
                        .values("episode_id").distinct().count()
                    )
                    aside = f"{min(season_seen, season_total)} of {season_total}"
            elif wp and wp.status == WatchProgress.Status.WATCHING:
                state = "Watching"
            elif t.pk in watchlisted:
                state = "On your watchlist"
            elif t.pk in watched:
                state = "Watched"
            context["library"].append({
                "title": t, "sub": ", ".join(bits) + (f". {state}" if state else ""),
                "aside": aside, "aside_play": " of " in aside,
                "can_watch": t.media_type == MediaType.MOVIE or bool(wp),
            })
        try:
            raw = tmdb.search(query)["results"]
        except Exception:
            raw = []
        known = {(str((t.external_ids or {}).get("tmdb")), (t.external_ids or {}).get("tmdb_kind")) for t in titles}
        rows = []
        for r in raw:
            if (str(r["tmdb_id"]), r["media_type"]) in known:
                continue
            if media != "all" and _search_result_category(r) != media:
                continue
            if Title.objects.filter(external_ids_q({"tmdb": str(r["tmdb_id"]), "tmdb_kind": r["media_type"]})).exists():
                continue
            rows.append(r)
            if len(rows) >= 4:
                break
        context["tmdb_rows"] = rows
    if selected in ("all", "lists"):
        context["lists"] = list(
            WatchList.objects.filter(Q(profile=profile) | Q(is_shared=True), name__icontains=query)
            .annotate(item_count=Count("items"))
            .order_by("name")[:3]
        )
    return render(request, "tracker/partials/search_quick_results.html", context)


@login_required
@require_POST
@live.changes("watch", title_from=None)
def search_quick_watch(request, pk):
    """The overlay's W key on a library row: a movie gets a watch now; a show
    gets its next episode (the same one the Dashboard's Continue watching
    card offers) marked watched now. 400 when there is no next episode to
    pick, so the overlay can say to open the title instead."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    if title.media_type == MediaType.MOVIE:
        WatchEvent.objects.create(profile=profile, title=title, watched_at=timezone.now())
        rewatches.recompute_is_rewatch(profile, title, None)
        completion.sync_watchlist_removal(profile, title)
        recommendations.mark_title_watched(profile, title)
        return JsonResponse({"ok": True, "label": f"Marked {title.name} watched"})
    items = selectors.continue_watching(profile, title_id=title.pk)
    item = items[0] if items else None
    if not item or not item.get("season") or not item.get("episode_number"):
        return JsonResponse({"ok": False, "label": "Open the title to pick an episode"}, status=400)
    season, number = item["season"], item["episode_number"]
    episode, _ = Episode.objects.get_or_create(title=title, season=season, episode=number)
    WatchEvent.objects.create(profile=profile, title=title, episode=episode, watched_at=timezone.now())
    rewatches.recompute_is_rewatch(profile, title, episode)
    completion.sync_show_completion(profile, title, ensure_watching=True)
    completion.sync_watchlist_removal(profile, title)
    recommendations.mark_title_watched(profile, title)
    return JsonResponse({"ok": True, "label": f"Marked S{season}E{number} of {title.name} watched"})


def _title_display(title, details, fanart_images=None):
    """Unifies the tracked (real Title row, TMDB details optional) and
    preview (no Title row, TMDB details required) cases into one flat set
    of display values, computed here rather than via template-side
    `|default:` chains - those still evaluate their fallback argument even
    when unused, and Django's test client's stricter template rendering
    raises on any attribute access against a None title, unlike normal
    (production) rendering, which just silently swallows it.

    fanart_images: _fanart_context(title)'s own dict, or None for the
    preview path (no local Title row yet, so nothing to look up - see
    title_preview's own call site). display_backdrop_url prefers Fanart's
    backdrop (nicer, no logo baked in) over TMDB's own when one's
    cached, falling back to TMDB's exactly as before this existed."""
    fanart_images = fanart_images or {}
    return {
        "display_name": (details or {}).get("name") or (title.name if title else "Untitled"),
        "display_year": (details or {}).get("year") or (title.year if title else None),
        "display_poster_url": (details or {}).get("poster_url") or (title.poster_url if title else None),
        "display_backdrop_url": fanart_images.get("backdrop_url") or (details or {}).get("backdrop_url"),
        "display_clearlogo_url": fanart_images.get("clearlogo_url"),
    }



def _parse_tmdb_date(value):
    """TMDB dates are always plain "YYYY-MM-DD" (no time component) -
    date.fromisoformat parses that exact shape directly, no strptime
    format string needed. None for missing/malformed input (TMDB does
    sometimes omit dates for not-yet-scheduled releases)."""
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _tmdb_kind(media_type):
    """Maps a preview media_type ("movie"/"tv"/"anime") to the real TMDB
    API media type it should be queried as - TMDB itself has no "anime"
    catalog, MediaType.ANIME is Spool's own local classification layered
    on top of TMDB's "tv" (same split views.discover() already makes
    between is_anime and tmdb_media_type). Every title_preview* view
    accepts "anime" in its URL so a not-yet-tracked anime materializes as
    MediaType.ANIME (see _get_or_create_preview_title) instead of a plain
    MediaType.TV that the filler-badge/MAL-enrichment code never looks at
    - but every actual TMDB call still needs the real "tv" kind."""
    return "tv" if media_type == "anime" else media_type


def _release_date_for(media_type, tmdb_id):
    """The date to offer as "On release date" in the first-watch popover
    (see first_watch_menu_panel.html) - a movie's release_date, or a
    show's first_air_date when marking a whole show watched at the
    title level (title_mark_watched creates the same plain event for a
    show as for a movie - see its own docstring). None if there's no
    tmdb id or TMDB has nothing for it; the caller (_resolve_watched_at)
    falls back to "now" in that case rather than erroring, since the
    popover always offers this option regardless of whether a date
    actually turns out to be known (resolving it here, only once
    "release" is actually chosen, avoids a TMDB lookup on every
    never-watched poster card just to decide whether to show the
    option)."""
    if not tmdb_id:
        return None
    details = tmdb.get_full_details(media_type, tmdb_id)
    if not details:
        return None
    date_str = details.get("release_date") if media_type == "movie" else details.get("first_air_date")
    return _parse_tmdb_date(date_str)


def _resolve_watched_at(request, release_date_fn):
    """Turns the first-watch popover's chosen option (POST "when": "now"
    (default) / "release" / "custom") into an aware watched_at for a new
    WatchEvent. release_date_fn is called only for "release" (never for
    "now"/"custom") so a plain "watched now" click - the overwhelming
    majority - never costs a TMDB lookup; falls back to "now" if that
    still comes back None (unknown release date). "custom" reads an
    HTML datetime-local input ("YYYY-MM-DDTHH:MM", no timezone of its
    own - interpreted in the profile's own active timezone, same as
    every other date already shown to them) and also falls back to
    "now" on anything missing/malformed rather than erroring - this is
    a logging convenience, not critical data."""
    when = request.POST.get("when", "now")
    if when == "release":
        release_date = release_date_fn()
        if release_date is not None:
            return timezone.make_aware(timezone.datetime.combine(release_date, timezone.datetime.min.time()))
    elif when == "custom":
        try:
            naive = timezone.datetime.fromisoformat(request.POST.get("custom_datetime", ""))
            return timezone.make_aware(naive)
        except ValueError:
            pass
    return timezone.now()


def _episode_release_label(air_date_str):
    """Countdown pill for an episode browser tile with a still-upcoming
    air date - "Today"/"Tomorrow", "In N days" under two weeks out,
    "In N weeks" under ~40 days, else "In N months" (the crossover sits
    where round(days/30) first reaches 1, so "In 1 month" is reachable
    rather than jumping straight from weeks to "In 2 months"). None once
    the date has passed (today counts as aired, not upcoming) or TMDB
    hasn't scheduled the episode yet at all (no air_date), which the
    template's `{% if %}` already treats as "no pill", not an error."""
    air_date = _parse_tmdb_date(air_date_str)
    if air_date is None:
        return None
    delta_days = (air_date - timezone.localdate()).days
    if delta_days < 0:
        return None
    if delta_days == 0:
        return "Today"
    if delta_days == 1:
        return "Tomorrow"
    if delta_days < 14:
        return f"In {delta_days} days"
    if delta_days < 40:
        weeks = delta_days // 7
        return f"In {weeks} week{'s' if weeks != 1 else ''}"
    months = round(delta_days / 30)
    return f"In {months} month{'s' if months != 1 else ''}"


def _title_hero_eyebrow(details):
    """The release note at the end of a title page's fact row (0.210.3; it
    was an amber line above the heading), only from real TMDB dates: a
    show's next episode ("New episode Sun, Dec 27"), a movie that is not
    out yet ("Out Fri, Jan 16"), or a movie that came out in the last 90
    days with no digital release yet ("In cinemas now"). None otherwise,
    and it is left out."""
    if not details:
        return None
    today = timezone.localdate()
    if details.get("media_type") == "movie":
        released = _parse_tmdb_date(details.get("release_date"))
        if released is None:
            return None
        if released > today:
            return f"Out {date_format(released, 'D, M j')}"
        digital = details.get("digital_release_date")
        if (today - released).days <= 90 and (digital is None or digital > today):
            return "In cinemas now"
        return None
    nxt = details.get("next_episode_to_air") or {}
    airs = _parse_tmdb_date(nxt.get("air_date"))
    if airs and airs >= today and nxt.get("season_number") and nxt.get("episode_number"):
        return f"New episode {date_format(airs, 'D, M j')}"
    return None


def _title_next_episode(profile, title):
    """The episode a show's hero "Mark SxEy watched" button logs: the same
    next episode the Dashboard's Continue watching card offers
    (selectors.continue_watching, scoped to this title; the TMDB season
    data it reads is already cached by the page). A show not started yet
    offers its first episode (0.210.3, _first_episode). None for a movie, a
    dropped show, or one with nothing left that has aired."""
    if profile is None or title.media_type == MediaType.MOVIE:
        return None
    item = next(iter(selectors.continue_watching(profile, title_id=title.pk)), None)
    if item and item.get("season") and item.get("episode_number"):
        return {"season": item["season"], "episode": item["episode_number"]}
    started = (
        WatchEvent.objects.filter(profile=profile, title=title).exists()
        or WatchProgress.objects.filter(
            profile=profile, title=title,
            status__in=[WatchProgress.Status.COMPLETED, WatchProgress.Status.DROPPED, WatchProgress.Status.ON_HOLD],
        ).exists()
    )
    return None if started else _first_episode(title)


def _awaiting_release(is_movie, details, watch_count):
    """A movie that is not out yet and that you haven't watched (a watched
    one counts as watched): its main button is "Add to list" (0.210.3,
    mockup 52), with no Mark watched and no rating. Needs a TMDB release
    date in the future; without a date it counts as out."""
    if not is_movie or watch_count:
        return False
    released = _parse_tmdb_date((details or {}).get("release_date"))
    return bool(released and released > timezone.localdate())


def _first_episode(title):
    """S1E1, or the first episode of the lowest real season (not the
    specials' season 0) that has started airing, from TMDB's cached season
    list; without it, the lowest episode Spool knows of. None when nothing
    has aired yet."""
    tmdb_id = (title.external_ids or {}).get("tmdb")
    details = None
    if tmdb_id:
        try:
            details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id)
        except Exception:
            details = None
    # get_full_details: "seasons" is [(number, episode_count)] without the
    # specials, "season_air_dates" {number: "YYYY-MM-DD" or None} (missing
    # from a details dict cached before it existed: then a season with
    # episodes counts as started).
    seasons = (details or {}).get("seasons")
    if seasons:
        air_dates = (details or {}).get("season_air_dates")
        today = timezone.localdate()
        for number, count in sorted(s for s in seasons if isinstance(s, (tuple, list)) and len(s) == 2):
            if not number or number < 1 or not count:
                continue
            if air_dates is None:
                return {"season": number, "episode": 1}
            aired = _parse_tmdb_date(air_dates.get(number) or air_dates.get(str(number)))
            if aired and aired <= today:
                return {"season": number, "episode": 1}
        return None
    first = Episode.objects.filter(title=title, season__gte=1).order_by("season", "episode").first()
    return {"season": first.season, "episode": first.episode} if first else None


def _release_info(details):
    """Release-date summary for the detail hero's metadata row - a movie
    has one release_date, but a show doesn't reduce to a single date the
    way a movie does (seasons can drop all at once or air weekly over
    months), so this shows the first-to-last-aired span once a show has
    stopped airing, or just the first-aired date while it's still airing
    (status_badge already carries Ongoing/Ended/Cancelled/etc, so this
    only needs to add the dates, not repeat the status).

    Returns {"prefix": str or None, "date": str} - "prefix" is the
    emphasized lead-in word ("Released"/"Releases"/"Premieres", template
    gives it its own bolder styling), None when the date needs no lead-in
    (an aired/airing show's own date range already reads fine on its
    own). Returns None outright when there's nothing worth showing (e.g.
    a movie TMDB has no release_date for at all, or a show with no known
    dates at all - status_badge alone covers that case)."""
    if not details:
        return None
    if details.get("media_type") == "movie":
        release_date = _parse_tmdb_date(details.get("release_date"))
        if release_date is None:
            return None
        verb = "Releases" if release_date > timezone.localdate() else "Released"
        return {"prefix": verb, "date": release_date.strftime("%b %d, %Y")}

    first_aired = _parse_tmdb_date(details.get("first_air_date"))
    last_aired = _parse_tmdb_date(details.get("last_air_date"))
    if first_aired and last_aired and last_aired != first_aired:
        return {"prefix": None, "date": f"{first_aired.strftime('%b %d, %Y')} – {last_aired.strftime('%b %d, %Y')}"}
    if first_aired:
        return {"prefix": None, "date": first_aired.strftime("%b %d, %Y")}
    next_episode = details.get("next_episode_to_air") or {}
    premiere = _parse_tmdb_date(next_episode.get("air_date"))
    if premiere:
        return {"prefix": "Premieres", "date": premiere.strftime("%b %d, %Y")}
    return None


_STINGERS = {"duringcreditsstinger": "during", "aftercreditsstinger": "after"}


def _keywords_and_credits_note(keywords):
    """TMDB's keyword chips without its two bookkeeping tags,
    Duringcreditsstinger and Aftercreditsstinger, which become the Details
    tile's note instead: "A scene during the credits", "... after the
    credits", or both."""
    keywords = keywords or []
    found = {_STINGERS[k["name"].lower()] for k in keywords if (k.get("name") or "").lower() in _STINGERS}
    note = None
    if found == {"during", "after"}:
        note = "Scenes during and after the credits"
    elif found:
        note = f"A scene {found.pop()} the credits"
    return {
        "keywords": [k for k in keywords if (k.get("name") or "").lower() not in _STINGERS],
        "credits_note": note,
    }


def _release_rows(details):
    """The Where to watch tile's release rows for a movie (mockup 17): "In
    cinemas" from the US release date and "Streaming" from the US digital
    release date, each "Since <date>" once it has passed and "From <date>"
    before. A row is left out when TMDB has no date for it. [] for shows."""
    if not details or details.get("media_type") != "movie":
        return []
    today = timezone.localdate()
    rows = []
    digital = details.get("digital_release_date")
    for label, icon, day in (
        ("In cinemas", "film", _parse_tmdb_date(details.get("release_date"))),
        ("Streaming", "play", digital),
    ):
        if not day:
            continue
        if label == "In cinemas" and day <= today:
            # Only while it is really still in cinemas: the hero's own rule
            # (_title_hero_eyebrow), the last 90 days and not streaming yet.
            # Never "In cinemas since 2012".
            if (today - day).days > 90 or (digital is not None and digital <= today):
                continue
        rows.append({"label": label, "icon": icon, "date": day, "past": day <= today})
    return rows


def _air_day(details):
    """"Sundays": the weekday a show's next episode airs, for the Details tile.
    None for a movie or a show with nothing coming."""
    next_episode = (details or {}).get("next_episode_to_air") or {}
    day = _parse_tmdb_date(next_episode.get("air_date"))
    if not day or (details or {}).get("media_type") == "movie":
        return None
    return day.strftime("%A") + "s"


# Ratings without a number that certainly mean every age. Anything else
# without a number counts as "Other" rather than a guess.
_ALL_AGES_RATINGS = {"G", "U", "TP", "ATP", "AL", "L", "LIVRE", "BTL", "TOUS PUBLICS", "ALL", "ALLE"}
_AGE_NUMBER = re.compile(r"\d+")


def _age_group(rating):
    """The age a rating stands for: 12, 12+, 12A and K-12 are all 12; 0 and
    the certain all-ages ratings (G, U, TP, ATP...) are "all"; anything else
    without a number is "other"."""
    text = (rating or "").strip()
    found = _AGE_NUMBER.search(text)
    if found:
        age = int(found.group())
        return "all" if age == 0 else age
    return "all" if text.upper() in _ALL_AGES_RATINGS else "other"


def _age_summary(details, region=None):
    """The Age ratings tab's summary strip: the rating in the person's own
    region from Preferences ("Where you are", left out when that country has
    none), the rating in the movie's first production country ("Original"),
    and what most countries say, grouped by age - one bar per age with its
    amount, low to high, the biggest amber. None when TMDB has no ratings."""
    rows = (details or {}).get("age_ratings") or []
    if not rows:
        return None
    by_code = {r["code"]: r for r in rows}
    origin = next(
        (by_code[c["code"]] for c in (details.get("countries_display") or []) if c.get("code") in by_code),
        None,
    )
    counts = {}
    for r in rows:
        group = _age_group(r["rating"])
        counts[group] = counts.get(group, 0) + 1
    order = lambda group: (0, 0) if group == "all" else (2, 0) if group == "other" else (1, group)
    ages = sorted(counts, key=order)
    top = max(ages, key=lambda group: (counts[group], group == "all", -order(group)[1]))
    label = lambda group: "All" if group == "all" else "Other" if group == "other" else f"{group}+"
    total = len(rows)
    return {
        "here": by_code.get((region or "").upper()) if region else None,
        "origin": origin,
        "top": "All ages" if top == "all" else "Other ratings" if top == "other" else f"{top} and up",
        "top_pct": round(counts[top] * 100 / total),
        "bars": [
            {"label": label(group), "count": counts[group], "pct": counts[group] * 100 / total, "top": group == top}
            for group in ages
        ],
        "countries": total,
    }


def _season_rating_rows(profile, title, season_cards):
    """The rating popup's "By season" list: [{number, rating, stars}] - each
    season with this profile's own score for it (None until rated) and the
    5-star fill for the inline picker. Movies have no seasons."""
    if title.media_type == MediaType.MOVIE:
        return []
    rated = dict(SeasonRating.objects.filter(profile=profile, title=title).values_list("season", "rating"))
    return [
        {"number": card["number"], "rating": rated.get(card["number"]), "stars": _star_fill(rated.get(card["number"]))}
        for card in season_cards
    ]


def _star_fill(rating):
    """5 stars representing a 1-10 rating, 2 points each - each entry's
    "fill" (0/50/100) is precomputed here so the template just renders a
    clipped overlay instead of doing this arithmetic per star per request."""
    stars = []
    for i in range(1, 6):
        left, right = 2 * i - 1, 2 * i
        if not rating:
            fill = 0
        elif rating >= right:
            fill = 100
        elif rating >= left:
            fill = 50
        else:
            fill = 0
        stars.append({"left": left, "right": right, "fill": fill})
    return stars



def _anime_mal_context(title):
    """MAL score/Japanese title/studio/source-material for the detail
    hero - anime only, best-effort like every other tenrai.py lookup: no
    match or Tenrai unreachable just means these keys are absent, same
    "missing, not wrong" degrade as everywhere else Tenrai is used. The
    MAL score is persisted as a real ExternalRating row (not just context)
    so it renders via the existing pill_badges.html alongside IMDb/RT/
    Trakt, instead of a bespoke one-off badge."""
    if title.media_type != MediaType.ANIME:
        return {}
    mal_id = tenrai.resolve_mal_id(title)
    if mal_id is None:
        return {}
    details = tenrai.get_anime_details(mal_id)
    if not details:
        return {}
    if details.get("score") is not None and title.pk is not None:
        ExternalRating.objects.update_or_create(
            title=title, source=ExternalRating.Source.MAL, defaults={"score": str(details["score"])}
        )
    return {
        "mal_score": details.get("score"),
        "mal_title_japanese": details.get("title_japanese"),
        "mal_studios": details.get("studios") or [],
        "mal_source": details.get("source"),
    }


class _PreviewAnime:
    """Stands in for a Title when looking up an untracked anime's MyAnimeList
    data (tenrai.resolve_mal_id, _anime_mal_context, the filler overlay):
    just the few attributes those read, and save() does nothing - nothing is
    written for a title that has no local row. pk is None, which is how
    _anime_mal_context knows not to persist the MAL score."""

    pk = None
    media_type = MediaType.ANIME

    def __init__(self, name, year):
        self.name = name
        self.year = year
        self.external_ids = {}

    def save(self, **kwargs):
        pass


def _preview_anime_title(details, tmdb_id):
    """A _PreviewAnime for an untracked anime preview, with its MAL id
    resolved once (cached for a day, since there's no Title to remember it
    on). None when TMDB had no details."""
    if not details:
        return None
    from django.core.cache import cache

    stub = _PreviewAnime(details.get("name"), _safe_int_year(details.get("year")))
    key = f"preview_mal:{tmdb_id}"
    try:
        cached = cache.get(key)
    except Exception:
        cached = None
    if cached:
        stub.external_ids["mal"] = cached
        return stub
    mal_id = tenrai.resolve_mal_id(stub)
    if mal_id:
        try:
            cache.set(key, mal_id, 86400)
        except Exception:
            pass
    return stub


def _safe_int_year(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _preview_anime_context(media_type, details, tmdb_id):
    """The MAL extras (score, Japanese title, studio, source) for an
    untracked anime preview, plus the stub itself for the trailer and filler
    lookups. {} for movies/shows."""
    if media_type != "anime":
        return {}
    stub = _preview_anime_title(details, tmdb_id)
    if stub is None:
        return {}
    context = {"preview_anime_title": stub, **_anime_mal_context(stub)}
    if context.get("mal_score") is not None:
        # the same MAL pill a tracked anime shows (partials/pill_badges.html)
        context["preview_extra_ratings"] = [
            SimpleNamespace(source="mal", score=str(context["mal_score"]), get_source_display="MyAnimeList")
        ]
    return context


def _media_gallery_context(title, tmdb_media_type, tmdb_id, api_key=None, mal_title=None):
    """The detail hero's "Watch trailer" button plus the "Media" gallery
    section (trailer tile + backdrop stills) - shared by title_detail and
    title_preview, since a not-yet-tracked preview should offer exactly
    the same trailer/gallery a real title's page does. title is None on
    a preview page (no local row yet) - MAL trailer preference (anime
    only) needs a real Title to resolve a MAL id against
    (tenrai.resolve_mal_id caches it there), so a preview always falls
    through to TMDB's own trailer even for an anime preview; once
    materialized, a later visit to the real page picks up MAL's instead
    if it has one TMDB doesn't.

    trailer is None (not a disabled state) when nothing was found,
    anywhere TMDB and (for anime) MAL both come up empty - the button/
    tile are meant to just not exist then, per the feature's own
    contract. gallery_items always leads with the trailer (if any) as
    its own {"kind": "trailer"} tile, followed by every backdrop still
    as a {"kind": "image", "index"} tile - index is this item's own
    position within gallery_image_urls (trailer-less), which the
    lightbox's Alpine state indexes directly for Prev/Next rather than
    re-deriving it from the DOM at click time.

    get_backdrops has no dependency on the trailer resolution below it
    (MAL lookup + TMDB fallback, which itself can't be parallelized
    against its own steps - get_anime_details needs resolve_mal_id's own
    result first) - fired on a background thread up front instead of
    only after trailer resolution finishes, so the two overlap instead
    of running one after another. api_key resolved once here for the
    same InstanceConfig-concurrency reason title_detail's own comment
    explains; the MAL calls stay on the main thread since the worker
    pool here is deliberately network-only (resolve_mal_id can write a
    newly-resolved id back to the Title row - see this function's own
    docstring above - and that must never happen from a worker thread,
    same constraint title_detail's own batch observes).

    api_key: title_detail/title_preview already resolve one for their
    own parallel batch and pass it straight through here rather than
    this function resolving a second, redundant one - falls back to
    resolving its own only when a caller doesn't have one in scope."""
    if tmdb_id and api_key is None:
        api_key = instance_config.get_tmdb_api_key()
    with ThreadPoolExecutor(max_workers=1) as executor:
        backdrops_future = (
            executor.submit(tmdb.get_backdrops, tmdb_media_type, tmdb_id, api_key=api_key) if tmdb_id else None
        )

        trailer = None
        mal_title = title if (title is not None and title.media_type == MediaType.ANIME) else mal_title
        if mal_title is not None:
            mal_id = tenrai.resolve_mal_id(mal_title)
            if mal_id is not None:
                mal_details = tenrai.get_anime_details(mal_id)
                youtube_id = (mal_details or {}).get("trailer_youtube_id")
                if youtube_id:
                    trailer = {"key": youtube_id}
        if trailer is None and tmdb_id:
            trailer = tmdb.get_trailer(tmdb_media_type, tmdb_id, api_key=api_key)

        backdrops = backdrops_future.result() if backdrops_future is not None else []
    gallery_image_urls = [b["url"] for b in backdrops]
    gallery_items = []
    if trailer:
        # index=None (unused by the template - the trailer tile's own
        # onclick opens the trailer modal, not the lightbox) so every
        # gallery item always carries the same two keys regardless of
        # kind - thumbnail_url computed here rather than a template-side
        # `|default:` fallback chain, which would evaluate its fallback
        # argument (a plain image item has no "thumbnail_url" key) even
        # when unused, and Django's stricter test-client rendering raises
        # on that (see _title_display's own docstring for the same trap).
        gallery_items.append(
            {
                "kind": "trailer",
                "thumbnail_url": f"https://img.youtube.com/vi/{trailer['key']}/hqdefault.jpg",
                "index": None,
            }
        )
    gallery_items.extend(
        {"kind": "image", "thumbnail_url": b["thumbnail_url"], "index": i} for i, b in enumerate(backdrops)
    )
    return {
        "trailer": trailer,
        "trailer_videos_json": json.dumps(_trailer_videos(trailer, tmdb_media_type, tmdb_id, api_key)) if trailer else "[]",
        "gallery_items": gallery_items,
        "gallery_image_urls": gallery_image_urls,
    }


TRAILER_VIDEOS_MAX = 8


def _trailer_videos(trailer, tmdb_media_type, tmdb_id, api_key):
    """The trailer modal's playlist: the chosen trailer first, then TMDB's
    other YouTube videos (teasers, clips, ...) for the "More videos" row.
    A MAL-sourced anime trailer carries no TMDB list of its own, so TMDB's
    is fetched for the extras. [{"key", "name", "kind"}]."""
    extras = trailer.get("videos")
    if extras is None and tmdb_id:
        extras = (tmdb.get_trailer(tmdb_media_type, tmdb_id, api_key=api_key) or {}).get("videos")
    extras = extras or []
    main = next((v for v in extras if v["key"] == trailer["key"]), None)
    main = main or {"key": trailer["key"], "name": trailer.get("name") or "Trailer", "kind": "Trailer"}
    return [main] + [v for v in extras if v["key"] != main["key"]][: TRAILER_VIDEOS_MAX - 1]


# Known MDBList source -> (display label, vendored icon name in
# static/icons/, icon tint class, native scale). Deliberately an
# allowlist, not "every source MDBList returns" - MDBList's less
# mainstream sources (Letterboxd, RogerEbert, the separate Metacritic
# *user*-score variant) aren't wanted here, so any source not listed is
# silently skipped instead of showing with a generic fallback.
# Formatted via each provider's own native scale (not MDBList's separate
# normalized 0-100 "score") since a quick, at-a-glance "8.2/10" or "87%"
# reads better than a bare unlabeled number, and IMDb/Trakt are both
# 0-10 while Rotten Tomatoes/Metacritic are both 0-100 - two scales, not
# worth guessing wrong per-provider beyond that.
_MDBLIST_SOURCE_META = {
    "imdb": ("IMDb", "imdb", "text-imdb", "decimal_10"),
    # Mockups 07/17 call Rotten Tomatoes' critics score "Critics".
    "tomatoes": ("Critics", "rt", "text-rt", "percent"),
    "rottentomatoes": ("Critics", "rt", "text-rt", "percent"),
    "metacritic": ("Metacritic", "metacritic", "text-metacritic", "out_of_100"),
    "trakt": ("Trakt", "trakt", "text-trakt", "decimal_10"),
}
_MDBLIST_FORMATTERS = {
    "decimal_10": lambda v: (f"{v:.1f}", "/10"),
    "out_of_100": lambda v: (f"{round(v)}", "/100"),
    "percent": lambda v: (f"{round(v)}", "%"),
}


def _mdblist_pills(ratings):
    """Turns MDBList's raw per-source ratings list (see
    integrations/mdblist.py) into ready-to-render pills, one per allowed
    source, formatted on that provider's own native scale (see
    _MDBLIST_SOURCE_META)."""
    pills = []
    for r in ratings:
        meta = _MDBLIST_SOURCE_META.get(r.get("source") or "")
        value = r.get("value")
        if meta is None or value is None:
            continue
        label, icon, icon_class, fmt_key = meta
        display, unit = _MDBLIST_FORMATTERS[fmt_key](value)
        pills.append({"label": label, "icon": icon, "icon_class": icon_class, "display": display, "unit": unit})
    return pills


def _tmdb_pill(details):
    """The always-on TMDB rating pill - from Spool's own existing TMDB
    integration (details.vote_average, already fetched for every page
    render regardless of whether MDBList is configured at all), not from
    MDBList's own "tmdb" field - showing both would just be the same
    number twice."""
    if not details or details.get("vote_average") is None:
        return None
    return {
        "label": "TMDB", "icon": "tmdb", "icon_class": "text-tmdb",
        "display": f"{details['vote_average']:.1f}", "unit": "/10",
    }


def _collection_context(details):
    """The detail page's "Collection" row (Iron Man 2 -> Iron Man 1/2/3,
    Indiana Jones, ...) - movie-only, since TV has no franchise-grouping
    concept in TMDB's data at all (get_full_details' own collection_id is
    always None for a show). Includes the viewed movie itself alongside
    its siblings, so the row reads as "here's the whole trilogy" rather
    than omitting the one entry the user is already looking at. Only
    shown when the collection actually has more than one part - a
    "collection" of just the movie itself isn't worth a row."""
    collection_id = details.get("collection_id") if details else None
    if not collection_id:
        return {"collection_name": None, "collection_parts": []}
    collection = tmdb.get_collection_details(collection_id)
    if not collection or len(collection["parts"]) < 2:
        return {"collection_name": None, "collection_parts": []}
    # Each part's caption under its poster (mockup 17): the year, with
    # "this one" on the movie being viewed and "announced" for a part with
    # no release date yet. Copies, so the cached parts stay untouched.
    current = details.get("tmdb_id")
    parts = []
    for part in collection["parts"]:
        bits = [part["year"]] if part.get("year") else []
        if part.get("tmdb_id") == current:
            bits.append("this one")
        elif not part.get("year"):
            bits.append("announced")
        parts.append({**part, "collection_caption": ", ".join(bits)})
    return {"collection_name": collection["name"], "collection_parts": parts}


def _collection_watched_count(context):
    """How many of the collection's parts this profile has watched, for
    the row's "1 of 3 watched" note. Reads discover_action_context's own
    discover_watched map, so it costs no query."""
    watched = context.get("discover_watched") or {}
    return sum(1 for p in context.get("collection_parts") or [] if watched.get(f"{p['media_type']}:{p['tmdb_id']}"))


def _mdblist_ratings_context(title):
    """Supplementary IMDb/Rotten Tomatoes/Metacritic/etc pills for the
    detail hero (see partials/pill_badges.html) - lazily populated the
    first time this title is viewed, never fetched synchronously in this
    request (see tasks.fetch_mdblist_ratings's own docstring for why).
    Returns whatever's already cached (possibly stale, shown anyway) while
    any needed background refresh runs. No tmdb id means nothing to look
    up, so nothing is ever queued for a title that could never match.

    mdblist_pending is True only for "no TitleRatingsCache row exists at
    all yet" - the one case with nothing to show at all - and is what
    partials/title_rating_pills.html uses to decide whether to self-poll
    (see title_rating_pills_partial) until the queued fetch above lands,
    rather than making every visitor manually reload to see ratings that
    typically finish populating within a second or two."""
    if not title.external_ids.get("tmdb"):
        return {"mdblist_ratings": [], "mdblist_pending": False}
    cache = TitleRatingsCache.objects.filter(title=title).first()
    if cache is None:
        _dispatch_sync_task_safely(tasks.fetch_mdblist_ratings, [title.pk])
        return {"mdblist_ratings": [], "mdblist_pending": True}
    if cache.next_refresh_at is None or cache.next_refresh_at <= timezone.now():
        _dispatch_sync_task_safely(tasks.fetch_mdblist_ratings, [title.pk])
    return {"mdblist_ratings": _mdblist_pills(cache.ratings), "mdblist_pending": False}


def _preview_mdblist_context(tmdb_kind, tmdb_id):
    """_mdblist_ratings_context for an untracked preview page - the cache is
    PreviewRatingsCache (TMDB kind + id), same pending/poll contract."""
    cache = PreviewRatingsCache.objects.filter(tmdb_kind=tmdb_kind, tmdb_id=tmdb_id).first()
    if cache is None:
        _dispatch_sync_task_safely(tasks.fetch_preview_mdblist_ratings, [tmdb_kind, tmdb_id])
        return {"mdblist_ratings": [], "mdblist_pending": True}
    if cache.next_refresh_at is None or cache.next_refresh_at <= timezone.now():
        _dispatch_sync_task_safely(tasks.fetch_preview_mdblist_ratings, [tmdb_kind, tmdb_id])
    return {"mdblist_ratings": _mdblist_pills(cache.ratings), "mdblist_pending": False}


@login_required
def title_preview_rating_pills_partial(request, media_type, tmdb_id):
    """title_rating_pills_partial's counterpart for an untracked preview:
    read-only self-poll target until the queued MDBList fetch lands."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    tmdb_kind = _tmdb_kind(media_type)
    try:
        tries = int(request.GET.get("n", 0)) + 1
    except ValueError:
        tries = FANART_POLL_TRIES
    cache = PreviewRatingsCache.objects.filter(tmdb_kind=tmdb_kind, tmdb_id=tmdb_id).first()
    details = tmdb.get_full_details(tmdb_kind, tmdb_id)
    context = {
        "preview_media_type": media_type,
        "preview_tmdb_id": tmdb_id,
        "tmdb_pill": _tmdb_pill(details),
        "mdblist_ratings": _mdblist_pills(cache.ratings) if cache else [],
        "mdblist_pending": cache is None and tries < FANART_POLL_TRIES,
        "pills_tries": tries,
        **_preview_anime_context(media_type, details, tmdb_id),
    }
    return render(request, "tracker/partials/preview_rating_pills.html", context)


def _fanart_context(title):
    """Fanart.tv's transparent clearlogo/clearart/backdrop for the detail
    hero (see _title_display/title_detail.html) - lazily populated the
    first time this title is viewed, same shape/reasoning as
    _mdblist_ratings_context above (never fetched synchronously in this
    request - see tasks.fetch_fanart_images's own docstring). Returns
    whatever's already cached (possibly stale, shown anyway) while any
    needed background refresh runs; {} with nothing cached yet (first
    view, or no tmdb id to look up at all) - unlike MDBList's ratings
    pills, there's no self-polling partial for this, so no separate
    "pending" flag is needed: the logo/backdrop just quietly appears on
    a later page load once the background fetch lands."""
    if not title.external_ids.get("tmdb"):
        return {}
    cache = TitleFanartCache.objects.filter(title=title).first()
    if cache is None:
        _dispatch_sync_task_safely(tasks.fetch_fanart_images, [title.pk])
        return {"fanart_pending": True}
    if cache.next_refresh_at is None or cache.next_refresh_at <= timezone.now():
        _dispatch_sync_task_safely(tasks.fetch_fanart_images, [title.pk])
    return {
        "clearlogo_url": cache.clearlogo_url or None,
        "clearart_url": cache.clearart_url or None,
        "backdrop_url": cache.backdrop_url or None,
        "season_banners": cache.season_banners,
    }


FANART_POLL_TRIES = 10  # x 3s: how long the hero heading waits for a first-time logo fetch


@login_required
def title_hero_heading_partial(request, pk):
    """partials/title_hero_heading.html's self-poll target: re-renders the
    hero heading once the background Fanart fetch queued by the first view
    has landed, so the logo appears without a page reload. Read-only (never
    re-dispatches the fetch) and gives up after FANART_POLL_TRIES."""
    title = get_object_or_404(Title, pk=pk)
    try:
        tries = int(request.GET.get("n", 0)) + 1
    except ValueError:
        tries = FANART_POLL_TRIES
    cache = TitleFanartCache.objects.filter(title=title).first()
    pending = cache is None and bool(title.external_ids.get("tmdb")) and tries < FANART_POLL_TRIES
    fanart_images = {"clearlogo_url": cache.clearlogo_url or None} if cache else {}
    tmdb_id = title.external_ids.get("tmdb")
    details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id) if tmdb_id else None
    context = {
        "title": title,
        "page_media_type": title.media_type,
        "fanart_pending": pending,
        "fanart_tries": tries,
        **_title_display(title, details, fanart_images),
        **_anime_mal_context(title),
    }
    return render(request, "tracker/partials/title_hero_heading.html", context)


def _preview_fanart_context(tmdb_kind, tmdb_id):
    """_fanart_context for an untracked preview page (no Title row, so the
    cache is PreviewFanartCache, keyed by TMDB kind + id). Same shape: the
    cached images (stale ones are shown while a refresh is queued), or
    {"fanart_pending": True} on the very first view while the fetch runs."""
    cache = PreviewFanartCache.objects.filter(tmdb_kind=tmdb_kind, tmdb_id=tmdb_id).first()
    if cache is None:
        _dispatch_sync_task_safely(tasks.fetch_preview_fanart_images, [tmdb_kind, tmdb_id])
        return {"fanart_pending": True}
    if cache.next_refresh_at is None or cache.next_refresh_at <= timezone.now():
        _dispatch_sync_task_safely(tasks.fetch_preview_fanart_images, [tmdb_kind, tmdb_id])
    return {
        "clearlogo_url": cache.clearlogo_url or None,
        "clearart_url": cache.clearart_url or None,
        "backdrop_url": cache.backdrop_url or None,
        "season_banners": cache.season_banners,
    }


@login_required
def title_preview_hero_heading_partial(request, media_type, tmdb_id):
    """title_hero_heading_partial for an untracked preview page."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    tmdb_kind = _tmdb_kind(media_type)
    try:
        tries = int(request.GET.get("n", 0)) + 1
    except ValueError:
        tries = FANART_POLL_TRIES
    cache = PreviewFanartCache.objects.filter(tmdb_kind=tmdb_kind, tmdb_id=tmdb_id).first()
    details = tmdb.get_full_details(tmdb_kind, tmdb_id)
    if details is None:
        raise Http404
    context = {
        "title": None,
        "preview_media_type": media_type,
        "preview_tmdb_id": tmdb_id,
        "page_media_type": media_type,
        "fanart_pending": cache is None and tries < FANART_POLL_TRIES,
        "fanart_tries": tries,
        **_title_display(None, details, {"clearlogo_url": cache.clearlogo_url or None} if cache else {}),
        "mal_title_japanese": _preview_anime_context(media_type, details, tmdb_id).get("mal_title_japanese"),
    }
    return render(request, "tracker/partials/title_hero_heading.html", context)


def _mdblist_ratings_display(title):
    """Read-only counterpart to _mdblist_ratings_context, for
    title_rating_pills_partial's self-poll re-renders - checks the
    current cache state without ever re-dispatching a fetch (the initial
    page render already did that; re-dispatching on every poll tick would
    queue a duplicate fetch for as long as the title stays pending)."""
    if not title.external_ids.get("tmdb"):
        return {"mdblist_ratings": [], "mdblist_pending": False}
    cache = TitleRatingsCache.objects.filter(title=title).first()
    if cache is None:
        return {"mdblist_ratings": [], "mdblist_pending": True}
    return {"mdblist_ratings": _mdblist_pills(cache.ratings), "mdblist_pending": False}


@login_required
def title_rating_pills_partial(request, pk):
    """partials/title_rating_pills.html's own self-poll target - lets the
    rating row fill itself in once the background fetch queued by the
    first view lands, instead of requiring a manual page reload to see
    ratings that typically finish within a second or two."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    tmdb_id = title.external_ids.get("tmdb")
    details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id) if tmdb_id else None
    context = {
        "title": title,
        "profile": profile,
        "latest_rating": selectors.title_local_context(profile, title)["latest_rating"] if profile else None,
        "tmdb_pill": _tmdb_pill(details),
        # The title page shows your rating in its own 1-10 row above these.
        "hide_you": True,
        **_mdblist_ratings_display(title),
        **wetrakr_score.slot_context(title, profile),
    }
    return render(request, "tracker/partials/title_rating_pills.html", context)


def _start_wetrakr_score(title_pk):
    _dispatch_sync_task_safely(tasks.fetch_wetrakr_score, [title_pk])


def _apply_anime_filler_flags(title, episodes, season, tv_details):
    """Overlays Tenrai's (MyAnimeList) per-episode filler/recap flags onto
    TMDB's season-relative episode list - TMDB has no filler data of its
    own. Best-effort like every other tmdb.py/tenrai.py lookup: no MAL
    match, or Tenrai unreachable/empty, just leaves every episode without
    a "filler"/"recap" key, which title_episodes.html's `{% if
    ep.filler %}` already treats as falsy - never an error, never a
    wrong badge, just no badge.

    Falls back to anifiller.py's own (much narrower, static-dataset)
    filler classification for any episode Tenrai didn't have an answer
    for - whether that's every episode (Tenrai had nothing at all for
    this show, or was unreachable) or just a gap in an otherwise-populated
    map. Never the other way around: a Tenrai-provided flag always wins,
    since the two sources occasionally disagree (see anifiller.py's own
    docstring) and Tenrai's is the one actually keyed by filler *and*
    recap, not just filler.

    TMDB's episode_number is season-relative (or, for shows like Naruto,
    numbered on from the season before); Tenrai's (and AniFiller's)
    is the show's whole absolute count (MAL doesn't split most shows into
    per-season entries), bridged by summing every earlier season's
    episode_count from tv_details (already fetched by the caller for
    season_ratings, no extra TMDB call needed here) - see the plan's note
    on why this doesn't hold for the (uncommon) anime MAL splits into
    separate per-season entries instead: those just silently get no
    badges for that season, not wrong ones."""
    mal_id = tenrai.resolve_mal_id(title)
    if mal_id is None:
        return

    filler_map = tenrai.get_episode_filler_map(mal_id)
    fallback_types = anifiller.get_episode_types(mal_id)
    if not filler_map and not fallback_types:
        return

    offset = sum(
        s["episode_count"] or 0
        for s in (tv_details["seasons"] if tv_details else [])
        if s["season_number"] and s["season_number"] < season
    )
    # TMDB starts some shows' seasons again at 1 and numbers others on
    # (Naruto's season 2 starts at 53): count from the season's own first.
    first = completion.season_first_episode(episodes)
    for ep in episodes:
        absolute_number = completion.absolute_episode_number(offset, first, ep["episode_number"])
        flags = filler_map.get(absolute_number)
        if flags:
            ep["filler"] = flags["filler"]
            ep["recap"] = flags["recap"]
        elif fallback_types.get(absolute_number) == "filler":
            ep["filler"] = True


_UNSET = object()


def _episode_panel_context(request, profile, title, tmdb_id, details, force_season=None, anime_title=None, next_ep=_UNSET):
    """Season/episode data for the title detail page's episode browser -
    shared by title_detail/title_episodes (a real, already-tracked Title)
    and title_preview/title_preview_episodes (no local Title row yet -
    title=None, tmdb_id passed in directly since there's no title.external_ids
    to read it from). Empty (no seasons) for movies and any show where
    TMDB doesn't report a season count. Watched-episode badges and the
    "resume where I left off" default season both need a real Title to
    look up WatchEvents against, so they're skipped (not an error) when
    title is None - a preview's episodes just all show as unwatched.
    force_season pins the season directly (used by the bulk mark-watched
    views, which already know which season they just acted on) instead
    of resolving it from request.GET/the profile's watch history.
    Each episode also carries release_in (see _episode_release_label) -
    a "In N days/weeks/months" countdown pill for one that hasn't aired
    yet, None once it has or TMDB has no air_date for it at all.

    season_ratings (dict {season_number: vote_average|None}) is TMDB's
    own per-season rating (get_tv_details' "seasons" list - one extra
    call, but zero per-season round-trips) for the season-picker
    dropdown to show next to every season, not just the selected one -
    a different figure from season_avg_rating below, which is the mean
    of the SELECTED season's own episodes' individual ratings.

    season_cards ([{"number", "poster_url", "total_episodes",
    "watched_count", "percent"}, ...], one per season.number in
    "seasons") is the season picker's own Trakt-style card grid
    (title_episodes.html) - poster/total_episodes still come from that
    same get_tv_details call (get_tv_details' own per-season
    poster_path), watched_count from one grouped query across every
    season at once (selectors.watched_episode_counts_by_season).

    season_watched_count/season_remaining_count/season_remaining_runtime
    are the same idea but for just the SELECTED season, computed off
    the episodes list below rather than season_cards' own TMDB-reported
    total - keeps this strip consistent with what the episode list
    right below it actually shows, even if TMDB's episode_count for a
    season doesn't quite match how many episodes it returned details for."""
    context = {
        "seasons": [], "season": None, "episodes": [], "season_avg_rating": None,
        "season_ratings": {}, "season_total_runtime": None, "season_cards": [],
        "season_watched_count": 0, "season_remaining_count": 0, "season_remaining_runtime": None,
        "season_fully_watched": False, "show_completed": False,
    }
    number_of_seasons = details["number_of_seasons"] if details else None
    if not number_of_seasons:
        # 0.215.2: the status button still shows a COMPLETED status the person set.
        if profile and title:
            context["show_completed"] = WatchProgress.objects.filter(
                profile=profile, title=title, status=WatchProgress.Status.COMPLETED
            ).exists()
        return context
    context["seasons"] = list(range(1, number_of_seasons + 1))

    tv_details = tmdb.get_tv_details(tmdb_id) if tmdb_id else None
    if tv_details:
        context["season_ratings"] = {s["season_number"]: s.get("vote_average") or None for s in tv_details["seasons"]}

    # The season picker's own card grid (title_episodes.html) - poster/
    # episode-count per season come from this same tv_details call
    # above (no extra TMDB round-trip), watched_count from one grouped
    # query across every season at once (selectors.watched_episode_
    # counts_by_season) rather than one query per card. Capped at
    # total_episodes so a TMDB episode_count revised down after airing
    # can't show as e.g. "26/24 episodes"/over 100%.
    watched_counts_by_season = (
        selectors.watched_episode_counts_by_season(profile, title) if profile and title else {}
    )
    tv_seasons_by_number = {s["season_number"]: s for s in tv_details["seasons"]} if tv_details else {}
    season_cards = []
    airing_season = ((details or {}).get("next_episode_to_air") or {}).get("season_number")
    for n in context["seasons"]:
        tv_season = tv_seasons_by_number.get(n) or {}
        total_episodes = tv_season.get("episode_count") or 0
        watched_count = watched_counts_by_season.get(n, 0)
        if total_episodes:
            watched_count = min(watched_count, total_episodes)
        percent = round(watched_count / total_episodes * 100) if total_episodes else 0
        # Card state for the season picker: no known episodes yet = announced
        # (buttons disabled, no rating); otherwise completed / in progress /
        # not started by how much of it is watched.
        if not total_episodes:
            state = "announced"
        elif watched_count >= total_episodes:
            state = "completed"
        elif watched_count:
            state = "in_progress"
        else:
            state = "not_started"
        season_cards.append(
            {
                "number": n,
                "poster_url": tv_season.get("poster_url"),
                "total_episodes": total_episodes,
                "watched_count": watched_count,
                "percent": percent,
                "state": state,
                "air_date": _parse_tmdb_date(tv_season.get("air_date")),
                # TMDB's own next_episode_to_air: this season is still airing.
                "airing": bool(total_episodes) and n == airing_season,
            }
        )
    context["season_cards"] = season_cards
    # A season without its own poster shows the show's (season_cards.html).
    context["show_poster_url"] = (title.poster_url if title is not None else None) or (details or {}).get("poster_url")
    # 0.213.0: an episode without a picture of its own gets the show's wide one, blurred and dark
    # (partials/episode_blank_tile.html) - already here, no extra request.
    context["episode_backdrop"] = (details or {}).get("backdrop_url")

    if force_season is not None:
        season = force_season
    else:
        try:
            season = int(request.GET.get("season"))
        except (TypeError, ValueError):
            season = None
    # The episode the hero's "Mark SxEy watched" logs (completion.
    # resolve_current_episode, via _title_next_episode): its row is the
    # amber one, and its season is the one the list opens on.
    if next_ep is _UNSET:
        next_ep = _title_next_episode(profile, title) if profile and title else None
    context["next_ep"] = next_ep
    if season not in context["seasons"]:
        season = next_ep["season"] if next_ep else None
    if season not in context["seasons"]:
        season = selectors.default_season_for_title(profile, title) if profile and title else None
        if season not in context["seasons"]:
            season = context["seasons"][0]
    context["season"] = season

    season_data = tmdb.get_season_details(tmdb_id, season)
    episodes = season_data["episodes"] if season_data else []
    watched = selectors.watched_episode_numbers(profile, title, season) if profile and title else set()
    play_counts = selectors.watched_episode_play_counts(profile, title, season) if profile and title else {}
    # The household avatars on each row: who has watched it, among the
    # viewer and the profiles that share their activity (never anyone else).
    watchers = (
        selectors.episode_watchers(profile, title, season)
        if profile and title and selectors.household_enabled(profile)
        else {}
    )
    for ep in episodes:
        ep["watched"] = ep["episode_number"] in watched
        ep["is_next"] = bool(next_ep) and (next_ep["season"], next_ep["episode"]) == (season, ep["episode_number"])
        ep["watchers"] = watchers.get(ep["episode_number"], [])
        ep["watch_count"] = play_counts.get(ep["episode_number"], 0)
        ep["release_in"] = _episode_release_label(ep.get("air_date"))
        ep["aired_on"] = _parse_tmdb_date(ep.get("air_date"))
    if episodes:
        episodes[-1]["is_finale"] = True
    filler_title = title if (title is not None and title.media_type == MediaType.ANIME) else anime_title
    if filler_title is not None and episodes:
        _apply_anime_filler_flags(filler_title, episodes, season, tv_details)
    if profile and title is not None and title.media_type == MediaType.ANIME:
        # Opening an anime's episode list is one of the moments the canon-only
        # completion is checked (the others are every watch, sync and scrobble).
        completion.mark_canon_complete(profile, title, tv_details)
    context["episodes"] = episodes
    if profile and title:
        context["season_fully_watched"] = bool(episodes) and all(ep["watched"] for ep in episodes)
        context["show_completed"] = WatchProgress.objects.filter(
            profile=profile, title=title, status=WatchProgress.Status.COMPLETED
        ).exists()
    rated = [ep["vote_average"] for ep in episodes if ep.get("vote_average")]
    context["season_avg_rating"] = round(sum(rated) / len(rated), 1) if rated else None
    runtimes = [ep["runtime"] for ep in episodes if ep.get("runtime")]
    context["season_total_runtime"] = selectors.format_duration(sum(runtimes)) if runtimes else None
    # The season picker's own "N watched · N left · runtime left" summary
    # strip (title_episodes.html) - computed straight off this same
    # episodes list (not season_cards' TMDB-reported total) so it's
    # always consistent with what's actually rendered below it.
    context["season_watched_count"] = sum(1 for ep in episodes if ep["watched"])
    context["season_remaining_count"] = len(episodes) - context["season_watched_count"]
    remaining_runtimes = [ep["runtime"] for ep in episodes if ep.get("runtime") and not ep["watched"]]
    context["season_remaining_runtime"] = selectors.format_duration(sum(remaining_runtimes)) if remaining_runtimes else None
    # TMDB's season-level episode_count can be missing (or the call can have
    # failed) while the episode list itself loaded fine - trust the list for
    # the selected season's card so it isn't shown as "announced".
    selected_card = next((c for c in season_cards if c["number"] == season), None)
    if selected_card is not None and not selected_card["total_episodes"] and episodes:
        total = len(episodes)
        watched_here = context["season_watched_count"]
        selected_card.update(
            total_episodes=total,
            watched_count=watched_here,
            percent=round(watched_here / total * 100),
            state="completed" if watched_here >= total else ("in_progress" if watched_here else "not_started"),
        )
    return context


@login_required
def title_detail(request, pk):
    """The click-through page for a title already in the local library -
    reachable from History, Dashboard, Calendar, and Lists, all of which
    already deal in real Title rows. Movies & TV / Anime discovery cards
    aren't backed by a Title row yet and go to title_preview instead."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()

    tmdb_id = title.external_ids.get("tmdb")
    details = cast = similar = director = None
    directors = []
    watch_providers = []
    episode_context = {"seasons": [], "season": None, "episodes": [], "season_avg_rating": None, "season_ratings": {}}
    media_gallery_context = {"trailer": None, "gallery_items": [], "gallery_image_urls": []}
    # Cast and directors, similar titles, where to watch, the trailer and
    # media gallery, and the collection are not built here: the page goes out
    # with skeletons for them and views.title_extras fills them in right after
    # (one request, run the same way these used to be - see its docstring).
    lazy_blocks = bool(tmdb_id)
    next_ep = _title_next_episode(profile, title)
    if tmdb_id:
        tmdb_media_type = tmdb.media_type_for(title)
        details = _title_details_noting_404(title, tmdb_media_type, tmdb_id)
        # get_credits/get_similar/get_watch_providers are three independent
        # TMDB endpoints - nothing here needs one's result before calling
        # another, so they run concurrently instead of one after another
        # (confirmed via Silk profiling: a title_detail load spent up to
        # ~1.2s outside the DB, almost entirely these sequential round
        # trips on a cold cache). Same ThreadPoolExecutor-per-request
        # pattern tmdb.discover() already uses for its own parallel page
        # fetches. get_director deliberately stays outside this batch and
        # sequential below - it hits the exact same /credits endpoint as
        # get_credits (see its own docstring: "no extra HTTP call" once
        # that's cached), so running both at once on a cold cache would
        # race and fire it twice instead of once. episode_context/
        # media_gallery_context also stay sequential and outside this
        # batch - unlike the three calls above, both can touch the DB
        # (watched-episode/WatchProgress queries; media_gallery_context's
        # anime branch can write a newly-resolved MAL id back to title),
        # and this codebase's own ThreadPoolExecutor usage is deliberately
        # scoped to network-only work so a worker thread's DB connection
        # never outlives the executor block it was opened in (see
        # tmdb._list_request's own docstring on discover()'s parallel
        # fetches for the same constraint). api_key resolved once here,
        # same reason discover() does - each of the three calls below
        # would otherwise independently hit InstanceConfig's own DB read
        # from its own worker thread, and concurrent SQLite access from
        # multiple threads/connections at once errors ("database table is
        # locked"), confirmed while first building this.
        api_key = instance_config.get_tmdb_api_key()
        episode_context = _episode_panel_context(request, profile, title, tmdb_id, details, next_ep=next_ep)

    local_context = selectors.title_local_context(profile, title)
    collection_context = {"collection_name": None, "collection_parts": []}
    fanart_images = _fanart_context(title)
    context = {
        "profile": profile,
        "title": title,
        "poster_seed": title.pk,
        "details": details,
        "cast": cast or [],
        "similar": similar or [],
        "director": director,
        "directors": directors or [],
        "watch_providers": watch_providers,
        "release_rows": _release_rows(details),
        "lazy_blocks": lazy_blocks,
        "status_badge": tmdb.status_badge(details["status"]) if details else None,
        "release_info": _release_info(details),
        "air_day": _air_day(details),
        "age_summary": _age_summary(details, region=profile.preferred_region if profile else None),
        "tmdb_pill": _tmdb_pill(details),
        "is_preview": False,
        "preview_media_type": None,
        "preview_tmdb_id": None,
        **_title_display(title, details, fanart_images),
        "fanart_pending": bool(fanart_images.get("fanart_pending")),
        **local_context,
        **episode_context,
        **_anime_mal_context(title),
        **_mdblist_ratings_context(title),
        **wetrakr_score.context(title, profile, start=_start_wetrakr_score),
        **_content_warnings_context(profile, tmdb.media_type_for(title) if tmdb_id else None, tmdb_id),
        **collection_context,
        **media_gallery_context,
    }
    context["star_fill"] = _star_fill(context["latest_rating"])
    context["show_progress"] = show_progress.build(profile, title, details) if profile else None
    context["hero_eyebrow"] = _title_hero_eyebrow(details)
    context["next_ep"] = next_ep
    context["list_main"] = _awaiting_release(title.media_type == MediaType.MOVIE, details, context.get("watch_count"))
    # The rating popup under the poster stays open after one of its own
    # actions (the star, Clear, a season) - they redirect back with ?rating=open.
    context["rating_open"] = request.GET.get("rating") == "open"
    context["season_rating_rows"] = (
        _season_rating_rows(profile, title, context.get("season_cards") or []) if profile else []
    )
    # The side column's Household tile (mockup 07) renders with the page: a
    # handful of small queries instead of its own request after first paint.
    context["household_rail"] = (
        selectors.title_household(profile, title) if profile and context.get("household_enabled") else None
    )
    context.update(_tmdb_copy_context(title, details))
    if details and not title.tmdb_removed_on:
        tmdb_copies.queue_capture(title)
    if context.get("tmdb_source_pending"):
        other_sources.queue_fetch(title)
    return render(request, "tracker/title_detail.html", context)


def _title_details_noting_404(title, media_type, tmdb_id):
    """get_full_details for a tracked title's page (0.215.0): the saved
    copy is loaded first, so the page's worker threads can read it without
    the database, and TMDB's 404 for the title itself is noted (two days
    of them mark it removed, tmdb_copies.py)."""
    if str(tmdb_id).isdigit():
        tmdb_copies.prepare(media_type, int(tmdb_id))
    with tmdb.track_not_found() as gone:
        details = tmdb.get_full_details(media_type, tmdb_id)
    if gone and str(tmdb_id).isdigit():
        try:
            tmdb_copies.note_base_paths(gone, {(media_type, int(tmdb_id)): title})
        except Exception:
            logging.getLogger(__name__).exception("Noting TMDB's 404 for title %s failed", title.pk)
    return details


def _tmdb_copy_context(title, details):
    """The "No longer on TMDB" label and the Details panel's "Saved copy"
    row (0.215.0): only for a title TMDB removed. A show another episode
    list answers for (0.215.2, other_sources.py) says "Not on TMDB" and
    names the list, here and in the footer."""
    source = other_sources.for_title(title)
    if source is not None:
        if other_sources.saved_on(title):
            return {"tmdb_removed": True, "tmdb_source": source, "tmdb_copy_saved_on": None, "tmdb_standin": False}
        return {"tmdb_removed": bool(title.tmdb_removed_on), "tmdb_source_pending": True,
                "tmdb_copy_saved_on": tmdb_copies.copy_saved_on(title) if title.tmdb_removed_on else None,
                "tmdb_standin": bool(title.tmdb_removed_on) and tmdb_copies.copy_saved_on(title) is None}
    if not title.tmdb_removed_on:
        return {"tmdb_removed": False}
    saved_on = tmdb_copies.copy_saved_on(title)
    return {"tmdb_removed": True, "tmdb_copy_saved_on": saved_on, "tmdb_standin": saved_on is None}


@login_required
def title_extras(request, pk):
    """The slow, TMDB-backed blocks of a tracked title's page, loaded right
    after the page itself (title_detail ships skeletons for them): cast and
    directors, similar titles, where to watch, the trailer and media gallery,
    and the collection. One response of out-of-band swaps, each landing in
    its own placeholder (templates/tracker/partials/title_x_*.html).

    Runs exactly the way title_detail used to build them: the three
    independent TMDB reads (credits, similar, providers) concurrently in
    network-only worker threads with the API key resolved up front, while
    everything that can touch the database (the directors read, the
    gallery - an anime's MAL lookup can write a resolved id back to the
    Title - and the watched/list state for the tiles) stays on this
    request's own thread. Nothing here changes who can see what: a title
    page is open to any signed-in profile, and so is this."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    tmdb_id = title.external_ids.get("tmdb")
    if not tmdb_id:
        raise Http404
    tmdb_media_type = tmdb.media_type_for(title)
    if str(tmdb_id).isdigit():
        tmdb_copies.prepare(tmdb_media_type, int(tmdb_id))
    details = tmdb.get_full_details(tmdb_media_type, tmdb_id)
    api_key = instance_config.get_tmdb_api_key()
    with ThreadPoolExecutor(max_workers=4) as executor:
        cast_future = executor.submit(tmdb.get_credits, tmdb_media_type, tmdb_id, limit=CAST_LIMIT, api_key=api_key)
        similar_future = executor.submit(tmdb.get_similar, tmdb_media_type, tmdb_id, api_key=api_key)
        watch_providers_future = executor.submit(tmdb.get_watch_providers, tmdb_media_type, tmdb_id, api_key=api_key)
        keywords_future = executor.submit(tmdb.get_keywords, tmdb_media_type, tmdb_id, api_key=api_key)
        keywords = keywords_future.result()
        cast = cast_future.result()
        similar = similar_future.result()
        _stamp_genre_names(similar or [], api_key=api_key)
        watch_providers = watch_providers_future.result()
    directors = tmdb.get_directors(tmdb_media_type, tmdb_id)
    crew = tmdb.get_crew(tmdb_media_type, tmdb_id, api_key=api_key)
    media_gallery_context = _media_gallery_context(title, tmdb_media_type, tmdb_id, api_key=api_key)
    collection_context = _collection_context(details)
    # The dialog's name and poster come from the same place the hero's do;
    # only what is already cached (never queues a Fanart fetch - the page did).
    fanart_cache = TitleFanartCache.objects.filter(title=title).first()
    fanart_images = {"clearlogo_url": fanart_cache.clearlogo_url or None, "backdrop_url": fanart_cache.backdrop_url or None} if fanart_cache else {}
    context = {
        "profile": profile,
        "title": title,
        "poster_seed": title.pk,
        "details": details,
        "cast": cast or [],
        "similar": similar or [],
        "directors": directors or [],
        "crew": crew or [],
        **_keywords_and_credits_note(keywords),
        "watch_providers": watch_providers,
        "release_rows": _release_rows(details),
        "status_badge": tmdb.status_badge(details["status"]) if details else None,
        "oob": True,
        "pending": False,
        "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")) if profile else [],
        **_title_display(title, details, fanart_images),
        **media_gallery_context,
        **collection_context,
    }
    discover_items = (similar or []) + collection_context["collection_parts"]
    if profile is not None and discover_items:
        context.update(selectors.discover_action_context(profile, discover_items))
    context["collection_watched"] = _collection_watched_count(context)
    return render(request, "tracker/partials/title_extras.html", context)


@login_required
@require_POST
def title_refresh_mdblist_ratings(request, pk):
    """The rating row's admin-only "Refresh now" action - force-fetches
    regardless of TitleRatingsCache.next_refresh_at (still queued, not
    synchronous - see tasks.fetch_mdblist_ratings)."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    _dispatch_sync_task_safely(tasks.fetch_mdblist_ratings, [title.pk, True])
    messages.success(request, "MDBList refresh queued - reload in a moment.")
    return redirect("title_detail", pk=title.pk)


def _recommend_context(profile, title, include_sharers=False):
    """The "Recommend to" section's context (it lives under the title
    page's Household view) for a real, already-materialized title.
    Normally lists only the housemates who keep their activity private -
    sharers already have their own row in the household list, with its
    own Recommend button. include_sharers=True lists everyone (the
    preview page, which has no household list). Sorts each listed
    profile into exactly one of: already watched it (only ever shown for
    a sharer - a private profile's watch state must not leak through
    this), already has a pending recommendation from this profile, or is
    a real candidate.

    reply_by_profile_id only ever has entries for profiles in
    recommended_profile_ids (a reply implies a pending rec still exists)
    - this is currently the only place a sender can see a reply at all,
    since there's no dedicated "sent recommendations" view; recommend_card.html
    shows it right next to that profile's "Sent" badge."""
    if profile is None:
        return {
            "other_profiles": [],
            "already_watched_profile_ids": set(),
            "recommended_profile_ids": set(),
            "reply_by_profile_id": {},
        }
    other_profiles = list(Profile.objects.exclude(pk=profile.pk).order_by("display_name"))
    if not include_sharers:
        other_profiles = [p for p in other_profiles if not p.share_activity]
    already_watched_profile_ids = set(
        WatchEvent.objects.filter(
            profile__in=[p for p in other_profiles if p.share_activity], title=title
        ).values_list("profile_id", flat=True)
    )
    # A sharing housemate is "Sent" only while the recommendation is still
    # pending (once they watch it their own state shows instead). A private
    # one reads "Sent" whenever this sender ever sent it, whatever its
    # status, so the row never changes - and so never reveals - when they
    # watch it or whether they already had (see recommendations.send).
    private_ids = {p.pk for p in other_profiles if not p.share_activity}
    sent_recs = [
        rec
        for rec in Recommendation.objects.filter(from_profile=profile, title=title)
        if rec.status == Recommendation.Status.PENDING or rec.to_profile_id in private_ids
    ]
    recommended_profile_ids = {rec.to_profile_id for rec in sent_recs}
    reply_by_profile_id = {rec.to_profile_id: rec for rec in sent_recs if rec.replied_at is not None}
    return {
        "other_profiles": other_profiles,
        "already_watched_profile_ids": already_watched_profile_ids,
        "recommended_profile_ids": recommended_profile_ids,
        "reply_by_profile_id": reply_by_profile_id,
    }


def _preview_recommend_context(profile):
    """The sidebar "Recommend to" card's context for a not-yet-tracked
    preview title - with no local Title row yet, there's no possible
    WatchEvent/Recommendation history against it, so every other profile
    is always a live candidate. Recommending materializes the Title (see
    title_preview_send_recommendation), same as every other preview
    action (mark watched, add to list/watchlist)."""
    if profile is None:
        return {
            "other_profiles": [],
            "already_watched_profile_ids": set(),
            "recommended_profile_ids": set(),
            "reply_by_profile_id": {},
        }
    return {
        "other_profiles": list(Profile.objects.exclude(pk=profile.pk).order_by("display_name")),
        "already_watched_profile_ids": set(),
        "recommended_profile_ids": set(),
        "reply_by_profile_id": {},
        "list_all": True,
    }


@login_required
@require_POST
def send_recommendation(request, pk):
    """The sidebar "Recommend to" card's one action - one click sends, no
    confirmation or message field (deliberately kept simple). No-ops
    (doesn't create a row or notify) rather than erroring when the target
    has already watched it or already has one pending from this same
    profile - the re-rendered card just reflects that state instead of
    a dead-end button."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    to_profile = get_object_or_404(Profile, pk=request.POST.get("to_profile_id"))
    if to_profile.pk == profile.pk:
        raise Http404
    outcome = recommendations.send(
        profile, to_profile, title, is_blind=request.POST.get("is_blind") == "on", message=request.POST.get("message", "")
    )
    include_sharers = request.POST.get("all") == "1"
    response = render(
        request,
        "tracker/partials/recommend_card.html",
        {
            "title": title,
            "list_all": include_sharers,
            # The mystery switch sits on the Household view's own heading
            # (title_household.html), so the re-rendered card leaves it out.
            "blind_toggle_elsewhere": request.POST.get("toggle_elsewhere") == "1",
            **_recommend_context(profile, title, include_sharers=include_sharers),
        },
    )
    # Q14: the household row's button reads this to say "Already watched it"
    # instead of "Sent" (only ever set for a recipient who shares activity).
    response["X-Spool-Recommend"] = outcome
    return response


@login_required
@require_POST
def title_preview_send_recommendation(request, media_type, tmdb_id):
    """The preview page's "Recommend to" card - previously the only way
    to recommend a title was to first add it to a watchlist (which
    materializes the Title), even though recommending has nothing to do
    with your own watchlist. Materializes the Title itself (same as every
    other preview action) then behaves exactly like send_recommendation
    from then on, including notifying the recipient - the re-rendered
    card points any further clicks at the real endpoint via the now-
    materialized title.pk (see recommend_card.html)."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    to_profile = get_object_or_404(Profile, pk=request.POST.get("to_profile_id"))
    if to_profile.pk == profile.pk:
        raise Http404
    title = _get_or_create_preview_title(media_type, tmdb_id)
    if title is None:
        raise Http404
    recommendations.send(
        profile, to_profile, title, is_blind=request.POST.get("is_blind") == "on", message=request.POST.get("message", "")
    )
    return render(
        request,
        "tracker/partials/recommend_card.html",
        {
            "title": title,
            "is_preview": False,
            "list_all": True,
            **_recommend_context(profile, title, include_sharers=True),
        },
    )


def _received_recommendations(profile):
    return list(
        Recommendation.objects.filter(to_profile=profile, status=Recommendation.Status.PENDING)
        .select_related("from_profile", "title")
        .order_by("-created_at")
    )


def _recommendations_context(profile):
    """Dashboard's "Recommended to you" card and its HTMX actions (dismiss,
    reply, add-to-list) all re-render the same partial off this. my_lists/
    list_membership drive the card's list-picker popover - same shape as
    selectors.poster_action_context, batched the same way to avoid an
    N+1 across the row."""
    received = _received_recommendations(profile)
    action_context = selectors.poster_action_context(profile, [rec.title for rec in received])
    return {
        "received_recommendations": received,
        "my_lists": action_context["my_lists"],
        "list_membership": action_context["list_membership"],
    }


@login_required
@require_POST
def dismiss_recommendation(request, pk):
    """Removes a recommendation from the Dashboard's "Recommended to you"
    card without it counting as watched - re-recommending it later still
    works (the unique constraint only guards *pending* rows)."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    rec = get_object_or_404(Recommendation, pk=pk, to_profile=profile)
    rec.status = Recommendation.Status.DISMISSED
    rec.save(update_fields=["status"])
    return render(request, "tracker/partials/dashboard_recommendations.html", _recommendations_context(profile))


@login_required
@require_POST
def reveal_recommendation(request, pk):
    """Opens a blind recommendation's mystery card (dashboard_recommendations.html) -
    a one-way flip, not gated on is_blind (a plain rec has no mystery
    card to open in the first place, so this is a harmless no-op update
    on one already revealed/never blind)."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    rec = get_object_or_404(Recommendation, pk=pk, to_profile=profile)
    if not rec.revealed:
        rec.revealed = True
        rec.save(update_fields=["revealed"])
    return render(request, "tracker/partials/dashboard_recommendations.html", _recommendations_context(profile))


@login_required
@require_POST
def reply_to_recommendation(request, pk):
    """The "Recommended to you" card's reply form - one reaction chip
    and/or a short message, sent back to from_profile. See
    recommendations.reply for the one-shot/no-op rules; this view is a
    thin wrapper that just resolves the row and re-renders the same
    partial every other recommendation action here does."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    rec = get_object_or_404(Recommendation, pk=pk, to_profile=profile)
    recommendations.reply(
        rec, reaction=request.POST.get("reply_reaction", ""), message=request.POST.get("reply_message", "")
    )
    return render(request, "tracker/partials/dashboard_recommendations.html", _recommendations_context(profile))


@login_required
def episode_detail(request, pk, season, episode_number):
    """One episode's own page (mockup 20): its still as the hero, the
    previous and next episodes, the season as a grid of stills, how TMDB
    rates each episode of the season, who is in it, and the household's
    progress on it. Everything TMDB-backed comes from calls the title page
    already makes and caches (full details, the season, credits, where to
    watch); when one fails that part is left out and the page still works
    from the local Episode row. 404 for a movie or an episode neither
    TMDB nor the library knows."""
    title = get_object_or_404(Title, pk=pk)
    if title.media_type == MediaType.MOVIE:
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    tmdb_id = title.external_ids.get("tmdb")
    details = season_data = None
    cast, providers = [], []
    if tmdb_id:
        media_type = tmdb.media_type_for(title)
        details = tmdb.get_full_details(media_type, tmdb_id)
        season_data = tmdb.get_season_details(tmdb_id, season)
        cast = tmdb.get_credits(media_type, tmdb_id) or []
        providers = tmdb.get_watch_providers(media_type, tmdb_id) or []
    season_eps = (season_data or {}).get("episodes") or []
    ep = next((e for e in season_eps if e.get("episode_number") == episode_number), None)
    local = Episode.objects.filter(title=title, season=season, episode=episode_number).first()
    if ep is None and local is None:
        raise Http404
    if ep is None:
        ep = {"episode_number": episode_number, "name": local.name, "overview": "", "still_url": None,
              "air_date": None, "runtime": None, "vote_average": None, "directors": [], "writers": [], "guest_stars": []}

    watched_numbers = set(
        WatchEvent.objects.filter(profile=profile, title=title, episode__season=season)
        .values_list("episode__episode", flat=True)
    )
    watch_count = WatchEvent.objects.filter(
        profile=profile, title=title, episode__season=season, episode__episode=episode_number
    ).count()
    today = timezone.localdate()
    grid = []
    for e in season_eps:
        aired = _parse_tmdb_date(e.get("air_date"))
        grid.append({
            "number": e["episode_number"],
            "name": e.get("name") or "",
            "still_url": e.get("still_url"),
            "aired": aired,
            "out": aired is not None and aired <= today,
            "watched": e["episode_number"] in watched_numbers,
            "this": e["episode_number"] == episode_number,
            "vote": round(e["vote_average"], 1) if e.get("vote_average") else None,
        })
    index = next((i for i, g in enumerate(grid) if g["this"]), None)
    prev_ep = grid[index - 1] if index else None
    next_ep = grid[index + 1] if index is not None and index + 1 < len(grid) else None
    next_season = None
    if next_ep is None and details:
        if any(n == season + 1 for n, _count in details.get("seasons") or []):
            next_season = season + 1
    votes = [g for g in grid if g["vote"]]
    top = max((g["vote"] for g in votes), default=0)
    # Bar heights span the season's own range (lowest score a fifth of the
    # way up), so small differences show; the real score is printed on top.
    low = min((g["vote"] for g in votes), default=0) - 0.3
    span = max(top - low, 0.1)
    chart = [
        {**g, "h": round(0.2 + 0.8 * (g["vote"] - low) / span, 3) if g["vote"] else 0} for g in grid
    ] if len(votes) >= 2 else []

    # The household: who has seen this episode, from real plays only.
    profiles = list(Profile.objects.filter(Q(pk=profile.pk) | Q(share_activity=True)).order_by("display_name"))
    seen = {}
    for pid, watched_at in WatchEvent.objects.filter(
        title=title, profile__in=profiles, episode__season=season, episode__episode=episode_number
    ).order_by("watched_at").values_list("profile_id", "watched_at"):
        seen.setdefault(pid, watched_at)
    following = dict(
        WatchProgress.objects.filter(title=title, profile__in=profiles).values_list("profile_id", "status")
    )
    household = []
    if len(profiles) > 1:
        # "Up next" or "2 episodes behind" (mockup 20): the aired episodes
        # before this one in the season that each member hasn't seen yet.
        season_seen = {}
        for pid, number in WatchEvent.objects.filter(
            title=title, profile__in=profiles, episode__season=season
        ).values_list("profile_id", "episode__episode"):
            season_seen.setdefault(pid, set()).add(number)
        earlier = [g["number"] for g in grid if g["number"] < episode_number and g["out"]]
        for p in profiles:
            if p.pk in seen:
                note = f"Watched {date_format(timezone.localtime(seen[p.pk]), 'M j')}"
            elif p.pk in following:
                behind = sum(1 for n in earlier if n not in season_seen.get(p.pk, ()))
                if behind:
                    note = f"{behind} episode{'' if behind == 1 else 's'} behind"
                elif not any(g["this"] and g["out"] for g in grid):
                    note = "Not seen it yet"
                else:
                    note = "Up next"
            else:
                note = "Not watching this show"
            household.append({"profile": p, "is_you": p.pk == profile.pk, "note": note})

    people = [{**c, "role": c.get("character") or ""} for c in cast] + [
        {**g, "role": "Guest" if not g.get("character") else f"{g['character']}, guest"} for g in ep.get("guest_stars") or []
    ]
    still = ep.get("still_url")
    total = next((count for n, count in (details or {}).get("seasons") or [] if n == season), None) or len(grid) or None
    context = {
        "title": title,
        "profile": profile,
        "details": details,
        "season": season,
        "ep": ep,
        "aired": _parse_tmdb_date(ep.get("air_date")),
        "hero_url": still.replace("/t/p/w500/", "/t/p/w1280/") if still else (details or {}).get("backdrop_url"),
        # Behind the previous / next cards and grid tiles of episodes without a picture (0.213.0).
        "show_backdrop": (details or {}).get("backdrop_url"),
        "watch_count": watch_count,
        "grid": grid,
        "prev_ep": prev_ep,
        "next_ep": next_ep,
        "next_season": next_season,
        "chart": chart,
        "chart_top": top,
        "people": people,
        "household": household,
        "providers": providers,
        "tonight_slot": planner.episode_slot(profile, local),
        "total": total,
        "networks": (details or {}).get("networks") or [],
        "today": today,
    }
    return render(request, "tracker/episode_detail.html", context)


@login_required
def title_episodes(request, pk):
    """Re-renders just the episode browser (#episodes-panel) for a season
    switch - the season <select>'s own hx-get target, mirroring the
    Stats heatmap's year-select/#heatmap-panel pattern. title_preview_episodes
    is this same idea for a not-yet-tracked preview title."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    context = {
        "title": title,
        "seasons": [],
        "season": None,
        "episodes": [],
        "season_avg_rating": None,
        "season_ratings": {},
        "preview_tmdb_id": None,
    }
    tmdb_id = title.external_ids.get("tmdb")
    if tmdb_id:
        details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id)
        context.update(_episode_panel_context(request, profile, title, tmdb_id, details))
    return render(request, "tracker/partials/title_episodes.html", context)


@login_required
@require_POST
def title_add_episode(request, pk):
    """0.215.0: adds an episode by hand to a show TMDB removed (its season,
    number and an optional name) - TMDB will never list new ones for it.
    Only for removed titles."""
    title = get_object_or_404(Title, pk=pk, tmdb_removed_on__isnull=False)
    if title.media_type == MediaType.MOVIE:
        raise Http404
    try:
        season = int(request.POST.get("season", ""))
        number = int(request.POST.get("episode", ""))
    except ValueError:
        season = number = -1
    name = request.POST.get("name", "").strip()[:255]
    back = f"{reverse('title_detail', args=[title.pk])}?season={max(season, 0)}#episodes-panel"
    if not (0 <= season <= 999 and 1 <= number <= 9999):
        messages.error(request, "Enter a season (0 or more) and an episode number (1 or more).")
        return redirect(back)
    episode, created = Episode.objects.get_or_create(
        title=title, season=season, episode=number, defaults={"name": name, "source": Episode.Source.MANUAL}
    )
    if not created:
        if name and not episode.name:
            episode.name = name
            episode.save(update_fields=["name"])
        messages.info(request, f"Season {season}, episode {number} is already there.")
    else:
        messages.success(request, f"Added season {season}, episode {number}.")
    tmdb_copies.forget_outlines(title)
    return redirect(back)


@login_required
def title_preview_episodes(request, media_type, tmdb_id):
    """title_episodes' counterpart for a not-yet-tracked preview title -
    same season-switch endpoint shape, just keyed by (media_type, tmdb_id)
    since there's no local Title row/pk yet. Lets the episode browser's
    season <select> work on the preview page the same way it does on a
    real title's own page."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()
    details = tmdb.get_full_details(_tmdb_kind(media_type), tmdb_id)
    context = {
        "title": None,
        "seasons": [],
        "season": None,
        "episodes": [],
        "season_avg_rating": None,
        "season_ratings": {},
        "preview_media_type": media_type,
        "preview_tmdb_id": tmdb_id,
        # episode_watched_button.html's first-watch popover needs a name
        # to show for a preview episode (no title.name to fall back to) -
        # same value title_preview's own display_name resolves to.
        "preview_name": details["name"] if details else None,
    }
    if details:
        anime_title = _preview_anime_title(details, tmdb_id) if media_type == "anime" else None
        context.update(_episode_panel_context(request, profile, None, tmdb_id, details, anime_title=anime_title))
    return render(request, "tracker/partials/title_episodes.html", context)


def _watched_button_template(request):
    """The watched-button popover fragment (title_mark_watched/
    title_unmark_watched/title_unmark_last_watched's HX-Request branches)
    is shared by two different trigger styles - the compact poster-card
    checkmark (grids) and title_detail's own header "Watched" pill - each
    with its own wrapper markup/positioning but the exact same menu
    panel (see watched_menu_panel.html). The menu's own POST buttons
    target "closest div.relative" (whichever wrapper is actually
    present), so HTMX's resolved HX-Target header tells us which one
    that was - the detail page's wrapper ids are both prefixed
    "watched-*-detail-" specifically so this can tell them apart, both
    for the already-watched popover and the never-watched first-watch
    popover (first_watch_menu_panel.html), which uses this same id
    contract on its own wrapper."""
    hx_target = request.headers.get("HX-Target", "")
    if hx_target.startswith("watched-popover-detail-") or hx_target.startswith("watched-btn-detail-"):
        return "tracker/partials/title_detail_watched_button.html"
    return "tracker/partials/poster_card_watched_button.html"


def _history_card_oob(request, profile, title):
    """Appended to an HTMX response body alongside the watched-button
    fragment so the detail page's "Your history" card (status + recent
    plays, see title_history_card.html) reflects a watch/unwatch
    immediately instead of going stale until a full reload. The progress
    card under the hero's buttons rides along, for the same reason."""
    return render_to_string(
        "tracker/partials/title_history_card.html",
        {**selectors.title_watch_history_context(profile, title), "oob": True},
        request=request,
    ) + _show_progress_oob(request, profile, title)


def _show_progress_context(profile, title):
    tmdb_id = title.external_ids.get("tmdb")
    details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id) if tmdb_id else None
    return {"show_progress": show_progress.build(profile, title, details), "title": title}


def _show_progress_oob(request, profile, title):
    if title.media_type == MediaType.MOVIE:
        return ""
    return render_to_string(
        "tracker/partials/title_progress_card.html",
        {**_show_progress_context(profile, title), "oob": True},
        request=request,
    )


def _watching_card_oob(request, profile, title):
    """Refresh the Dashboard Watching card after an episode watch action.
    Scoped to just this title (title_id=) rather than recomputing the
    whole Continue Watching list and picking one item back out of it -
    confirmed via django-silk that the unscoped version was a real
    contributor to episode_mark_watched's own query count. Skipped when the
    action came from a title page, which has no Watching card (htmx would
    log a missing-target error)."""
    if _from_title_page(request):
        return ""
    item = next(iter(selectors.continue_watching(profile, limit=None, title_id=title.pk)), None)
    if item is None:
        return ""
    return render_to_string(
        "tracker/partials/poster_card.html",
        {"title": title, "progress": item, "oob": True},
        request=request,
    )


@login_required
@require_POST
@live.changes("watch")
@_cache_only_click
def title_mark_watched(request, pk):
    """The quick "mark as watched" action, used by both the detail page's
    own header button (unwatched state) and the poster card action bar's
    watched button (HTMX, everywhere a poster card renders) - a plain,
    episode-less WatchEvent (same shape History/the activity feed already
    render as "watched <title>" with no episode). watched_at comes from
    _resolve_watched_at - "now" for a rewatch (the popover's own "Watched
    now" item, or any other caller that doesn't pass "when" at all), or
    the release date/a picked date for a genuinely first watch (see
    first_watch_menu_panel.html, the only place "when" varies). Always
    creates a new WatchEvent, a second click logs a rewatch - there's still no
    "unwatch" *here*; that's title_unmark_watched/title_unmark_last_watched,
    deliberately separate endpoints (see title_local_context's is_watched,
    and the poster card's own watched-button popover once selectors.title_watched
    is true) not a toggle baked into this one. The poster card's own watched button
    keeps this exact always-append behavior even once a title is watched
    (rewatch logging, now offered as an explicit popover menu item rather
    than a bare second click - see poster_card_watched_button.html) - only
    the detail page's dedicated header control gained real
    watched/unwatched toggle semantics."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    tmdb_media_type = tmdb.media_type_for(title)
    watched_at = _resolve_watched_at(request, lambda: _release_date_for(tmdb_media_type, title.external_ids.get("tmdb")))
    WatchEvent.objects.create(profile=profile, title=title, watched_at=watched_at)
    rewatches.recompute_is_rewatch(profile, title, None)
    completion.finish_movie_progress(profile, title)
    completion.sync_watchlist_removal(profile, title)
    recommendations.mark_title_watched(profile, title)
    if request.headers.get("HX-Request"):
        watch_count = selectors.plain_watch_count(profile, title)
        template = _watched_button_template(request)
        response = render(request, template, {"title": title, "watched": True, "watch_count": watch_count})
        if template == "tracker/partials/title_detail_watched_button.html":
            response.write(_history_card_oob(request, profile, title))
        return response
    return redirect("title_detail", pk=pk)


@login_required
@require_POST
@live.changes("watch")
def title_unmark_watched(request, pk):
    """The detail page's own header "Watched" control, once already
    watched - a genuine toggle, unlike title_mark_watched's other
    callers (the poster card action bar, the episode browser), which
    always log a fresh rewatch and never unmark. Also reused by the
    poster card watched-button popover's "Remove all watched history"
    action (HX-Request branch below), which needed the exact same
    behavior. Removes only the plain (episode-less) watch marks that
    same header button creates - a show's per-episode history from the
    episode browser is a separate, untouched concern. The header form
    confirms client-side first (see confirmModal() in title_detail.html);
    the popover's own menu item carries its own hx-confirm instead."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=True).delete()
    if request.headers.get("HX-Request"):
        template = _watched_button_template(request)
        if template == "tracker/partials/title_detail_watched_button.html" and (
            body := _unreleased_movie_unmarked_oob(request, profile, title)
        ) is not None:
            return HttpResponse(body + _history_card_oob(request, profile, title))
        response = render(
            request, template, {"title": title, "watched": selectors.title_watched(profile, title), "watch_count": 0}
        )
        if template == "tracker/partials/title_detail_watched_button.html":
            response.write(_history_card_oob(request, profile, title))
        return response
    return redirect("title_detail", pk=pk)


@login_required
@require_POST
@live.changes("watch")
def title_drop(request, pk):
    """The "Your history" card's "Drop" action (title_history_card.html) -
    records that a title was quit partway through instead of the only
    other option being to delete its WatchProgress row outright (the
    Dashboard Watching card's own "×"/remove_watch_progress, a separate,
    deliberately more destructive action). update_or_create rather than
    a plain filter().update() so dropping a title that never got an
    inferred WatchProgress row (e.g. mid-series import with no
    in-progress signal) still records it - current_episode/
    position_seconds stay whatever they already were (or unset, for a
    freshly created row), preserved for title_resume_watching."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    WatchProgress.objects.update_or_create(
        profile=profile, title=title, defaults={"status": WatchProgress.Status.DROPPED}
    )
    if request.headers.get("HX-Request"):
        # 0.208.2: Drop and Resume live in the hero's status button; its label and menu follow.
        return HttpResponse(
            render_to_string(
                "tracker/partials/title_history_card.html",
                selectors.title_watch_history_context(profile, title),
                request=request,
            )
            + _hero_watched_button_oob(request, profile, title)
        )
    return redirect("title_detail", pk=pk)


@login_required
@require_POST
@live.changes("watch")
def title_hold(request, pk):
    """The status menu's "Put on hold" (SPL-60): pauses a show to continue
    later. Only the status changes - current_episode, position and every
    watch stay, so title_resume_watching (or watching its next episode)
    carries on where it was."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or title.media_type == MediaType.MOVIE:
        raise Http404
    WatchProgress.objects.update_or_create(
        profile=profile, title=title, defaults={"status": WatchProgress.Status.ON_HOLD}
    )
    if request.headers.get("HX-Request"):
        return HttpResponse(
            render_to_string(
                "tracker/partials/title_history_card.html",
                selectors.title_watch_history_context(profile, title),
                request=request,
            )
            + _hero_watched_button_oob(request, profile, title)
        )
    return redirect("title_detail", pk=pk)


@login_required
def title_activity_you(request, pk):
    """The Activity tab's "You" view (0.208.2, mockups 47/48). ?after=<time>~<id>
    (the last row shown; 0.212.0, was ?offset=N, which skipped a play after a
    delete) is a "Show more" page: the next rows plus their own "Show more"; without
    it, the whole "Your history" card, fetched again after a play is
    removed from history so the numbers, chart and rows agree."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    from . import title_activity

    after = title_activity.parse_cursor(request.GET.get("after"))
    if after is not None:
        activity = selectors.title_activity_you(profile, title, after=after)
        if activity is None:
            return HttpResponse("")
        return render(request, "tracker/partials/title_activity_rows.html", {"title": title, "activity": activity})
    return render(request, "tracker/partials/title_history_card.html", selectors.title_watch_history_context(profile, title))


@login_required
def title_household(request, pk):
    """Lazy-loaded body of the title page's Household view (HTMX, fetched
    the first time the viewer opens it). 404s when the household UI isn't
    on offer at all - the same gate that decides the tab's label - so a
    single-profile or nobody-shares household has no such endpoint."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not selectors.household_enabled(profile):
        raise Http404
    household = selectors.title_household(profile, title)
    if request.GET.get("rail"):
        # The side column's short version (mockup 07): who is where, nothing to act on.
        return render(request, "tracker/partials/title_household_rail.html", {"title": title, "household": household})
    recommend = _recommend_context(profile, title)
    can_recommend = bool(recommend["other_profiles"]) or any(
        r["recommend"] and not r["is_you"] for r in household["rows"]
    )
    return render(
        request,
        "tracker/partials/title_household.html",
        {"title": title, "household": household, "can_recommend": can_recommend, **recommend},
    )


@login_required
@require_POST
@live.changes("watch")
def title_resume_watching(request, pk):
    """The "Your history" card's "Resume watching" action - the other
    half of title_drop (and of title_hold, SPL-60), only ever reachable
    from a Dropped or On hold title (see title_history_card.html), so
    there's always an existing WatchProgress row here to flip back to
    Watching rather than needing get_or_create. Its current_episode is
    kept, so it continues at the right episode."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    WatchProgress.objects.filter(
        profile=profile, title=title, status__in=[WatchProgress.Status.DROPPED, WatchProgress.Status.ON_HOLD]
    ).update(status=WatchProgress.Status.WATCHING, last_activity_at=timezone.now(), status_changed_at=timezone.now())
    if request.headers.get("HX-Request"):
        # 0.208.2: Drop and Resume live in the hero's status button; its label and menu follow.
        return HttpResponse(
            render_to_string(
                "tracker/partials/title_history_card.html",
                selectors.title_watch_history_context(profile, title),
                request=request,
            )
            + _hero_watched_button_oob(request, profile, title)
        )
    return redirect("title_detail", pk=pk)


@login_required
@require_POST
@live.changes("watch")
@_cache_only_click
def title_unmark_last_watched(request, pk):
    """The poster card watched-button popover's "Remove last watched" -
    undoes a single play instead of title_unmark_watched's "clear
    everything," letting a title logged several times step back one play
    at a time. Only reachable via the popover, which requires a
    WatchEvent to exist (see selectors.title_watched) but not necessarily
    a *plain* one (e.g. a show watched only through the episode browser) -
    so there may be nothing to delete here in practice, a no-op is
    harmless either way."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    last = (
        WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=True)
        .order_by("-watched_at")
        .first()
    )
    undo = None
    if last is not None:
        undo = undo_play.token_for(last)
        last.delete()
    watch_count = selectors.plain_watch_count(profile, title)
    if request.headers.get("HX-Request"):
        template = _watched_button_template(request)
        if template == "tracker/partials/title_detail_watched_button.html" and not watch_count and (
            body := _unreleased_movie_unmarked_oob(request, profile, title)
        ) is not None:
            return _with_play_undo(request, HttpResponse(body + _history_card_oob(request, profile, title)), undo, title.name)
        response = render(
            request,
            template,
            {"title": title, "watched": selectors.title_watched(profile, title), "watch_count": watch_count},
        )
        if template == "tracker/partials/title_detail_watched_button.html":
            response.write(_history_card_oob(request, profile, title))
        return _with_play_undo(request, response, undo, title.name)
    return redirect("title_detail", pk=pk)


@login_required
@require_POST
@live.changes("watch")
@_cache_only_click
def episode_mark_watched(request, pk, season, episode_number):
    """The episode browser's per-episode watched button, and the "Watch
    again" item in its own watched-state popover menu
    (episode_watched_menu_panel.html) - always a new WatchEvent, a second
    play logs a rewatch. The popover's other two items,
    episode_unmark_last_watched/episode_unmark_all_watched just below,
    are the reverse. Always an HTMX fragment - this button only ever
    appears inside title_episodes.html. watched_at comes from
    _resolve_watched_at - see title_mark_watched's own docstring; here
    the release date option is the episode's own air_date, read off the
    same already-fetched season_data used for ep_name below (no extra
    TMDB call either way)."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    ep_name = ""
    ep_air_date = None
    tmdb_id = title.external_ids.get("tmdb")
    if tmdb_id:
        season_data = tmdb.get_season_details(tmdb_id, season)
        if season_data:
            ep = next((e for e in season_data["episodes"] if e["episode_number"] == episode_number), None)
            if ep:
                ep_name = ep["name"]
                ep_air_date = _parse_tmdb_date(ep.get("air_date"))
    episode, _ = Episode.objects.get_or_create(
        title=title, season=season, episode=episode_number, defaults={"name": ep_name}
    )
    watched_at = _resolve_watched_at(request, lambda: ep_air_date)
    WatchEvent.objects.create(profile=profile, title=title, episode=episode, watched_at=watched_at)
    rewatches.recompute_is_rewatch(profile, title, episode)
    completion.sync_show_completion(profile, title, ensure_watching=True)
    completion.sync_watchlist_removal(profile, title)
    recommendations.mark_title_watched(profile, title)
    watch_count = WatchEvent.objects.filter(profile=profile, title=title, episode=episode).count()
    response = render(
        request,
        "tracker/partials/episode_watched_button.html",
        {
            "title": title,
            "season": season,
            "episode_number": episode_number,
            "watched": True,
            "watch_count": watch_count,
            "id_suffix": request.POST.get("id_suffix", ""),
            "preview_tmdb_id": None,
        },
    )
    # oob=0: the Dashboard hero (dashboard_top.html) reloads its own block
    # afterwards and has none of these targets, so it asks for none.
    if request.POST.get("oob") != "0":
        response.write(_history_card_oob(request, profile, title))
        response.write(_hero_watched_button_oob(request, profile, title))
        response.write(_watching_card_oob(request, profile, title))
    return _next_episode_trigger(request, response, profile, title)


def _next_episode_trigger(request, response, profile, title):
    """Tells the open episode list which row is next now (title_episodes.html
    listens for spool:next-episode and moves its data-next marker), after a
    single episode's button was marked or unmarked - that response only
    swaps the one button, so the amber row would otherwise stay where it
    was. key is "S-E", or "" when nothing is next. Only the title page has
    that list, so only a request from there gets it."""
    if not _from_title_page(request):
        return response
    nxt = _title_next_episode(profile, title)
    events = {}
    if response.get("HX-Trigger"):
        try:
            events = json.loads(response["HX-Trigger"])
        except ValueError:
            events = {response["HX-Trigger"]: None}
    events["spool:next-episode"] = {"title": title.pk, "key": f"{nxt['season']}-{nxt['episode']}" if nxt else ""}
    response["HX-Trigger"] = json.dumps(events)
    return response


def _episode_watched_button_response(request, profile, title, season, episode_number):
    """Shared tail of episode_unmark_last_watched/episode_unmark_all_watched -
    re-renders the button/popover off whatever's left for this episode
    (episode_mark_watched builds its own response directly instead, since
    it always knows the answer is watched=True without a query)."""
    watch_count = WatchEvent.objects.filter(
        profile=profile, title=title, episode__season=season, episode__episode=episode_number
    ).count()
    response = render(
        request,
        "tracker/partials/episode_watched_button.html",
        {
            "title": title,
            "season": season,
            "episode_number": episode_number,
            "watched": watch_count > 0,
            "watch_count": watch_count,
            "id_suffix": request.POST.get("id_suffix", ""),
            "preview_tmdb_id": None,
        },
    )
    response.write(_history_card_oob(request, profile, title))
    response.write(_hero_watched_button_oob(request, profile, title))
    response.write(_watching_card_oob(request, profile, title))
    return _next_episode_trigger(request, response, profile, title)


@login_required
@require_POST
@live.changes("watch")
@_cache_only_click
def episode_unmark_last_watched(request, pk, season, episode_number):
    """The episode watched popover's "Remove last watched" - undoes a
    single play of this one episode, the episode-scoped counterpart to
    title_unmark_last_watched. A no-op (nothing to delete) is harmless,
    same reasoning as that view."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    last = (
        WatchEvent.objects.filter(
            profile=profile, title=title, episode__season=season, episode__episode=episode_number
        )
        .order_by("-watched_at")
        .first()
    )
    undo = None
    if last is not None:
        undo = undo_play.token_for(last)
        last.delete()
    completion.sync_show_completion(profile, title)
    response = _episode_watched_button_response(request, profile, title, season, episode_number)
    return _with_play_undo(request, response, undo, f"{title.name} {episode_code(season, episode_number)}")


def _with_play_undo(request, response, token, name):
    """0.211.0: the toast after "Remove last watched", with Undo (undo_play.py)."""
    if token and request.headers.get("HX-Request") and response.status_code < 400:
        _add_trigger(response, "spool:undo-toast", {
            "message": f"Removed the last play of {name}",
            "url": reverse("restore_play"),
            "token": token,
        })
    return response


@login_required
@require_POST
def restore_play(request):
    """The Undo on that toast: the same play back (undo_play.restore). Only your own play.
    0.212.0: also History's group panel, where one token can hold up to 100 plays."""
    profile = Profile.objects.filter(user=request.user).first()
    try:
        events = undo_play.restore_any(request.POST.get("token", ""), profile)
    except undo_play.Refused as exc:
        mine = str(exc) != "not yours"
        return JsonResponse({"restored": False, "reason": "expired" if mine else "not yours"}, status=400 if mine else 403)
    titles = {e.title_id: e.title for e in events if e.episode_id}
    for title in titles.values():
        completion.sync_show_completion(profile, title)
    title_ids = {e.title_id for e in events}
    title_id = next(iter(title_ids)) if len(title_ids) == 1 else None
    return live.changed(
        JsonResponse({
            "restored": True, "title": title_id, "kinds": ["watch"],
            "message": "Play restored" if len(events) == 1 else f"{len(events)} plays restored",
        }),
        title=title_id, kinds=("watch",),
    )


@login_required
@require_POST
@live.changes("watch")
def episode_unmark_all_watched(request, pk, season, episode_number):
    """The episode watched popover's "Remove all watched history" - clears
    every play of this one episode, the episode-scoped counterpart to
    title_unmark_watched. Unlike that view (plain, episode-less events
    only), this only ever touches the one named episode - every other
    episode's history is untouched."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    WatchEvent.objects.filter(
        profile=profile, title=title, episode__season=season, episode__episode=episode_number
    ).delete()
    completion.sync_show_completion(profile, title)
    return _episode_watched_button_response(request, profile, title, season, episode_number)


def _mark_episodes_watched_bulk(profile, title, episode_specs):
    """Shared by title_mark_season_watched/title_mark_all_seasons_watched -
    episode_specs is an iterable of (season, episode_number, name) for
    every episode TMDB reports across whatever season(s) are being
    marked. Unlike episode_mark_watched's own single-tile button (always
    logs a fresh play, even on a title already fully watched), this only
    creates a WatchEvent for an episode with zero existing ones - "catch
    my watched status up to reality" rather than "log a rewatch of
    everything," which is what a season/whole-show bulk action actually
    means. Each newly-created event is a genuine first watch, so there's
    nothing for rewatches.recompute_is_rewatch to do (its default
    is_rewatch=False is already correct) - skipped entirely, unlike
    csv_import.py's own bulk path, which (unlike this one) can import an
    out-of-order historical watch that legitimately needs recomputing.
    Returns how many new plays were logged."""
    seasons_touched = {season for season, _, _ in episode_specs}
    already_watched = set(
        WatchEvent.objects.filter(
            profile=profile, title=title, episode__isnull=False, episode__season__in=seasons_touched
        ).values_list("episode__season", "episode__episode")
    )
    now = timezone.now()
    created = 0
    for season, episode_number, name in episode_specs:
        if (season, episode_number) in already_watched:
            continue
        episode, _ = Episode.objects.get_or_create(
            title=title, season=season, episode=episode_number, defaults={"name": name}
        )
        WatchEvent.objects.create(profile=profile, title=title, episode=episode, watched_at=now)
        created += 1
    if created:
        completion.sync_show_completion(profile, title, ensure_watching=True)
        completion.sync_watchlist_removal(profile, title)
        recommendations.mark_title_watched(profile, title)
    return created


def _rewatch_episodes_bulk(profile, title, episode_specs):
    """The rewatch counterpart to _mark_episodes_watched_bulk, shared by
    title_rewatch_season/title_rewatch_all_seasons - unlike that one
    (a catch-up, skips episodes that already have a play), this always
    logs a fresh play for every episode in episode_specs. Only ever
    offered once the scope in question (one season, or the whole show)
    is already fully watched (tv_watched_menu_panel.html's own
    show_completed/per-season gating), so every event created here is
    guaranteed to come chronologically after at least one earlier play
    of the same episode - is_rewatch is set directly at creation rather
    than needing rewatches.recompute_is_rewatch's own reordering check,
    which exists for imports that can arrive out of chronological order;
    this can't. Returns how many plays were logged (always
    len(episode_specs) - nothing is ever skipped)."""
    now = timezone.now()
    created = 0
    for season, episode_number, name in episode_specs:
        episode, _ = Episode.objects.get_or_create(
            title=title, season=season, episode=episode_number, defaults={"name": name}
        )
        WatchEvent.objects.create(profile=profile, title=title, episode=episode, watched_at=now, is_rewatch=True)
        created += 1
    if created:
        completion.sync_show_completion(profile, title, ensure_watching=True)
        completion.sync_watchlist_removal(profile, title)
        recommendations.mark_title_watched(profile, title)
    return created


def _season_cards_and_completion(profile, title, details):
    """The subset of season_cards/show_completed _episode_panel_context
    computes, factored out so a caller that only needs *that* (the hero
    watched button's own popover, _hero_watched_button_oob below) isn't
    forced to also pay for a get_season_details call resolving and
    fetching one particular season's full episode list - the rest of
    what that function builds, and nothing this one needs. Same
    get_tv_details-backed season_cards construction as
    _episode_panel_context, just without the season-list tail."""
    tmdb_id = title.external_ids.get("tmdb") if title else None
    number_of_seasons = details["number_of_seasons"] if details else None
    if not number_of_seasons:
        # 0.215.2: no season data (a title TMDB removed, without a copy) is no
        # reason to forget the status the person set - the button shows it.
        return {
            "season_cards": [],
            "show_completed": bool(profile and title) and WatchProgress.objects.filter(
                profile=profile, title=title, status=WatchProgress.Status.COMPLETED
            ).exists(),
        }
    tv_details = tmdb.get_tv_details(tmdb_id) if tmdb_id else None
    watched_counts_by_season = selectors.watched_episode_counts_by_season(profile, title) if profile and title else {}
    tv_seasons_by_number = {s["season_number"]: s for s in tv_details["seasons"]} if tv_details else {}
    season_cards = []
    for n in range(1, number_of_seasons + 1):
        tv_season = tv_seasons_by_number.get(n) or {}
        total_episodes = tv_season.get("episode_count") or 0
        watched_count = watched_counts_by_season.get(n, 0)
        if total_episodes:
            watched_count = min(watched_count, total_episodes)
        season_cards.append({"number": n, "total_episodes": total_episodes, "watched_count": watched_count})
    show_completed = (
        WatchProgress.objects.filter(profile=profile, title=title, status=WatchProgress.Status.COMPLETED).exists()
        if profile and title
        else False
    )
    return {"season_cards": season_cards, "show_completed": show_completed}


def _from_title_page(request):
    """True when an htmx request was sent from a title page (/titles/...)."""
    return urlparse(request.headers.get("HX-Current-URL", "")).path.startswith("/titles/")


def _hero_watched_button_oob(request, profile, title, episode_context=None):
    """Appended to an HTMX response body alongside the episode-panel/
    history-card fragments so the detail page's own hero "Watched"
    button (title_tv_watched_button.html, TV/anime only - a movie's own
    header button is always the direct hx-target of its own popover
    instead, so it never needs a second OOB update here) reflects a
    mark/unmark/rewatch immediately, regardless of whether the action
    was triggered from the hero's own popover or the episode browser's
    "Mark episodes" one further down - both change the exact same
    underlying watch state, so both need to keep this button in sync.

    episode_context, when the caller already has one
    (_render_episodes_panel always does, since it builds the full thing
    for its own primary response anyway), is reused instead of
    recomputing season_cards/show_completed a second time. Callers with
    only a single episode's worth of context (episode_mark_watched and
    friends) leave this None, so it's computed fresh here via
    _season_cards_and_completion rather than the full
    _episode_panel_context - deliberately avoids that function's own
    get_season_details call (resolving whatever season happens to be
    selected), which this button's own popover has no use for and which
    episode_mark_watched already made its own single such call to
    resolve the episode being toggled - see its own docstring."""
    if title.media_type == MediaType.MOVIE:
        return ""
    tmdb_id = title.external_ids.get("tmdb")
    details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id) if tmdb_id else None
    if episode_context is None:
        episode_context = _season_cards_and_completion(profile, title, details)
    # The tile's colour follows the progress card (green only when caught up
    # or finished), so it needs the same state the card is about to show.
    card = show_progress.build(profile, title, details)
    # The hero (its "Mark SxEy watched", and whether a show not started gets a
    # status button at all) only exists on the title page.
    from_title_page = _from_title_page(request)
    next_ep = _title_next_episode(profile, title) if from_title_page else None
    return render_to_string(
        "tracker/partials/title_tv_watched_button.html",
        {
            "title": title,
            "next_ep": next_ep,
            "watch_count": selectors.title_watch_count(profile, title),
            "progress_state": card["state"] if card else None,
            "progress": WatchProgress.objects.filter(profile=profile, title=title).first(),
            "show_completed": episode_context.get("show_completed", False),
            "season_cards": episode_context.get("season_cards", []),
            "oob": True,
        },
        request=request,
    ) + (
        # The hero's "Mark SxEy watched" button moves on to the next episode.
        # It only exists on the title page, so only a request from there gets it.
        render_to_string(
            "tracker/partials/title_next_ep_button.html",
            {"title": title, "next_ep": next_ep, "oob": True},
            request=request,
        )
        if from_title_page else ""
    )


def _render_episodes_panel(request, profile, title, force_season=None, details=None):
    """Shared tail of every action that leaves the episode browser open on
    the same title (mark/unmark, single episode or bulk season/show):
    builds fresh episode-panel context and re-renders title_episodes.html
    + the "Your history"/hero-watched-button OOB fragments. `details`
    lets a caller that already fetched TMDB's full details (e.g. to
    enumerate every season for a whole-show bulk action) pass it through
    instead of this re-fetching it."""
    tmdb_id = title.external_ids.get("tmdb")
    context = {
        "title": title,
        "seasons": [],
        "season": None,
        "episodes": [],
        "season_avg_rating": None,
        "season_ratings": {},
        "preview_tmdb_id": None,
    }
    if tmdb_id:
        if details is None:
            details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id)
        context.update(_episode_panel_context(request, profile, title, tmdb_id, details, force_season=force_season))
    response = render(request, "tracker/partials/title_episodes.html", context)
    response.write(_history_card_oob(request, profile, title))
    response.write(_hero_watched_button_oob(request, profile, title, context))
    return response


@login_required
@require_POST
@live.changes("watch")
def title_mark_season_watched(request, pk, season):
    """The episode browser's "Mark season watched" action - catches up
    every episode TMDB reports for this one season the profile hasn't
    already logged a play for, in a single request. Re-renders the
    episode panel pinned to this same season (force_season) rather than
    whatever _episode_panel_context would otherwise resolve from
    request.GET, which this POST doesn't carry.

    canon_only=1 (anime only - the "Mark episodes" popover's own second
    row) skips any episode Tenrai/AniFiller flags as filler or recap (see
    _apply_anime_filler_flags), so a catch-up only logs plays for the
    episodes that actually carry the story forward. A non-anime title or
    one with no filler data at all just marks every episode, same as
    without the flag - there's nothing to skip either way."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    canon_only = request.POST.get("canon_only") == "1"
    tmdb_id = title.external_ids.get("tmdb")
    details = None
    if tmdb_id:
        season_data = tmdb.get_season_details(tmdb_id, season)
        episodes = season_data["episodes"] if season_data else []
        if canon_only and title.media_type == MediaType.ANIME and episodes:
            tv_details = tmdb.get_tv_details(tmdb_id)
            _apply_anime_filler_flags(title, episodes, season, tv_details)
            episodes = [ep for ep in episodes if not ep.get("filler") and not ep.get("recap")]
        _mark_episodes_watched_bulk(
            profile, title, [(season, ep["episode_number"], ep.get("name") or "") for ep in episodes]
        )
        details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id)
    return _render_episodes_panel(request, profile, title, force_season=season, details=details)


@login_required
@require_POST
@live.changes("watch")
def title_unmark_season_watched(request, pk, season):
    """The episode browser's "Unmark season watched" - shown instead of
    "Mark season watched" once every episode in this season already has a
    play (season_fully_watched). The reverse of title_mark_season_watched:
    clears every play of every episode in this season only - other
    seasons and the title's own plain (episode-less) watch marks are
    untouched."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    WatchEvent.objects.filter(profile=profile, title=title, episode__season=season).delete()
    completion.sync_show_completion(profile, title)
    return _render_episodes_panel(request, profile, title, force_season=season)


@login_required
@require_POST
@live.changes("watch")
def title_mark_all_seasons_watched(request, pk):
    """The episode browser's "Mark all seasons watched" action -
    episode_mark_watched/title_mark_season_watched's whole-show version.
    One tmdb.get_season_details call per season (same N-calls-per-show
    pattern completion.py's own _backfill_episode_runtimes already
    uses) to get real episode names for every season, not just a
    TMDB-reported episode count with blank names - worth the extra
    calls since this is a deliberate, infrequent catch-up action, not a
    hot path.

    canon_only=1 - see title_mark_season_watched's own docstring; the
    same skip-filler/recap behavior, applied per season as it's fetched.
    tv_details (needed for _apply_anime_filler_flags' season-offset math)
    is fetched once up front and reused across every season, rather than
    once per season, since it doesn't vary by season."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    canon_only = request.POST.get("canon_only") == "1"
    tmdb_id = title.external_ids.get("tmdb")
    details = None
    if tmdb_id:
        details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id)
        number_of_seasons = details["number_of_seasons"] if details else 0
        is_anime = title.media_type == MediaType.ANIME
        tv_details = tmdb.get_tv_details(tmdb_id) if canon_only and is_anime else None
        episode_specs = []
        for season in range(1, (number_of_seasons or 0) + 1):
            season_data = tmdb.get_season_details(tmdb_id, season)
            if season_data:
                episodes = season_data["episodes"]
                if tv_details is not None and episodes:
                    _apply_anime_filler_flags(title, episodes, season, tv_details)
                    episodes = [ep for ep in episodes if not ep.get("filler") and not ep.get("recap")]
                episode_specs.extend((season, ep["episode_number"], ep.get("name") or "") for ep in episodes)
        _mark_episodes_watched_bulk(profile, title, episode_specs)
    return _render_episodes_panel(request, profile, title, details=details)


@login_required
@require_POST
@live.changes("watch")
def title_unmark_all_seasons_watched(request, pk):
    """The episode browser's "Unmark all watched" - shown instead of
    "Mark all watched" once the whole show is COMPLETED
    (show_completed). The reverse of title_mark_all_seasons_watched:
    clears every episode play across every season."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    WatchEvent.objects.filter(profile=profile, title=title, episode__isnull=False).delete()
    completion.sync_show_completion(profile, title)
    return _render_episodes_panel(request, profile, title)


@login_required
@require_POST
@live.changes("watch")
def title_rewatch_season(request, pk, season):
    """The hero "Watched" button's per-season "Watch again" action
    (tv_watched_menu_panel.html) - only ever offered once that season is
    already fully watched, so unlike title_mark_season_watched (a
    catch-up) this always logs a fresh play for every episode TMDB
    reports for the season, via _rewatch_episodes_bulk. Re-renders the
    episode panel pinned to this same season, same as
    title_mark_season_watched."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    tmdb_id = title.external_ids.get("tmdb")
    details = None
    if tmdb_id:
        season_data = tmdb.get_season_details(tmdb_id, season)
        episodes = season_data["episodes"] if season_data else []
        _rewatch_episodes_bulk(
            profile, title, [(season, ep["episode_number"], ep.get("name") or "") for ep in episodes]
        )
        details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id)
    return _render_episodes_panel(request, profile, title, force_season=season, details=details)


@login_required
@require_POST
@live.changes("watch")
def title_rewatch_all_seasons(request, pk):
    """The hero "Watched" button's whole-show "Watch all seasons again"
    action - only offered once show_completed - the rewatch counterpart
    to title_mark_all_seasons_watched, logging a fresh play for every
    episode of every season via _rewatch_episodes_bulk instead of only
    catching up gaps. Same per-season get_season_details enumeration as
    title_mark_all_seasons_watched, for the same reason (real episode
    names, not just a bare count)."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    tmdb_id = title.external_ids.get("tmdb")
    details = None
    if tmdb_id:
        details = tmdb.get_full_details(tmdb.media_type_for(title), tmdb_id)
        number_of_seasons = details["number_of_seasons"] if details else 0
        episode_specs = []
        for season in range(1, (number_of_seasons or 0) + 1):
            season_data = tmdb.get_season_details(tmdb_id, season)
            if season_data:
                episode_specs.extend(
                    (season, ep["episode_number"], ep.get("name") or "") for ep in season_data["episodes"]
                )
        _rewatch_episodes_bulk(profile, title, episode_specs)
    return _render_episodes_panel(request, profile, title, details=details)


@login_required
@require_POST
@live.changes("rating", "watch")
@_cache_only_click
def title_rate(request, pk):
    """Updates the most recent watch's rating if one exists, otherwise
    rating implies a watch (same as clicking a star on Trakt logs the
    watch too) and creates one."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    rating = request.POST.get("rating", "")
    if not (rating.isdigit() and 1 <= int(rating) <= 10):
        raise Http404
    rating = int(rating)
    latest_event = WatchEvent.objects.filter(profile=profile, title=title).order_by("-watched_at").first()
    if latest_event:
        latest_event.user_rating = rating
        latest_event.save(update_fields=["user_rating"])
    else:
        WatchEvent.objects.create(profile=profile, title=title, watched_at=timezone.now(), user_rating=rating)
        rewatches.recompute_is_rewatch(profile, title, None)
        recommendations.mark_title_watched(profile, title)
    completion.sync_watchlist_removal(profile, title)
    return _back_to_title(request, pk)


def _back_to_title(request, pk):
    """Back to the title page; the rating popup's own forms ask for it to
    stay open (open_rating) so one visit can rate the show and its seasons.
    0.211.0: the page's own forms post through htmx; that answer is empty and
    the page refreshes its rating blocks itself (tracker/live.py), the popup
    staying open."""
    if request.headers.get("HX-Request"):
        return HttpResponse(status=200)
    if request.POST.get("open_rating"):
        return redirect(f"{reverse('title_detail', args=[pk])}?rating=open")
    return redirect("title_detail", pk=pk)


@login_required
@require_POST
@live.changes("rating", "watch")
@_cache_only_click
def title_clear_rating(request, pk):
    """"Clear rating": takes this profile's score off the show - every watch
    of it that carries one. The watches themselves stay."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    WatchEvent.objects.filter(profile=profile, title=title, user_rating__isnull=False).update(user_rating=None)
    return _back_to_title(request, pk)


@login_required
@require_POST
@live.changes("rating", "watch")
def title_season_rate(request, pk, season):
    """A score for one season (the rating popup's "By season" list), or -
    with clear=1 - taking it off again. Independent of the show's own
    rating."""
    title = get_object_or_404(Title, pk=pk)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or title.media_type == MediaType.MOVIE:
        raise Http404
    if request.POST.get("clear"):
        SeasonRating.objects.filter(profile=profile, title=title, season=season).delete()
        return _back_to_title(request, pk)
    rating = request.POST.get("rating", "")
    if not (rating.isdigit() and 1 <= int(rating) <= 10):
        raise Http404
    SeasonRating.objects.update_or_create(profile=profile, title=title, season=season, defaults={"rating": int(rating)})
    return _back_to_title(request, pk)


@login_required
def title_preview(request, media_type, tmdb_id):
    """The click-through page for a Movies & TV / Anime discovery card -
    not backed by a local Title row (the user may never have watched it),
    so this is read-only against TMDB directly - marking watched or
    adding to any list are the only actions allowed to create the Title
    row. If a matching Title already exists (found this exact tmdb_id
    before, from a sync/import or an earlier watchlist-add here), that's
    the real page for it - redirect there instead of showing a second,
    library-blind copy of the same title."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    tmdb_kind = _tmdb_kind(media_type)
    # tmdb_kind constrains this to the same TMDB catalog media_type came
    # from - movie and tv ids are separate TMDB namespaces, so omitting
    # this could redirect to a same-numbered but unrelated title from the
    # other catalog (see discover_action_context's own docstring for a
    # live case this exact gap caused).
    existing = Title.objects.filter(external_ids_q({"tmdb": str(tmdb_id), "tmdb_kind": tmdb_kind})).first()
    if existing is not None:
        return redirect("title_detail", pk=existing.pk)

    profile = Profile.objects.filter(user=request.user).first()
    details = tmdb.get_full_details(tmdb_kind, tmdb_id)
    if details is None:
        raise Http404
    # Same parallelization as title_detail's own - see its comment for why
    # get_director stays out of the batch and sequential below, and why
    # api_key is resolved once up front rather than left to each call's
    # own DB read. episode_context/media_gallery_context also stay
    # sequential and outside the batch here too, for consistency with
    # title_detail, even though both happen to be DB-free in this view's
    # specific case (title=None for a not-yet-tracked preview short-
    # circuits every DB-touching branch either one has).
    api_key = instance_config.get_tmdb_api_key()
    with ThreadPoolExecutor(max_workers=3) as executor:
        cast_future = executor.submit(tmdb.get_credits, tmdb_kind, tmdb_id, limit=CAST_LIMIT, api_key=api_key)
        similar_future = executor.submit(tmdb.get_similar, tmdb_kind, tmdb_id, api_key=api_key)
        watch_providers_future = executor.submit(tmdb.get_watch_providers, tmdb_kind, tmdb_id, api_key=api_key)
        cast = cast_future.result()
        similar = similar_future.result()
        _stamp_genre_names(similar or [], api_key=api_key)
        watch_providers = watch_providers_future.result()
    directors = tmdb.get_directors(tmdb_kind, tmdb_id)
    # The crew reads the credits response just fetched (cached): no request of its own.
    crew = tmdb.get_crew(tmdb_kind, tmdb_id, api_key=api_key)
    director = directors[0] if directors else None
    # An untracked anime has no Title to hang its MyAnimeList lookups on -
    # _preview_anime_context stands one in (see _PreviewAnime).
    anime_context = _preview_anime_context(media_type, details, tmdb_id)
    anime_title = anime_context.get("preview_anime_title")
    episode_context = _episode_panel_context(request, profile, None, tmdb_id, details, anime_title=anime_title)
    media_gallery_context = _media_gallery_context(None, tmdb_kind, tmdb_id, api_key=api_key, mal_title=anime_title)
    preview_fanart = _preview_fanart_context(tmdb_kind, tmdb_id)
    preview_mdblist = _preview_mdblist_context(tmdb_kind, tmdb_id)
    context = {
        "profile": profile,
        "title": None,
        "poster_seed": tmdb_id,
        "details": details,
        "cast": cast,
        "similar": similar,
        "director": director,
        "directors": directors,
        "crew": crew or [],
        "watch_providers": watch_providers,
        "release_rows": _release_rows(details),
        "status_badge": tmdb.status_badge(details["status"]),
        "release_info": _release_info(details),
        "air_day": _air_day(details),
        "tmdb_pill": _tmdb_pill(details),
        # IMDb/RT/Metacritic/Trakt come from PreviewRatingsCache (TMDB kind
        # + id) - see _preview_mdblist_context.
        **preview_mdblist,
        **_content_warnings_context(profile, tmdb_kind, tmdb_id),
        **{k: v for k, v in anime_context.items() if k != "preview_anime_title"},
        "is_preview": True,
        "preview_media_type": media_type,
        "preview_tmdb_id": tmdb_id,
        # episode_watched_button.html's first-watch popover needs a name
        # to show for a preview episode (no title.name to fall back to) -
        # same value display_name below resolves to, under the naming
        # convention title_episodes.html's other preview_* vars use.
        "preview_name": details["name"],
        **_title_display(None, details, preview_fanart),
        "fanart_pending": bool(preview_fanart.get("fanart_pending")),
        "progress": None,
        "recent_events": [],
        "latest_rating": None,
        # Drives this page's own "Lists" card (every chip starts unfilled -
        # there's no local Title yet, so in_list_ids is always empty here;
        # see title_preview_add_to_list) as well as the "similar"/
        # "Collection" grids' discover_tile.html includes below, whose own
        # list-picker popovers are for those (also not-yet-tracked) titles.
        "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")) if profile else [],
        "in_list_ids": set(),
        **_preview_recommend_context(profile),
        "household_enabled": selectors.household_enabled(profile) if profile else False,
        **episode_context,
        **_collection_context(details),
        **media_gallery_context,
    }
    discover_items = context["similar"] + context["collection_parts"]
    if profile is not None and discover_items:
        context.update(selectors.discover_action_context(profile, discover_items))
    context["collection_watched"] = _collection_watched_count(context)
    context["list_main"] = _awaiting_release(media_type == "movie", details, 0)
    return render(request, "tracker/title_detail.html", context)


_EMPTY_DISCOVER_CONTEXT = {
    "discover_title_by_key": {},
    "discover_watched": {},
    "discover_watch_count": {},
    "discover_in_progress": {},
    "discover_list_membership": {},
    "discover_progress": {},
}


def _person_age(birthday_date, deathday_date):
    """Years as of today, or as of deathday when the person has one
    ("age at death" per the spec) - accounts for whether their birthday
    has occurred yet within the end year. Takes already-parsed dates
    (see _parse_tmdb_date) - person_detail parses birthday/deathday once
    and reuses the same date objects for this and for the template's own
    |date: formatting, rather than parsing the raw strings twice."""
    if birthday_date is None:
        return None
    end = deathday_date or timezone.localdate()
    return end.year - birthday_date.year - ((end.month, end.day) < (birthday_date.month, birthday_date.day))


# The person page's departments, in tab order: TMDB credit-list key, the tab
# label, and the singular name shown as a chip in the header.
PERSON_DEPARTMENTS = (
    ("acting", "Acting", "Actor"),
    ("directing", "Directing", "Director"),
    ("production", "Producing", "Producer"),
    ("writing", "Writing", "Writer"),
)
PERSON_KNOWN_FOR_COUNT = 6
# TMDB lists talk-show and archive appearances ("Self", "Himself") among a
# person's most popular credits; they are not what someone is known for.
_PERSON_SELF_ROLE_RE = re.compile(r"\b(self|himself|herself|themselves|archive footage|uncredited)\b", re.IGNORECASE)
# One click of "Add unwatched to a list" materialises at most this many titles
# that aren't in the library yet (each costs a TMDB lookup); run it again for
# the rest.
PERSON_ADD_LIMIT = 20


def _build_person_credits(credits):
    """One entry per title across every department (so a film they both
    acted in and produced is one tile, one count, one watch-time sum), each
    carrying the departments it appears under and the role they held there
    (character for acting, job for crew)."""
    by_key = {}
    for department, _label, _chip in PERSON_DEPARTMENTS:
        for credit in credits.get(department) or []:
            key = f"{credit['media_type']}:{credit['tmdb_id']}"
            entry = by_key.get(key)
            if entry is None:
                entry = {**credit, "key": key, "departments": [], "roles": []}
                by_key[key] = entry
            entry["departments"].append(department)
            role = credit.get("character") if department == "acting" else credit.get("job")
            if role and role not in entry["roles"]:
                entry["roles"].append(role)
    for entry in by_key.values():
        entry["role_label"] = ", ".join(entry["roles"])
        entry["popularity"] = entry.get("popularity") or 0
        entry["decade"] = int(entry["year"]) // 10 * 10 if entry.get("year") else None
    return list(by_key.values())


def _person_known_for(items):
    """Their six best-known titles: TMDB's popularity ranking over credits
    with a poster, skipping talk-show and archive appearances, preferring
    titles enough people have rated to be a fair signal and, for TV, a real
    run of episodes rather than a guest spot."""
    def is_real_role(item):
        if item["roles"] and all(_PERSON_SELF_ROLE_RE.search(r) for r in item["roles"]):
            return False
        # A one-or-two-episode guest spot isn't what a show is known for them by.
        return not (item["media_type"] == "tv" and 0 < (item.get("episode_count") or 0) < 4)

    for min_votes in (50, 0):
        pool = [i for i in items if i.get("poster_url") and i["vote_count"] >= min_votes and is_real_role(i)]
        if len(pool) >= 3 or min_votes == 0:
            break
    pool.sort(key=lambda i: (i["popularity"], i["vote_count"]), reverse=True)
    known = []
    for item in pool[:PERSON_KNOWN_FOR_COUNT]:
        character = item.get("character") if "acting" in item["departments"] else ""
        known.append({**item, "known_line": f"as {character}" if character else item["role_label"]})
    return known if len(known) >= 3 else []


def _person_career_years(items, watched_by_key):
    """Credits per release year, split into watched and not, as bar heights
    (percent of the busiest year) for the page's own bar chart."""
    counts = {}
    for item in items:
        if not item.get("year"):
            continue
        year = int(item["year"])
        bucket = counts.setdefault(year, [0, 0])
        bucket[0 if watched_by_key.get(item["key"]) else 1] += 1
    if not counts:
        return {"bars": [], "labels": []}
    first, last = min(counts), max(counts)
    busiest = max(sum(v) for v in counts.values())
    bars = []
    for year in range(first, last + 1):
        watched, unwatched = counts.get(year, (0, 0))
        bars.append(
            {
                "year": year, "watched": watched, "unwatched": unwatched, "total": watched + unwatched,
                "watched_pct": round(100 * watched / busiest, 1), "unwatched_pct": round(100 * unwatched / busiest, 1),
            }
        )
    span = last - first
    label_years = sorted({first + round(span * n / 4) for n in range(5)}) if span else [first]
    return {"bars": bars, "labels": label_years}


@login_required
def person_detail(request, person_id):
    """The click-through page for a cast/director credit on any movie,
    TV, or anime title page (title_detail.html's Cast row, shared by
    title_detail and title_preview, so this covers not-yet-tracked
    preview pages too) - bio/photo/filmography straight from TMDB, plus
    household watch stats (selectors.person_personal_stats) TMDB has no
    concept of. Read-only against TMDB, same as title_preview - no local
    row is ever created for a person.

    One header (portrait, departments, bio, actions, a stats card), their
    "Known for" titles, a credits-per-year chart and a single Filmography
    (tabs by department, watch/type filters, sorting and a grid/list switch
    all run in the browser - static/js/person-filmography.js) so a title
    appears once however many departments it is under. Queries do not grow
    with the number of credits: the library match is batched (see
    selectors.discover_action_context) and so are the stats and the
    in-progress details.

    get_person_details/get_person_credits are two independent TMDB
    endpoints - fired from one shared worker pool instead of one after
    another (confirmed via Silk profiling: ~900ms outside the DB on a
    cold cache, almost entirely these two sequential round trips), same
    ThreadPoolExecutor-per-request pattern title_detail already uses for
    its own independent TMDB calls. api_key resolved once here for the
    same reason title_detail's own comment explains - each call
    independently hitting InstanceConfig's own DB read from its own
    worker thread risks concurrent-SQLite-access errors. Credits for a
    person_id that turns out not to exist gets fetched anyway (wasted,
    rather than short-circuited by the details-is-None check below) -
    an acceptable trade against paying the two calls' full combined
    latency serially on every real, existing person instead."""
    api_key = instance_config.get_tmdb_api_key()
    with ThreadPoolExecutor(max_workers=2) as executor:
        details_future = executor.submit(tmdb.get_person_details, person_id, api_key=api_key)
        credits_future = executor.submit(tmdb.get_person_credits, person_id, api_key=api_key)
        details = details_future.result()
        credits = credits_future.result()
    if details is None:
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()

    items = _build_person_credits(credits)
    action_context = (
        selectors.discover_action_context(profile, items) if profile and items else _EMPTY_DISCOVER_CONTEXT
    )
    stats = selectors.person_personal_stats(profile, items, action_context) if profile else None
    progress_details = selectors.person_in_progress_details(profile, action_context) if profile and items else {}
    watched_by_key = action_context["discover_watched"]

    for item in items:
        item["watched"] = bool(watched_by_key.get(item["key"]))
        item["in_progress"] = bool(action_context["discover_in_progress"].get(item["key"]))
        item["progress"] = progress_details.get(item["key"])
    items.sort(key=lambda i: i["release_date"] or "", reverse=True)

    # Tabs and header chips: only departments they actually have credits in,
    # busiest first for the chips (the tabs keep a fixed order).
    departments = []
    for key, label, chip in PERSON_DEPARTMENTS:
        in_department = [i for i in items if key in i["departments"]]
        if in_department:
            departments.append(
                {
                    "key": key, "label": label, "chip": chip, "total": len(in_department),
                    "watched": sum(1 for i in in_department if i["watched"]),
                }
            )
    for department in departments:
        department["pct"] = round(100 * department["watched"] / department["total"]) if department["total"] else 0
    chips = [d["chip"] for d in sorted(departments, key=lambda d: -d["total"])]

    known_for = _person_known_for(items)
    backdrop_posters = [
        i["poster_url"] for i in sorted(items, key=lambda i: (i["popularity"], i["vote_count"]), reverse=True)
        if i.get("poster_url")
    ][:7]

    birthday_date = _parse_tmdb_date(details.get("birthday"))
    deathday_date = _parse_tmdb_date(details.get("deathday"))

    decades = []
    for item in items:
        if not decades or decades[-1]["decade"] != item["decade"]:
            decades.append({"decade": item["decade"], "label": f"{item['decade']}s" if item["decade"] else "Undated"})
        item["decade_label"] = decades[-1]["label"]

    # "2026, Commander Vale" under each poster (mockup 21): the year and their first role.
    for item in items:
        item["person_caption"] = ", ".join(str(x) for x in (item.get("year"), (item["roles"] or [""])[0]) if x) if item["roles"] else ""
    decade_counts = Counter(i["decade_label"] for i in items if i.get("decade"))
    busiest = decade_counts.most_common(1)[0][0] if decade_counts else ""

    watched_total = sum(1 for i in items if i["watched"])
    context = {
        "busiest_decade": busiest,
        "often_with": _person_often_works_with(details.get("name") or "", action_context["discover_title_by_key"].values()),
        "profile": profile,
        "person": details,
        "chips": chips,
        "departments": departments,
        "birthday_date": birthday_date,
        "deathday_date": deathday_date,
        "age": _person_age(birthday_date, deathday_date),
        "stats": stats,
        "watched_total": watched_total,
        "watched_pct": round(100 * watched_total / len(items)) if items else 0,
        "credit_total": len(items),
        "credit_cap": tmdb.CREDIT_CAP,
        "known_for": known_for,
        "backdrop_posters": backdrop_posters,
        "career": _person_career_years(items, watched_by_key),
        "credits": items,
        # discover_tile.html's own list-picker popover needs this regardless
        # of whether a given tile has a matched local Title yet - same
        # context key title_detail's "similar" grid and title_preview both
        # already provide it under.
        "my_lists": list(WatchList.objects.filter(profile=profile).order_by("name")) if profile else [],
        "unwatched_count": sum(1 for i in items if not i["watched"]),
        **action_context,
    }
    return render(request, "tracker/person_detail.html", context)


def _person_often_works_with(name, titles, limit=8):
    """The person page's "Often works with" (mockup 21), from local data only:
    the cast and directors stored on this person's titles that are in the
    library, counted per name; only people on two or more of them. No photos
    (only names are stored); each links to a people search. [] when the
    library holds too few of their titles to say."""
    counts = Counter()
    seen_titles = 0
    for title in titles:
        if title is None:
            continue
        seen_titles += 1
        names = {n for n in [*(title.cast or []), *(title.directors or [])] if isinstance(n, str) and n and n != name}
        counts.update(names)
    rows = [{"name": n, "count": c} for n, c in counts.most_common() if c >= 2][:limit]
    return rows if seen_titles >= 2 else []


def _person_unwatched_credits(request, person_id):
    """(profile, credits, action_context) for the person page's two
    "unwatched" actions: this person's released credits that the profile
    hasn't watched. Unreleased titles are left out - there is nothing to
    pick or watch yet."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    credits = tmdb.get_person_credits(person_id, api_key=instance_config.get_tmdb_api_key())
    items = _build_person_credits(credits)
    action_context = selectors.discover_action_context(profile, items) if items else _EMPTY_DISCOVER_CONTEXT
    today = timezone.localdate().isoformat()
    unwatched = [
        i for i in items
        if not action_context["discover_watched"].get(i["key"]) and i.get("release_date") and i["release_date"] <= today
    ]
    return profile, unwatched, action_context


@login_required
def person_pick_unwatched(request, person_id):
    """"Pick something unwatched" on the person page: Surprise me, limited
    to this person's released credits you haven't watched. Goes to the
    title's own page when it is already in the library, else to its TMDB
    preview page (nothing is created just by looking)."""
    _profile, unwatched, action_context = _person_unwatched_credits(request, person_id)
    if not unwatched:
        messages.info(request, "You've watched everything of theirs that's out.")
        return redirect("person_detail", person_id=person_id)
    picked = random.choice(unwatched)
    local = action_context["discover_title_by_key"].get(picked["key"])
    if local is not None:
        return redirect("title_detail", pk=local.pk)
    return redirect("title_preview", media_type=picked["media_type"], tmdb_id=picked["tmdb_id"])


@login_required
@require_POST
def person_add_unwatched(request, person_id):
    """"Add unwatched to a list" on the person page: puts this person's
    released, unwatched credits on one of your lists. Titles not in the
    library yet are looked up on TMDB first (_get_or_create_preview_title),
    so a single click handles at most PERSON_ADD_LIMIT of those; the message
    says when there is more to add."""
    profile, unwatched, action_context = _person_unwatched_credits(request, person_id)
    watchlist = get_object_or_404(WatchList, pk=request.POST.get("list_id"))
    if not watchlist.can_edit(profile):
        raise Http404
    on_list = set(WatchListItem.objects.filter(watchlist=watchlist).values_list("title_id", flat=True))
    position = (WatchListItem.objects.filter(watchlist=watchlist).aggregate(Max("position"))["position__max"] or 0)
    added = 0
    added_titles = []
    looked_up = 0
    left_over = 0
    for item in unwatched:
        title = action_context["discover_title_by_key"].get(item["key"])
        if title is None:
            if looked_up >= PERSON_ADD_LIMIT:
                left_over += 1
                continue
            looked_up += 1
            title = _get_or_create_preview_title(item["media_type"], item["tmdb_id"])
            if title is None:
                continue
        if title.pk in on_list:
            continue
        position += 1
        WatchListItem.objects.create(watchlist=watchlist, title=title, position=position, added_by=profile)
        on_list.add(title.pk)
        added += 1
        added_titles.append(title)
    list_alerts.note_added(watchlist, profile, added_titles)
    if added:
        message = f"Added {added} title{'s' if added != 1 else ''} to {watchlist.name}."
        if left_over:
            message += f" {left_over} more to add - run it again."
        messages.success(request, message)
    elif left_over:
        messages.info(request, "Nothing could be added right now - try again in a moment.")
    else:
        messages.info(request, f"Everything of theirs you haven't watched is already on {watchlist.name}.")
    return redirect("person_detail", person_id=person_id)


def _get_or_create_preview_title(media_type, tmdb_id):
    """get-or-create the local Title for a TMDB preview id (same shape as
    trakt.py/simkl.py's own get-or-create, just keyed off an id we already
    have instead of a name+year search) - shared by every action a
    not-yet-tracked discover/preview card can trigger (watchlist-add,
    mark watched, add to any list), so a title only ever gets materialized
    once regardless of which action the user clicks first. Returns None
    if TMDB has nothing for this id.

    Matches tmdb_kind alongside tmdb id (see discover_action_context's
    docstring) - without it, materializing e.g. a tv preview whose id
    happens to collide with an unrelated movie's would silently reuse
    that movie's Title row instead of creating the real one. media_type
    is "movie"/"tv"/"anime" (see _tmdb_kind) - tmdb_kind (the real TMDB
    catalog, "anime" folded back to "tv") is what's stored/matched in
    external_ids, while media_type itself decides local classification,
    so an anime preview materializes as MediaType.ANIME (the filler-badge/
    MAL-enrichment code below is gated on exactly that - see
    _apply_anime_filler_flags/_anime_mal_context) rather than a plain
    MediaType.TV that code never looks at."""
    tmdb_kind = _tmdb_kind(media_type)
    title = Title.objects.filter(external_ids_q({"tmdb": str(tmdb_id), "tmdb_kind": tmdb_kind})).first()
    if title is not None:
        return title
    details = tmdb.get_full_details(tmdb_kind, tmdb_id)
    if details is None:
        return None
    media_type_for_title = {"movie": MediaType.MOVIE, "anime": MediaType.ANIME}.get(media_type, MediaType.TV)
    title = Title.objects.create(
        media_type=media_type_for_title,
        name=details["name"],
        year=int(details["year"]) if details["year"] else 0,
        poster_url=details["poster_url"] or "",
        external_ids={"tmdb": str(tmdb_id), "tmdb_kind": tmdb_kind},
    )
    attach_genres(title, details["genres"])
    attach_reports_metadata(title, tmdb.get_reports_metadata(tmdb_kind, tmdb_id, details))
    return title


@login_required
@require_POST
def title_preview_add_to_watchlist(request, media_type, tmdb_id):
    """The preview page's one write action - materialize the Title, then
    drop it on the profile's auto-managed Watchlist (get-or-created by
    name, flagged is_watchlist=True on creation so completion.py's
    sync_watchlist_removal can find it later) and hand off to the real
    detail page, where the fuller add-to-any-list UI lives."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404

    title = _get_or_create_preview_title(media_type, tmdb_id)
    if title is None:
        raise Http404



    watchlist = ensure_watchlist(profile)
    WatchListItem.objects.get_or_create(watchlist=watchlist, title=title)
    return redirect("title_detail", pk=title.pk)


@login_required
@require_POST
@live.changes("watch", title_from=None)
def title_preview_mark_watched(request, media_type, tmdb_id):
    """The Discover grid's watched button (HTMX, no local Title row yet)
    AND the preview page's own header "Mark as Watched" popover (a plain
    form post, each menu item its own name="when" submit button rather
    than HTMX - previously the preview page only offered "Add to
    Watchlist", with no independent way to log a watch for something
    you'd already seen elsewhere) - materializes the title (see
    _get_or_create_preview_title), then behaves exactly like
    title_mark_watched from then on, including watched_at resolution
    (see _resolve_watched_at). HTMX gets the fragment back in place; a
    plain post redirects to the real detail page, same as
    title_preview_add_to_watchlist."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    title = _get_or_create_preview_title(media_type, tmdb_id)
    if title is None:
        raise Http404
    watched_at = _resolve_watched_at(request, lambda: _release_date_for(_tmdb_kind(media_type), tmdb_id))
    WatchEvent.objects.create(profile=profile, title=title, watched_at=watched_at)
    rewatches.recompute_is_rewatch(profile, title, None)
    completion.finish_movie_progress(profile, title)
    completion.sync_watchlist_removal(profile, title)
    recommendations.mark_title_watched(profile, title)
    if request.headers.get("HX-Request"):
        watch_count = selectors.plain_watch_count(profile, title)
        return render(
            request,
            "tracker/partials/poster_card_watched_button.html",
            {"title": title, "watched": True, "watch_count": watch_count},
        )
    return redirect("title_detail", pk=title.pk)


@login_required
@require_POST
@live.changes("watch", title_from=None)
def title_preview_episode_mark_watched(request, media_type, tmdb_id, season, episode_number):
    """The episode browser's per-episode watched button on a not-yet-
    tracked preview title - materializes the Title (see
    _get_or_create_preview_title), then behaves exactly like
    episode_mark_watched from then on. Mirrors title_preview_mark_watched's
    own contract for the header's whole-title button; unlike that one,
    always responds with the HTMX fragment (this button only ever renders
    inside title_episodes.html, itself only ever HTMX-swapped)."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    title = _get_or_create_preview_title(media_type, tmdb_id)
    if title is None:
        raise Http404
    ep_name = ""
    ep_air_date = None
    season_data = tmdb.get_season_details(tmdb_id, season)
    if season_data:
        ep = next((e for e in season_data["episodes"] if e["episode_number"] == episode_number), None)
        if ep:
            ep_name = ep["name"]
            ep_air_date = _parse_tmdb_date(ep.get("air_date"))
    episode, _ = Episode.objects.get_or_create(
        title=title, season=season, episode=episode_number, defaults={"name": ep_name}
    )
    watched_at = _resolve_watched_at(request, lambda: ep_air_date)
    WatchEvent.objects.create(profile=profile, title=title, episode=episode, watched_at=watched_at)
    rewatches.recompute_is_rewatch(profile, title, episode)
    completion.sync_show_completion(profile, title, ensure_watching=True)
    completion.sync_watchlist_removal(profile, title)
    recommendations.mark_title_watched(profile, title)
    watch_count = WatchEvent.objects.filter(profile=profile, title=title, episode=episode).count()
    return render(
        request,
        "tracker/partials/episode_watched_button.html",
        {
            "title": title,
            "season": season,
            "episode_number": episode_number,
            "watched": True,
            "watch_count": watch_count,
            "id_suffix": request.POST.get("id_suffix", ""),
        },
    )


@login_required
@require_POST
@live.changes("watch", title_from=None)
def title_preview_mark_season_watched(request, media_type, tmdb_id, season):
    """Preview counterpart of title_mark_season_watched (the "Mark
    episodes" popover's own catch-up row, now also offered on a
    not-yet-tracked title's episode browser) - materializes the Title
    (see _get_or_create_preview_title), then delegates straight to that
    view's own bulk-catch-up logic, which re-renders the episode panel
    keyed off the now-real title.pk (upgrading the rest of the popover -
    canon-only row, unmark reverses, per-episode buttons - to their
    normal tracked-title behavior in the same swap)."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    title = _get_or_create_preview_title(media_type, tmdb_id)
    if title is None:
        raise Http404
    return title_mark_season_watched(request, title.pk, season)


@login_required
@require_POST
@live.changes("watch", title_from=None)
def title_preview_mark_all_seasons_watched(request, media_type, tmdb_id):
    """Preview counterpart of title_mark_all_seasons_watched - see
    title_preview_mark_season_watched's own docstring."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    title = _get_or_create_preview_title(media_type, tmdb_id)
    if title is None:
        raise Http404
    return title_mark_all_seasons_watched(request, title.pk)


@login_required
@require_POST
@live.changes("list", title_from=None)
def title_preview_add_to_list(request, media_type, tmdb_id, list_id):
    """The Discover grid's list-picker popover's first click on a
    not-yet-tracked title - materializes it, adds it to the chosen list,
    then hands back the *standard* poster_card_list_popover.html fragment
    (now keyed to a real title.pk). Every subsequent click in that same
    popover flows through the ordinary add_to_list/remove_from_list
    endpoints - this one only ever needs to handle "add", never "remove",
    since a title that didn't exist a moment ago can't already be on any
    list yet.

    Also the preview page's own "Lists" card (a plain, non-HTMX form,
    same as the rest of that card) - not just the Discover grid's HTMX
    popover - so a non-HTMX request instead redirects to the now-real
    title_detail page, same as title_preview_add_to_watchlist already
    does."""
    if media_type not in ("movie", "tv", "anime"):
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = get_object_or_404(WatchList, pk=list_id)
    if profile is None or not watchlist.can_edit(profile):
        raise Http404
    title = _get_or_create_preview_title(media_type, tmdb_id)
    if title is None:
        raise Http404
    _item, created = WatchListItem.objects.get_or_create(watchlist=watchlist, title=title, defaults={"added_by": profile})
    if created:
        list_alerts.note_added(watchlist, profile, [title])
    if not request.headers.get("HX-Request"):
        return redirect("title_detail", pk=title.pk)
    return _render_poster_actions(request, profile, title)


def _season_lengths(details):
    """{season: episode count} from TMDB's show details, for telling whether
    a run that crosses into the next season skipped anything."""
    return {s["season_number"]: s.get("episode_count") for s in (details or {}).get("seasons") or [] if s.get("season_number") is not None}


def group_episodes_label(codes, season_lengths):
    """The closed group tile's line under the title (0.212.0, mockup 53).

    codes: the group's distinct (season, episode) pairs. A range ("S1E4 to
    E7", "S1E12 to S2E2") only when every episode in it is in the group;
    across seasons that needs the season's length, so without it the
    episodes are named instead: "S1E4, E6, E9", "S1E4, E6, E9 and 2 more"."""
    codes = sorted(set(codes))
    if not codes:
        return ""
    if len(codes) == 1:
        return episode_code(*codes[0])

    def follows(a, b):
        if a[0] == b[0]:
            return b[1] == a[1] + 1
        return b[0] == a[0] + 1 and b[1] == 1 and season_lengths.get(a[0]) == a[1]

    (s1, e1), (s2, e2) = codes[0], codes[-1]
    if all(follows(a, b) for a, b in zip(codes, codes[1:])):
        return f"S{s1}E{e1} to E{e2}" if s1 == s2 else f"S{s1}E{e1} to S{s2}E{e2}"
    named, season = [], None
    for s, e in codes[:3]:
        named.append(f"E{e}" if s == season else f"S{s}E{e}")
        season = s
    label = ", ".join(named)
    return f"{label} and {len(codes) - 3} more" if len(codes) > 3 else label


def _build_episode_group(title, run):
    """The group-card dict shape built by _group_consecutive_episodes
    (a fresh grouping of a day's events) - only min/max-by-episode and a sum, neither of which cares about
    run's own ordering."""
    episodes = [e.episode for e in run]
    first_by_ep = min(episodes, key=lambda e: (e.season, e.episode))
    last_by_ep = max(episodes, key=lambda e: (e.season, e.episode))
    total_minutes = sum((e.episode.runtime_minutes or e.title.runtime_minutes or 0) for e in run)
    # Same real-total/real-finale check selectors.episode_totals_for_group
    # already does for the Activity feed's own watched_group - kept in
    # sync here so a binge (including a bulk "mark all seasons watched"
    # catch-up, which logs every episode with the exact same timestamp
    # and so groups the same way any other same-day run does) reads the
    # same "Series Completed" vs. plain episode-count way in History as
    # it already does in Activity. See that function's own docstring for
    # why this checks *this group's own* last episode against the show's
    # real finale rather than "is the show fully watched right now" -
    # the latter used to retroactively mark every past History entry for
    # a show "Series Completed" the moment it was eventually finished.
    tmdb_id = (title.external_ids or {}).get("tmdb")
    details = tmdb.get_tv_details(tmdb_id) if tmdb_id else None
    total_episodes, completed_season, completed_series = selectors.episode_totals_for_group(
        title, (last_by_ep.season, last_by_ep.episode), details=details or {}  # {}: never a second lookup
    )
    # Watched order, ties by id (a bulk mark gives every play one time): the
    # panel lists them in this order (0.212.0).
    timeline = sorted(run, key=lambda e: (e.watched_at, e.id))
    codes = [(e.season, e.episode) for e in episodes]
    distinct = len(set(codes))
    count = len(run)
    return {
        "is_group": True,
        "event_ids": ",".join(str(e.id) for e in timeline),
        "title": title,
        "count": count,
        "range_label": f"S{first_by_ep.season}E{first_by_ep.episode}–S{last_by_ep.season}E{last_by_ep.episode}",
        "episodes_label": group_episodes_label(codes, _season_lengths(details)),
        # "4 episodes", or "4 plays" when one episode is in it twice.
        "button_label": f"{count} episodes" if distinct == count else f"{count} plays",
        "total_duration": selectors.format_duration(total_minutes) if total_minutes else None,
        "total_episodes": total_episodes,
        "season": last_by_ep.season,
        "completed_season": completed_season,
        "completed_series": completed_series,
        "events": run,
        "timeline_events": timeline,
        # A sync writes a whole session's episodes in one batch, so in
        # practice a group is either all-one-source or none - a set (not
        # "does the group have a single common source") just means a
        # mixed group (e.g. one episode later re-logged manually, or two
        # different providers' histories overlapping) still shows every
        # marker that applies instead of silently dropping one. Sorted so
        # template rendering order is stable across requests.
        "sync_sources": sorted({e.source for e in run if e.source}),
    }


def _group_consecutive_episodes(events):
    """Collapses a run of consecutive (adjacent in the day's own order,
    same title) episode watches into one group card instead of N near-
    identical poster tiles - same idea as
    selectors._group_consecutive_watches uses for the Activity feed,
    just shaped for WatchEvent objects/template cards here instead of
    that feed's dict items. Movies and single episodes pass through
    unchanged."""
    grouped = []
    i = 0
    while i < len(events):
        event = events[i]
        if event.episode is None:
            grouped.append(event)
            i += 1
            continue
        run = [event]
        j = i + 1
        while j < len(events) and events[j].episode is not None and events[j].title_id == event.title_id:
            run.append(events[j])
            j += 1
        grouped.append(_build_episode_group(run[0].title, run) if len(run) > 1 else event)
        i = j
    return grouped


def _group_history_by_day(events):
    """Mirrors the mockup's groupHistByDate() — events must already be
    ordered by watched_at (either direction; date only moves monotonically
    along that ordering, so groupby's adjacency requirement still holds)."""
    groups = []
    for day, items in groupby(events, key=lambda e: timezone.localtime(e.watched_at).date()):
        items = list(items)
        movie_count = sum(1 for e in items if e.title.media_type == MediaType.MOVIE)
        # Same episode-then-title runtime fallback _build_episode_group
        # already uses for a single group's own total - here summed
        # across the whole day (movies included) instead of one run.
        total_minutes = sum((e.episode.runtime_minutes if e.episode else None) or e.title.runtime_minutes or 0 for e in items)
        groups.append(
            {
                "date": day,
                "items": _group_consecutive_episodes(items),
                "movie_count": movie_count,
                "episode_count": len(items) - movie_count,
                "total_duration": selectors.format_duration(total_minutes) if total_minutes else None,
            }
        )
    return groups


def _paginate_history_by_day(events, page_number, descending):
    """Paginates History by calendar date, not by tile or raw WatchEvent
    row - a "page" is HISTORY_DATES_PER_PAGE dates' worth of history,
    however many tiles that turns out to be (a heavy binge day next to
    several quiet ones is still just as many *dates*, so pages stay
    predictable in a way row/tile counts weren't - see CHANGELOG for the
    tile-starved-page bug this replaced).

    Two queries instead of loading every matching WatchEvent into memory
    to group-then-paginate: first the distinct watched dates (one row
    per day, not per event - cheap even across years of history) to
    figure out which page's worth of *dates* to show, then only the
    events actually falling on those specific dates. events is the
    filtered-but-unordered queryset (type/period/title/search already
    applied by the caller) - ordering is set here rather than by the
    caller, since a SELECT DISTINCT's ORDER BY must be one of the
    selected expressions (the distinct-dates query selects the
    TruncDate'd day, not the raw watched_at the final event fetch orders
    by)."""
    order_prefix = "-" if descending else ""
    dates_qs = (
        events.annotate(day=TruncDate("watched_at"))
        .values_list("day", flat=True)
        .distinct()
        .order_by(f"{order_prefix}day")
    )
    date_page = Paginator(dates_qs, HISTORY_DATES_PER_PAGE).get_page(page_number)
    page_dates = list(date_page.object_list)
    page_events = (
        events.filter(watched_at__date__in=page_dates)
        .select_related("title", "episode")
        .order_by(f"{order_prefix}watched_at", f"{order_prefix}id")
    )
    return date_page, _group_history_by_day(list(page_events))


def _time_format_str(profile):
    return "H:i" if profile and profile.time_format == Profile.TimeFormat.H24 else "g:i A"


def _history_context(request, profile):
    type_filter = request.GET.get("type", "all")
    period = request.GET.get("period", "all") if request.GET.get("period") in HISTORY_PERIODS else "all"
    sort = request.GET.get("sort") if request.GET.get("sort") in HISTORY_SORTS else "new"
    query = request.GET.get("q", "").strip()
    # Set from the poster card watched-button popover's "View history
    # plays" link (?title=<pk>) - narrows History down to just that one
    # title instead of the profile's whole history. title_filter is the
    # actual Title (not just the id) so history.html can show what it's
    # filtered to and offer a way to clear it.
    show_status = request.GET.get("show_status", "")
    if show_status not in HISTORY_SHOW_STATUSES:
        show_status = ""
    title_id = request.GET.get("title", "")
    title_filter = Title.objects.filter(pk=title_id).first() if title_id.isdigit() else None
    # ?month=YYYY-MM, from a month under the heatmap (History's or Stats'): that local month only.
    month_filter = None
    try:
        y, m = map(int, request.GET.get("month", "").split("-"))
        month_filter = date(y, m, 1)
    except (TypeError, ValueError):
        pass
    grouped_by_watch_count = sort in ("most_watched", "least_watched")

    page_obj = None
    day_groups = []
    title_rows = []
    if profile is not None:
        events = WatchEvent.objects.filter(profile=profile)
        if type_filter in (MediaType.MOVIE, MediaType.TV, MediaType.ANIME):
            events = events.filter(title__media_type=type_filter)
        elif type_filter == "shows":  # TV and anime together (Stats' "See all")
            events = events.filter(title__media_type__in=(MediaType.TV, MediaType.ANIME))
        if title_filter is not None:
            events = events.filter(title=title_filter)
        if month_filter is not None:
            from datetime import datetime as _datetime, time as _time

            month_end = (month_filter.replace(day=28) + timedelta(days=4)).replace(day=1)
            events = events.filter(
                watched_at__gte=timezone.make_aware(_datetime.combine(month_filter, _time.min)),
                watched_at__lt=timezone.make_aware(_datetime.combine(month_end, _time.min)),
            )
        if query:
            events = events.filter(title__name__icontains=query)
        if show_status:
            # SPL-60: "Show status" - the shows set On hold (or Dropped),
            # so a paused show can be found again.
            events = events.filter(title_id__in=WatchProgress.objects.filter(
                profile=profile, status=show_status).values("title_id"))

        now = timezone.now()
        today_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
        if period == "today":
            events = events.filter(watched_at__gte=today_start)
        elif period == "yesterday":
            events = events.filter(watched_at__gte=today_start - timedelta(days=1), watched_at__lt=today_start)
        elif period in ("7", "30", "365"):
            events = events.filter(watched_at__gte=now - timedelta(days=int(period)))

        if grouped_by_watch_count:
            rows = (
                events.values("title_id")
                .annotate(watch_count=Count("id"), last_watched_at=Max("watched_at"))
                .order_by("-watch_count" if sort == "most_watched" else "watch_count", "-last_watched_at")
            )
            page_obj = Paginator(rows, HISTORY_PAGE_SIZE).get_page(request.GET.get("page"))
            titles_by_id = Title.objects.in_bulk([r["title_id"] for r in page_obj.object_list])
            title_rows = [
                {"title": titles_by_id[r["title_id"]], "watch_count": r["watch_count"], "last_watched_at": r["last_watched_at"]}
                for r in page_obj.object_list
                if r["title_id"] in titles_by_id
            ]
        else:
            page_obj, day_groups = _paginate_history_by_day(events, request.GET.get("page"), descending=sort == "new")

    query_without_page = request.GET.copy()
    query_without_page.pop("page", None)

    return {
        "profile": profile,
        "page_obj": page_obj,
        "day_groups": day_groups,
        "title_rows": title_rows,
        "grouped_by_watch_count": grouped_by_watch_count,
        "type_filter": type_filter,
        "period": period,
        "sort": sort,
        "query": query,
        "title_filter": title_filter,
        "month_filter": month_filter,
        "show_status": show_status,
        "status_titles_without_plays": (
            list(
                Title.objects.filter(
                    id__in=WatchProgress.objects.filter(profile=profile, status=show_status).values("title_id")
                ).exclude(id__in=WatchEvent.objects.filter(profile=profile).values("title_id")).order_by("name")[:50]
            )
            if show_status and profile is not None else []
        ),
        "history_filters_active": (period != "all") + (sort != "new") + bool(show_status),
        "base_query": query_without_page.urlencode(),
        "time_format_str": _time_format_str(profile),
    }


@login_required
def history(request, profile_id=None):
    """profile_id is only present on member_history's URL - viewing
    another household profile's history read-only (no bulk-select/delete,
    see history.html's is_own_history gate). history_bulk_delete always
    operates on the request's own profile regardless, so it's harmless
    even if that gate were somehow bypassed.

    Two different HTMX targets hit this same view: the toolbar's own
    form/the drawer's Period+Sort selects (type/search/period/sort
    changes) target #history-page and need the toolbar re-rendered too -
    otherwise the Filters button's own active-filter dot and the type
    toggle's checked state go stale after a change, since only the
    results below them would otherwise be swapped. Pagination/bulk-
    delete (which never change type/period/sort) target #history-content
    directly and only need the results themselves back."""
    target, is_own = _resolve_stats_profile(request, profile_id)
    context = _history_context(request, target)
    context["is_own_history"] = is_own
    if not is_own and target is not None:
        context["vh"] = viewing.header(request, "history", Profile.objects.filter(user=request.user).first(), target)
    context["history_base_url"] = reverse("history") if is_own or target is None else reverse("member_history", args=[target.pk])
    hx_target = request.headers.get("HX-Target") or ""
    if hx_target == "history-page":
        template = "tracker/partials/history_toolbar_and_content.html"
    elif request.headers.get("HX-Request"):
        template = "tracker/partials/history_content.html"
    else:
        template = "tracker/history.html"
    return render(request, template, context)


def _resync_completion_after_history_delete(profile, title_ids):
    """Re-validates WatchProgress for every title a History deletion just
    touched - completion.sync_show_completion downgrades/deletes a stale
    COMPLETED row once the profile's own watched-episode count no longer
    supports it, same as resync_completed_profiles's own nightly pass,
    just triggered immediately instead of waiting for that. Without this,
    deleting a bulk-marked show's entire History left its WatchProgress
    row COMPLETED forever - confirmed as a real reported case: the show
    kept showing in Up Next/Calendar (both scoped to "any WatchProgress
    row for this title", not just WATCHING - see selectors.up_next's own
    docstring) as if still being watched, with History showing nothing at
    all for it. A no-op for a movie or a title with no tmdb_id (sync_show_
    completion's own early-return guards)."""
    for title in Title.objects.filter(pk__in=title_ids):
        completion.sync_show_completion(profile, title)


@login_required
@require_POST
@live.changes("watch", title_from=None)
def history_bulk_delete(request):
    """Deletes multiple WatchEvents at once from History's multi-select
    bar. Checkbox values are either a single event id or (for a collapsed
    binge-group tile) a comma-joined list of every event id in that group,
    so a plain `request.POST.getlist` needs a further comma-split/flatten
    before filtering - see history_group_tile.html's checkbox `value`."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is not None:
        event_ids = {
            int(part)
            for raw in request.POST.getlist("event_ids")
            for part in raw.split(",")
            if part.strip().isdigit()
        }
        touched_title_ids = set(
            WatchEvent.objects.filter(profile=profile, pk__in=event_ids).values_list("title_id", flat=True)
        )
        WatchEvent.objects.filter(profile=profile, pk__in=event_ids).delete()
        _resync_completion_after_history_delete(profile, touched_title_ids)
    context = _history_context(request, profile)
    # Always your own: the group panels need the remove URL (0.212.0).
    context["is_own_history"] = True
    return render(request, "tracker/partials/history_content.html", context)


HISTORY_PANEL_FIRST = 8  # 0.212.0: a group panel shows 8 episodes, then "Show N more"
HISTORY_PANEL_STEP = 40  # and very big groups load 40 at a time


def _ids_in_order(raw, limit=5000):
    ids, seen = [], set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) not in seen:
            seen.add(int(part))
            ids.append(int(part))
            if len(ids) >= limit:
                break
    return ids


def _group_panel_rows(events, title, viewer, is_own, network=False):
    """One row per play for History's group panel (0.212.0): the episode's
    picture, name and code. Names and pictures come from the Episode row and
    TMDB's cached season data; network=True (the panel's second request) may
    ask TMDB for what isn't cached. Returns (rows, missing)."""
    tmdb_id = (title.external_ids or {}).get("tmdb")
    seasons = sorted({e.episode.season for e in events if e.episode_id})
    eps, backdrop = {}, None
    missing = False
    if tmdb_id:
        def lookup():
            nonlocal backdrop
            for s in seasons:
                for ep in (tmdb.get_season_details(tmdb_id, s) or {}).get("episodes") or []:
                    eps[(s, ep.get("episode_number"))] = ep
            backdrop = (tmdb.get_tv_details(tmdb_id) or {}).get("backdrop_url")

        if network:
            lookup()
        else:
            with tmdb.cache_only() as misses:
                lookup()
            missing = bool(misses)
    if not backdrop:
        backdrop = TitleFanartCache.objects.filter(title=title).exclude(backdrop_url="").values_list("backdrop_url", flat=True).first() or None
    unwatched = set()
    if not is_own and viewer is not None:
        ep_ids = {e.episode_id for e in events if e.episode_id}
        seen = set(WatchEvent.objects.filter(profile=viewer, episode_id__in=ep_ids).values_list("episode_id", flat=True))
        unwatched = ep_ids - seen
    rows = []
    for e in events:
        ep = e.episode
        tmdb_ep = eps.get((ep.season, ep.episode)) or {}
        code = episode_code(ep.season, ep.episode)
        name = ep.name or tmdb_ep.get("name") or ""
        still = tmdb_ep.get("still_url")
        rows.append({
            "event": e,
            "code": code,
            "name": name or f"Episode {ep.episode}",
            "still": still,
            "backdrop": None if still else backdrop,
            "blur": bool(still) and ep.pk in unwatched,
            "season": ep.season,
            "episode": ep.episode,
        })
    return rows, missing


@login_required
@require_POST
def history_group_panel(request, profile_id=None):
    """History's group panel (0.212.0, mockup 53), loaded when it opens.
    POST ids=<the plays, in watched order>: the head and the first 8 rows.
    part=rows: only the rows for these ids ("Show N more", 40 at a time).
    fill=1: the same rows again, with what TMDB's cache didn't have yet.
    A POST because a whole show marked at once is hundreds of ids, too long
    for a URL; nothing is changed. Another profile's plays: read-only."""
    target, is_own = _resolve_stats_profile(request, profile_id)
    if target is None:
        raise Http404
    ids = _ids_in_order(request.POST.get("ids"))
    part = request.POST.get("part", "")
    fill = request.POST.get("fill") == "1"
    found = {
        e.pk: e
        for e in WatchEvent.objects.filter(profile=target, pk__in=ids, episode__isnull=False).select_related("title", "episode")
    }
    events = [found[i] for i in ids if i in found]
    if not events:
        return HttpResponse("")
    title = events[0].title
    events = [e for e in events if e.title_id == title.pk]
    shown = events if part == "rows" or fill else events[:HISTORY_PANEL_FIRST]
    viewer = target if is_own else Profile.objects.filter(user=request.user).first()
    rows, missing = _group_panel_rows(shown[:HISTORY_PANEL_STEP] if part == "rows" else shown, title, viewer, is_own, network=fill)
    context = {
        "title": title,
        "rows": rows,
        "is_own_history": is_own,
        "time_format_str": _time_format_str(target),
        "missing": missing and not fill,
    }
    if part == "rows" or fill:
        response = render(request, "tracker/partials/history_group_rows.html", context)
        if missing and not fill:
            response["X-Spool-Missing"] = "1"
        return response
    times = sorted(e.watched_at for e in events)
    rest = len(events) - len(shown)
    context.update({
        "count": len(events),
        "first_time": times[0],
        "last_time": times[-1],
        "rest": rest,
        "more": min(rest, HISTORY_PANEL_STEP),
        "can_undo_all": len(events) <= undo_play.MAX_MANY,
    })
    return render(request, "tracker/partials/history_group_panel.html", context)


@login_required
@require_POST
@live.changes("watch", title_from=None)
def history_group_remove(request):
    """Removes plays from History's group panel (0.212.0): one (no question
    first) or the whole group ("Remove all", asked first). Answers with the
    toast and, for up to 100 plays, an Undo token (in the body: a header
    that long is not safe behind a proxy). The page then fetches History
    again for the tile, the day and the rail."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    ids = _ids_in_order(request.POST.get("ids"))
    events = list(
        WatchEvent.objects.filter(profile=profile, pk__in=ids).select_related("title", "episode").prefetch_related("push_records")
    )
    if not events:
        return JsonResponse({"removed": 0, "message": "", "undo": None})
    token = undo_play.token_for_many(events)
    titles = {e.title_id: e.title for e in events}
    WatchEvent.objects.filter(pk__in=[e.pk for e in events]).delete()
    _resync_completion_after_history_delete(profile, list(titles))
    if len(events) == 1:
        e = events[0]
        what = episode_code(e.episode.season, e.episode.episode) if e.episode_id else e.title.name
        message = f"Removed {what} from your history"
    else:
        name = events[0].title.name if len(titles) == 1 else "these titles"
        message = f"Removed {len(events)} plays of {name} from your history"
    return JsonResponse({
        "removed": len(events),
        "message": message,
        "undo": {"url": reverse("restore_play"), "token": token} if token else None,
    })


CALENDAR_TYPES = {"movie": MediaType.MOVIE, "tv": MediaType.TV, "anime": MediaType.ANIME}
# How far back the sidebar's agenda list looks for already-passed releases,
# so a weekly show doesn't just vanish from it the moment its release time
# ticks by - it stays visible for a while, same idea as History does for
# anything you've already watched.
AGENDA_LOOKBACK_DAYS = 30
CALENDAR_FEED_TTL = 15 * 60


@login_required
def calendar_view(request):
    profile = Profile.objects.filter(user=request.user).first()
    type_filter = request.GET.get("type", "all")
    source_filter = request.GET.get("source") if request.GET.get("source") in ("watching", "watchlist") else "all"
    media_type = CALENDAR_TYPES.get(type_filter)

    today = timezone.localdate()
    try:
        year, month = map(int, request.GET.get("month", "").split("-"))
        base_date = date(year, month, 1)
    except (ValueError, TypeError):
        base_date = today.replace(day=1)

    prev_month = (base_date - timedelta(days=1)).replace(day=1)
    next_month = (base_date.replace(day=28) + timedelta(days=4)).replace(day=1)

    context = {
        "profile": profile,
        "current_month_label": base_date.strftime("%B %Y"),
        "current_month_param": base_date.strftime("%Y-%m"),
        "prev_month_param": prev_month.strftime("%Y-%m"),
        "next_month_param": next_month.strftime("%Y-%m"),
        "prev_month_label": prev_month.strftime("%B"),
        "next_month_label": next_month.strftime("%B"),
        "type_filter": type_filter,
        "source_filter": source_filter,
        "today": today,
        "grid": [],
        "agenda": [],
        # Drives calendar_main.html's own out-of-band re-render of the
        # month switcher now living in calendar.html's filter row - see
        # that template's comment for why.
        "is_htmx_partial": bool(request.headers.get("HX-Request")),
        # calendar_sidebar.html's own TVmaze-exact-time display (see
        # release_sync.py) - same profile-preference pattern
        # history_tile.html already uses.
        "time_format_str": _time_format_str(profile),
    }
    weeks = calendar_stdlib.Calendar(firstweekday=0).monthdatescalendar(base_date.year, base_date.month)
    # The page itself is just the shell (tabs, filters, month switcher): the month grid and
    # the agenda load right after it from this same view as an htmx request, and the
    # skeleton holds as many week rows as the month will have.
    shell_only = not request.headers.get("HX-Request")
    context["skeleton_rows"] = range(len(weeks))
    if profile is not None and not shell_only:
        # The grid is scoped to the specific month being viewed (not just
        # "upcoming from now") so navigating to a past month still shows
        # its releases, instead of every past month rendering blank.
        month_start = timezone.make_aware(timezone.datetime.combine(base_date, timezone.datetime.min.time()))
        month_end = timezone.make_aware(timezone.datetime.combine(next_month, timezone.datetime.min.time()))
        month_releases = list(
            selectors.calendar_releases(profile, media_type, source_filter, start=month_start, end=month_end)
        )
        by_date = {}
        for rs in month_releases:
            by_date.setdefault(timezone.localtime(rs.release_date).date(), []).append(rs)

        grid = []
        for week in weeks:
            row = []
            for d in week:
                day_items = by_date.get(d, [])
                row.append(
                    {
                        "date": d,
                        "in_month": d.month == base_date.month,
                        "is_today": d == today,
                        "items": day_items[:3],
                        "more_count": max(0, len(day_items) - 3),
                    }
                )
            grid.append(row)

        featured, queue = selectors.ready_to_watch_queue(profile)
        agenda_releases = list(
            selectors.calendar_releases(
                profile, media_type, source_filter, start=timezone.now() - timedelta(days=AGENDA_LOOKBACK_DAYS)
            )
        )
        agenda_groups = [
            {"date": day, "items": list(items)}
            for day, items in groupby(agenda_releases, key=lambda r: timezone.localtime(r.release_date).date())
        ]
        context.update(
            {"grid": grid, "agenda_groups": agenda_groups, "featured": featured, "queue": queue}
        )
        # Q13: "Nothing coming up" is about the viewer's own titles. When the
        # agenda only holds titles from other people's shared lists, the empty
        # state shows and those releases stay listed under it.
        unfiltered = (type_filter or "all") == "all" and (source_filter or "all") == "all"
        context["agenda_only_shared"] = unfiltered and bool(agenda_releases) and not selectors.own_title_ids(
            profile, {rs.title_id for rs in agenda_releases}
        )

    hx_target = request.headers.get("HX-Target")
    if hx_target == "cal-main":
        template = "tracker/partials/calendar_main.html"
    elif request.headers.get("HX-Request"):
        template = "tracker/partials/calendar_body.html"
    else:
        template = "tracker/calendar.html"
        # Mockup 08 leads with My schedule; it opens first once the plan is on.
        context["schedule_on"] = bool(profile) and SchedulePlan.objects.filter(profile=profile, enabled=True).exists()
    return render(request, template, context)


def _dispatch_release_sync_safely(timeout=2.0):
    """Same short-timeout background-thread dispatch as
    _dispatch_sync_task_safely, just for sync_release_schedules - which
    takes no per-profile argument (it's instance-wide, see its own
    docstring), so that helper's args=[profile_id] doesn't fit here."""
    def _dispatch():
        try:
            tasks.sync_release_schedules.apply_async(retry=False)
        except Exception:
            logging.getLogger(__name__).exception("Background dispatch of sync_release_schedules failed")

    thread = threading.Thread(target=_dispatch, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        logging.getLogger(__name__).warning(
            "Dispatch of sync_release_schedules did not complete within %ss; abandoning it for this request "
            "(the nightly beat sync will still pick it up)",
            timeout,
        )


@login_required
@require_POST
def calendar_refresh_releases(request):
    """The Calendar page's manual refresh button - kicks off the same
    household-wide release sync the nightly beat job runs, instead of
    waiting for it. Fire-and-forget like every other manual "sync now"
    action (see _dispatch_sync_task_safely) - the button's own Alpine
    state gives the click immediate feedback, this response carries no
    fresh data of its own (the sync runs on a worker, not in this
    request), so there's nothing here worth rendering."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    _dispatch_release_sync_safely()
    return HttpResponse(status=204)


def _calendar_feed_url(request, profile):
    token = profile.get_or_create_calendar_feed_token()
    return request.build_absolute_uri(reverse("calendar_feed", args=[token]))


def _calendar_subscribe_panel_context(request, profile):
    return {"feed_url": _calendar_feed_url(request, profile)}


@login_required
def calendar_subscribe_panel(request):
    """Calendar page's "Subscribe" dropdown contents - lazily mints this
    profile's feed token on first open (see
    Profile.get_or_create_calendar_feed_token) rather than at profile
    creation, same as every other self-service token in this app."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    return render(request, "tracker/partials/calendar_subscribe_panel.html", _calendar_subscribe_panel_context(request, profile))


@login_required
@require_POST
def calendar_feed_regenerate(request):
    """Rotates this profile's feed URL - the old one 404s the moment
    this returns (see Profile.regenerate_calendar_feed_token), same
    contract as regenerate_api_token."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    profile.regenerate_calendar_feed_token()
    messages.success(request, "New calendar feed URL generated - update it wherever you'd subscribed before.")
    return render(request, "tracker/partials/calendar_subscribe_panel.html", _calendar_subscribe_panel_context(request, profile))


def calendar_feed(request, token):
    """The actual .ics subscription endpoint a calendar app polls - no
    @login_required, deliberately: an external app fetching this
    periodically has no Spool session to send, so the token in the URL
    itself stands in for login (same "the secret in the URL is the
    auth" shape as a webcal:// feed from any other service). Scoped to
    exactly what that profile's own in-app Calendar (type=all,
    source=all) shows them - a subscription has no notion of "this
    month" the way the page's own grid does, so this is everything from
    a short lookback through however far out ReleaseSchedule reaches,
    same default window selectors.calendar_releases itself uses for the
    agenda sidebar when start/end aren't given."""
    profile = get_object_or_404(Profile, calendar_feed_token=token)
    base_url = request.build_absolute_uri("/").rstrip("/")
    # Calendar apps poll every few minutes to hours and each poll would
    # otherwise run the calendar query. Keyed by token, so regenerating
    # the token orphans the old entry; base_url is in the key since it's
    # baked into the body. The token is hashed because the key gets logged
    # when the cache is unreachable, and the token is the feed's secret.
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    body = selectors._cache_get_or_set(
        f"ical:{token_hash}:{base_url}",
        CALENDAR_FEED_TTL,
        lambda: ical.build_feed(
            profile,
            selectors.calendar_releases(
                profile, media_type=None, source="all", start=timezone.now() - timedelta(days=AGENDA_LOOKBACK_DAYS)
            ),
            base_url=base_url,
        ),
    )
    etag = '"%s"' % hashlib.md5(body.encode()).hexdigest()
    if request.headers.get("If-None-Match") == etag:
        response = HttpResponse(status=304)
    else:
        response = HttpResponse(body, content_type="text/calendar; charset=utf-8")
        response["Content-Disposition"] = 'inline; filename="spool-calendar.ics"'
    response["ETag"] = etag
    response["Cache-Control"] = f"private, max-age={CALENDAR_FEED_TTL}"
    return response


LIST_PERIODS = {"today", "yesterday", "7", "30", "365"}
LIST_SORTS = {"manual", "added_new", "added_old", "name", "year", "time_left"}
LIST_PAGE_SIZE = 60  # tiles per page - a list view was previously loaded/sliced in full in Python regardless of size


@login_required
def lists(request):
    profile = Profile.objects.filter(user=request.user).first()
    context = {"profile": profile}
    if profile is not None:
        watchlists = list(selectors.visible_lists(profile))
        # In Python, not a DB filter - JSONField list-containment lookups
        # (__contains) aren't supported on the SQLite dev-fallback the way
        # they are on Postgres, and this is a small, already-fetched,
        # unpaginated per-household list of lists to begin with, so
        # there's no real cost to narrowing it here instead.
        all_tags = sorted({tag for wl in watchlists for tag in wl.tags})
        selected_tag = request.GET.get("tag", "")
        if selected_tag:
            watchlists = [wl for wl in watchlists if selected_tag in wl.tags]
        # Q23: "My order" is your Watchlist first, then natural name order.
        watchlists.sort(key=selectors.list_order_key(profile))
        # Mockup 09: a shared list shows who has added to it (real added_by, owner
        # first); the header counts the shared ones; "Added lately" is the newest
        # distinct titles across every list shown.
        profiles_by_id = {p.pk: p for p in Profile.objects.all()}
        for wl in watchlists:
            members = []
            if wl.is_shared:
                for pid in [wl.profile_id] + [item.added_by_id for item in wl.items.all()]:
                    person = profiles_by_id.get(pid)
                    if person and person not in members:
                        members.append(person)
            wl.members = members if len(members) > 1 else []
        added_lately, seen = [], set()
        for item in (
            WatchListItem.objects.filter(watchlist__in=watchlists)
            .select_related("title").prefetch_related("title__genres").order_by("-added_at", "-pk")[:40]
        ):
            if item.title_id not in seen:
                seen.add(item.title_id)
                added_lately.append(item.title)
            if len(added_lately) == 7:
                break
        context.update({
            "watchlists": watchlists, "all_tags": all_tags, "selected_tag": selected_tag,
            "shared_count": sum(1 for wl in watchlists if wl.is_shared),
            # Q12: only your own, still empty Watchlist: its card stays, with the
            # "No lists yet" invitation under it.
            "only_empty_watchlist": (
                len(watchlists) == 1 and watchlists[0].is_watchlist
                and watchlists[0].profile_id == profile.pk and not watchlists[0].items.all()
                and not selected_tag
            ),
            "added_lately": added_lately if len(added_lately) >= 4 else [],
        })
    return render(request, "tracker/lists.html", context)


@login_required
def list_stats_view(request, list_id):
    """The list page's stats strip (composition, time to watch, progress), asked for after
    the page; ?tiles= are the page's tile ids, whose runtime / time-left line comes back
    out-of-band (a show's needs TMDB's episode counts, so it can't be in the first paint)."""
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = _get_visible_list_or_404(profile, list_id)
    titles = [item.title for item in watchlist.items.select_related("title")]
    infos = list_stats.title_infos(profile, titles)
    tile_ids = {int(i) for i in request.GET.get("tiles", "").split(",") if i.isdigit()}
    by_id = {t.pk: t for t in titles}
    summary = list_stats.summarize(titles, infos)
    if not summary.get("empty"):
        summary["done_by"] = list_stats.done_by(profile, summary.get("left_minutes"))
        total_typed = sum(t["minutes"] for t in summary["by_type"]) or 1
        for t in summary["by_type"]:
            t["share"] = round(t["minutes"] * 1000 / total_typed)
    return render(
        request,
        "tracker/partials/list_stats_response.html",
        {
            "watchlist": watchlist,
            "can_edit": watchlist.can_edit(profile),
            "s": summary,
            "tile_times": {pk: list_stats.tile_text(by_id[pk], infos.get(pk)) for pk in tile_ids if pk in by_id},
            "tile_progress": {
                pk: pct for pk, pct in list_stats.progress_from_infos(infos).items() if pk in tile_ids
            },
        },
    )


def _get_visible_list_or_404(profile, list_id):
    watchlist = get_object_or_404(WatchList.objects.select_related("profile"), pk=list_id)
    if profile is None or not (watchlist.profile_id == profile.id or watchlist.is_shared):
        raise Http404
    return watchlist


def _list_tile_context(profile, items):
    """Each list tile's time / time-left caption and, for a show you've started,
    its progress line (cache only)."""
    times, progress = list_stats.tile_texts_and_progress(profile, [item.title for item in items])
    return {"list_times": times, "list_progress": progress}


def _list_detail_context(request, watchlist, profile):
    """type/period/sort mirror History's own filter shape (_history_context)
    but scoped to what makes sense for a list: period narrows by added_at
    (a list item has no watch date of its own), and sort adds a manual
    drag-order option on top of History's added/name/year choices. Drag-
    reordering (list_detail_items.html, views.reorder_list) is only offered
    when the view is fully unfiltered - narrowing to a subset makes
    "where does this item's new position put it" ambiguous relative to
    whatever's hidden, so can_reorder gates the drag handles off outside
    that state rather than trying to resolve it."""
    type_filter = request.GET.get("type", "all")
    period = request.GET.get("period", "all") if request.GET.get("period") in LIST_PERIODS else "all"
    sort = request.GET.get("sort") if request.GET.get("sort") in LIST_SORTS else "manual"
    hide_watched = request.GET.get("hide_watched") == "1"
    q = request.GET.get("q", "").strip()[:100]

    items = watchlist.items.select_related("title", "added_by").prefetch_related("title__ratings")
    if q:
        # Q11: "Search this list" narrows the list's own titles by name.
        from . import search_text

        items = items.filter(Q(title__name__icontains=q) | Q(title__search_name__icontains=search_text.normalize(q)))
    if type_filter in (MediaType.MOVIE, MediaType.TV, MediaType.ANIME):
        items = items.filter(title__media_type=type_filter)
    if hide_watched:
        # Watched = a movie with a watch, or a show marked completed (what the tile's check means).
        items = items.exclude(
            Q(title__media_type=MediaType.MOVIE, title_id__in=WatchEvent.objects.filter(profile=profile).values("title_id"))
            | Q(title_id__in=WatchProgress.objects.filter(profile=profile, status=WatchProgress.Status.COMPLETED).values("title_id"))
        )

    now = timezone.now()
    today_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        items = items.filter(added_at__gte=today_start)
    elif period == "yesterday":
        items = items.filter(added_at__gte=today_start - timedelta(days=1), added_at__lt=today_start)
    elif period in ("7", "30", "365"):
        items = items.filter(added_at__gte=now - timedelta(days=int(period)))

    sort_field = {"added_new": "-added_at", "added_old": "added_at", "name": "title__name", "year": "-title__year"}.get(sort)
    items = items.order_by(sort_field) if sort_field else items
    if sort == "time_left":
        # Needs every item's time left (TMDB's episode counts for the shows, cached after the first time).
        items = list(items)
        infos = list_stats.title_infos(profile, [item.title for item in items])
        order = {t.pk: n for n, t in enumerate(list_stats.time_left_order([item.title for item in items], infos))}
        items.sort(key=lambda item: order[item.title.pk])

    page_obj = Paginator(items, LIST_PAGE_SIZE).get_page(request.GET.get("page"))
    items = list(page_obj.object_list)

    query_without_page = request.GET.copy()
    query_without_page.pop("page", None)
    query_without_page.pop("more", None)

    editors = list(watchlist.editors.order_by("display_name"))
    can_manage = watchlist.can_manage(profile)
    return {
        "watchlist": watchlist,
        "can_edit": watchlist.can_edit(profile),
        "can_manage": can_manage,
        "editors": editors,
        "show_added_by": bool(editors),
        "editor_candidates": (
            list(Profile.objects.exclude(pk=watchlist.profile_id).order_by("display_name")) if can_manage else []
        ),
        "editor_ids": {p.pk for p in editors},
        "can_reorder": type_filter == "all" and period == "all" and sort == "manual" and not hide_watched and not q,
        "q": q,
        # Show more (mockup 10) asks for the next page with more=1: it lands under the pages already shown.
        "list_more": request.GET.get("more") == "1",
        "items": items,
        "page_obj": page_obj,
        "base_query": query_without_page.urlencode(),
        "type_filter": type_filter,
        "period": period,
        "sort": sort,
        "hide_watched": hide_watched,
        **_list_tile_context(profile, items),
        **selectors.poster_action_context(profile, [item.title for item in items]),
    }


@login_required
def list_detail(request, list_id):
    """Two different HTMX targets hit this same view, same reasoning as
    History's own history() view: the toolbar's type toggle and the
    Filters drawer's period/sort selects target #list-page and need the
    toolbar re-rendered too (its own active-filter dot/checked state
    would otherwise go stale); the pager (list_detail_items.html) targets
    #list-items directly and only needs the items themselves back."""
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = _get_visible_list_or_404(profile, list_id)
    context = _list_detail_context(request, watchlist, profile)
    type_counts = {row["title__media_type"]: row["n"] for row in watchlist.items.values("title__media_type").annotate(n=Count("id"))}
    context["type_counts"] = {
        "movie": type_counts.get(MediaType.MOVIE, 0), "tv": type_counts.get(MediaType.TV, 0),
        "anime": type_counts.get(MediaType.ANIME, 0),
    }
    context["total_count"] = sum(context["type_counts"].values())
    context["stats_tiles"] = ",".join(str(item.title.pk) for item in context["items"])
    hx_target = request.headers.get("HX-Target") or ""
    if hx_target == "list-page":
        template = "tracker/partials/list_toolbar_and_items.html"
    elif request.headers.get("HX-Request"):
        template = "tracker/partials/list_detail_items.html"
    else:
        template = "tracker/list_detail.html"
    return render(request, template, context)


@login_required
def watchlist_roulette(request, list_id):
    """Picks a random still-untracked-as-watched item off a list, optionally
    narrowed by media type / max runtime. Filters live in the modal itself
    (roulette_result.html) and re-GET this same view targeting their own
    result pane, so "spin again" and "narrow the pool" are the same request
    shape."""
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = _get_visible_list_or_404(profile, list_id)

    items = watchlist.items.select_related("title")
    media_type = request.GET.get("type", "all")
    if media_type in (MediaType.MOVIE, MediaType.TV, MediaType.ANIME):
        items = items.filter(title__media_type=media_type)
    max_runtime = request.GET.get("max_runtime", "")
    if max_runtime.isdigit():
        items = items.filter(title__runtime_minutes__gt=0, title__runtime_minutes__lte=int(max_runtime))

    pool = list(items)
    picked = random.choice(pool).title if pool else None

    context = {
        "watchlist": watchlist,
        "picked": picked,
        "media_type": media_type,
        "max_runtime": max_runtime,
        "pool_count": len(pool),
    }
    if picked is not None:
        context.update(selectors.poster_action_context(profile, [picked]))
    return render(request, "tracker/partials/roulette_result.html", context)


@login_required
def surprise_me(request):
    """"Surprise me" - Dashboard's Watchlist Queue and the Lists page both
    pick from this profile's visible real Watchlist(s) (own + possibly a
    shared one from another profile - still not one single row to scope
    a per-list Spin to, see selectors.library_watchlist's own docstring),
    not every list, so this picks across that same pool and sends the
    browser straight to the title instead of a picker modal - simpler
    than list_detail's own "Spin the wheel" (roulette_result.html), which
    exists to let you browse/filter/re-roll a single list's pool
    (watchlist or custom) rather than just jump.
    next (see _safe_next_redirect) is used only for the empty-pool case,
    since a real pick always redirects to the title itself."""
    profile = Profile.objects.filter(user=request.user).first()
    fallback = _safe_next_redirect(request, request.GET, redirect("dashboard"))
    if profile is None:
        return fallback
    pool = list(selectors.library_watchlist(profile, [MediaType.MOVIE, MediaType.TV, MediaType.ANIME]))
    if not pool:
        messages.info(request, "Your watchlist is empty - add a few titles first.")
        return fallback
    picked = random.choice(pool).title
    return redirect("title_detail", pk=picked.pk)


def _parse_tags(raw):
    """"comfort watches, in progress,  " -> ["comfort watches", "in
    progress"] - trims each entry, drops empty ones (a stray leading/
    trailing/doubled comma shouldn't create a blank tag), and dedupes
    case-sensitively while preserving first-seen order (a person typing
    the same tag into two lists should still see it as one tag in the
    filter row, not fight near-duplicates)."""
    seen = set()
    tags = []
    for raw_tag in raw.split(","):
        tag = raw_tag.strip()
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags


@login_required
@require_POST
def create_list(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    name = request.POST.get("name", "").strip()
    if not name:
        messages.error(request, "List name is required.")
        return redirect("lists")
    if name.casefold() == WATCHLIST_NAME.casefold():
        # Every profile already has exactly one (tracker/watchlists.py) -
        # a second list of the same name would just be confusing.
        messages.error(request, "You already have a Watchlist - pick another name.")
        return redirect("lists")
    watchlist = WatchList.objects.create(
        profile=profile, name=name, is_shared=bool(request.POST.get("is_shared")),
        tags=_parse_tags(request.POST.get("tags", "")),
    )
    return redirect("list_detail", list_id=watchlist.id)


@login_required
@require_POST
def update_list_tags(request, list_id):
    """The list detail page's own tag editor (list_detail.html) - creator
    only, same permission as every other list-metadata action here
    (toggle_list_shared, delete_list)."""
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = get_object_or_404(WatchList, pk=list_id)
    if profile is None or not watchlist.can_manage(profile):
        raise Http404
    watchlist.tags = _parse_tags(request.POST.get("tags", ""))
    watchlist.save(update_fields=["tags"])
    return redirect("list_detail", list_id=list_id)


@login_required
@require_POST
def delete_list(request, list_id):
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = get_object_or_404(WatchList, pk=list_id)
    if profile is None or not watchlist.can_manage(profile):
        messages.error(request, "Only the creator of a list can delete it.")
        return redirect("list_detail", list_id=list_id)
    if watchlist.is_watchlist:
        # The auto-managed Watchlist always exists (tracker/watchlists.py) -
        # finished titles come off it automatically; it can be emptied, not
        # removed.
        messages.error(request, "Your Watchlist can't be deleted - remove titles from it instead.")
        return redirect("list_detail", list_id=list_id)
    watchlist.delete()
    return redirect("lists")


@login_required
@require_POST
def toggle_list_shared(request, list_id):
    """The list's own creator's call (can_edit, not is_owner - unlike
    is_featured, which is an owner-only curation power below). Un-sharing
    also clears is_featured: a private list can never appear in the
    Dashboard's Featured Lists rail anyway (selectors.featured_lists()
    requires both is_shared and is_featured), so leaving the flag set
    would just be a dangling no-op waiting to confuse whoever re-shares
    it later expecting it to still need featuring."""
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = get_object_or_404(WatchList, pk=list_id)
    if profile is None or not watchlist.can_manage(profile):
        raise Http404
    watchlist.is_shared = not watchlist.is_shared
    if not watchlist.is_shared:
        watchlist.is_featured = False
    watchlist.save(update_fields=["is_shared", "is_featured"])
    return redirect("list_detail", list_id=watchlist.id)


@login_required
@require_POST
def update_list_editors(request, list_id):
    """Who besides the creator may add, remove and reorder this list's titles:
    any other household profile, picked on the list page. Creator only, and not
    for the auto-managed Watchlist (finished titles leave it by themselves)."""
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = get_object_or_404(WatchList, pk=list_id)
    if profile is None or not watchlist.can_manage(profile):
        raise Http404
    if watchlist.is_watchlist:
        messages.error(request, "Your Watchlist can't have editors.")
        return redirect("list_detail", list_id=list_id)
    wanted = {int(v) for v in request.POST.getlist("editors") if v.isdigit()}
    chosen = Profile.objects.filter(pk__in=wanted).exclude(pk=watchlist.profile_id)
    watchlist.editors.set(chosen)
    return redirect("list_detail", list_id=list_id)


@login_required
@require_POST
def toggle_list_featured(request, list_id):
    """Owner-only curation power (independent of watchlist.can_edit/who
    created the list) - surfaces a shared list in the Dashboard's Featured
    Lists rail for every profile, so that rail stays curated by whoever
    runs the instance rather than turning into every profile's own pins."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    watchlist = get_object_or_404(WatchList, pk=list_id)
    watchlist.is_featured = not watchlist.is_featured
    watchlist.save(update_fields=["is_featured"])
    # The list's own menu (0.218.0) sends next= to come back to the list.
    return _safe_next_redirect(request, request.POST, redirect("lists"))


def _render_list_items(request, watchlist, profile):
    """profile is the acting/viewing profile, not necessarily
    watchlist.profile - a shared list can be viewed/edited by other
    household profiles too (see _get_visible_list_or_404), and their own
    watched/list-membership state (not the list creator's) is what the
    re-rendered cards' action buttons need to reflect.

    Always the unfiltered/manual-order view (can_reorder=True) - add/
    remove/reorder don't carry the list_detail toolbar's current type/
    period/sort (those live in a GET query string, this is a POST), so
    they intentionally reset the view to the default rather than trying
    to thread filter state through every action (including which page -
    always page 1). Not a regression: before list filtering existed, this
    was the only view there was."""
    items_qs = watchlist.items.select_related("title", "added_by").prefetch_related("title__ratings")
    page_obj = Paginator(items_qs, LIST_PAGE_SIZE).get_page(1)
    items = list(page_obj.object_list)
    context = {
        "watchlist": watchlist,
        "show_added_by": watchlist.editors.exists(),
        "can_edit": True,
        "can_reorder": True,
        "items": items,
        "page_obj": page_obj,
        "base_query": "",
        **_list_tile_context(profile, items),
        **selectors.poster_action_context(profile, [item.title for item in items]),
    }
    response = render(request, "tracker/partials/list_detail_items.html", context)
    # The stats strip above the grid reloads itself on this.
    response["HX-Trigger"] = "list-changed"
    return response


def _render_poster_actions(request, profile, title):
    """The list-picker popover's own HTMX fragment - re-rendered in place
    after adding/removing title from a list, from any grid the popover
    lives in (not just the Lists detail page, which _render_list_items
    already covers)."""
    my_lists = list(WatchList.objects.filter(profile=profile).order_by("name"))
    in_list_ids = set(
        WatchListItem.objects.filter(watchlist__profile=profile, title=title).values_list("watchlist_id", flat=True)
    )
    return render(
        request,
        "tracker/partials/poster_card_list_popover.html",
        {"title": title, "my_lists": my_lists, "in_list_ids": in_list_ids},
    )


def _title_detail_list_popover_context(profile, title):
    my_lists = selectors.addable_lists(profile)
    in_list_ids = set(
        WatchListItem.objects.filter(watchlist__in=[wl.pk for wl in my_lists], title=title).values_list("watchlist_id", flat=True)
    )
    list_main = False
    if title.media_type == MediaType.MOVIE and not selectors.plain_watch_count(profile, title):
        tmdb_id = title.external_ids.get("tmdb")
        try:
            details = tmdb.get_full_details("movie", tmdb_id) if tmdb_id else None
        except Exception:
            details = None
        list_main = _awaiting_release(True, details, 0)
    return {"title": title, "my_lists": my_lists, "in_list_ids": in_list_ids, "list_main": list_main}


def _render_title_detail_list_popover(request, profile, title):
    """Same fragment as _render_poster_actions, just the title detail
    page's own pill-styled popover (title_detail_list_popover.html) - see
    that template's docstring for why it needs a separate id prefix/
    dispatch instead of reusing the grid one directly."""
    return render(request, "tracker/partials/title_detail_list_popover.html", _title_detail_list_popover_context(profile, title))


def _unreleased_movie_unmarked_oob(request, profile, title):
    """After the last plain watch of a movie that isn't out yet is removed
    on its own page, the page goes back to the not-out-yet buttons
    (views._awaiting_release, mockup 52) without a reload: an empty,
    hidden stand-in for the Watched button, "Add to list" as the main
    pill (an out-of-band swap) and no rating button. None when that is
    not the case, so the caller renders the normal Mark watched button."""
    if title.media_type != MediaType.MOVIE or selectors.plain_watch_count(profile, title):
        return None
    context = _title_detail_list_popover_context(profile, title)
    if not context["list_main"]:
        return None
    return (
        f'<div class="hidden" id="watched-btn-detail-{title.pk}"></div>'
        + render_to_string("tracker/partials/title_detail_list_popover.html", {**context, "oob": True}, request=request)
        + f'<div id="rating-tile-{title.pk}" hx-swap-oob="delete"></div>'
    )


def _safe_next_redirect(request, params, fallback):
    """Redirects to params["next"] (request.POST or request.GET - whichever
    the caller's own form/link uses) if present and validated against
    open-redirect the same way Django's own LoginView handles ?next= -
    never anywhere off this host, since "next" is attacker-controllable
    input (a crafted link/form someone else hosts, not just this app's
    own pages). Falls back to `fallback` (an HttpResponseRedirect,
    typically redirect('some_view')) otherwise."""
    from django.utils.http import url_has_allowed_host_and_scheme

    next_url = params.get("next")
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return fallback


def _list_action_redirect(request, list_id):
    """add_to_list/remove_from_list default to list_detail, but the title
    detail page also posts to these (to add/remove itself from a list
    without a dedicated endpoint per action) and needs to land back on
    itself, not list_detail - "next" opts into that."""
    return _safe_next_redirect(request, request.POST, redirect("list_detail", list_id=list_id))


@login_required
@require_POST
@live.changes("list", title_from=live.title_from_post)
@_cache_only_click
def add_to_list(request, list_id):
    response = _add_to_list(request, list_id)
    if request.headers.get("X-Spool-Overlay") and response.status_code in (200, 302):
        # The search overlay (fetch, follows redirects) only needs to know it
        # worked - no list page to render for it.
        response = HttpResponse(status=204)
    # Mockup 29: the search overlay says "This title was already there" (with Show it).
    if getattr(request, "_spool_already_on_list", False):
        response["X-Spool-Already-On-List"] = "1"
    return response


def _add_to_list(request, list_id):
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = get_object_or_404(WatchList, pk=list_id)
    if profile is None or not watchlist.can_edit(profile):
        raise Http404
    title = get_object_or_404(Title, pk=request.POST.get("title_id"))
    request._spool_already_on_list = WatchListItem.objects.filter(watchlist=watchlist, title=title).exists()
    if not request._spool_already_on_list:
        next_position = (WatchListItem.objects.filter(watchlist=watchlist).aggregate(Max("position"))["position__max"] or 0) + 1
        WatchListItem.objects.create(watchlist=watchlist, title=title, position=next_position, added_by=profile)
        list_alerts.note_added(watchlist, profile, [title])
    hx_target = request.headers.get("HX-Target") or ""
    if hx_target == "recommendations-block":
        return render(request, "tracker/partials/dashboard_recommendations.html", _recommendations_context(profile))
    if hx_target.startswith("list-popover-detail-"):
        return _render_title_detail_list_popover(request, profile, title)
    if hx_target.startswith("list-popover-"):
        return _render_poster_actions(request, profile, title)
    if request.headers.get("HX-Request"):
        return _render_list_items(request, watchlist, profile)
    return _list_action_redirect(request, list_id)


@login_required
@require_POST
@live.changes("list", title_from=live.title_from_post)
@_cache_only_click
def remove_from_list(request, list_id):
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = get_object_or_404(WatchList, pk=list_id)
    if profile is None or not watchlist.can_edit(profile):
        raise Http404
    title = get_object_or_404(Title, pk=request.POST.get("title_id"))
    item = WatchListItem.objects.filter(watchlist=watchlist, title=title).first()
    undo = None
    if item is not None:
        undo = _undo_token(profile, item)
        item.delete()
    response = _after_remove(request, profile, watchlist, title, list_id)
    if undo:
        if request.headers.get("HX-Request"):
            _add_trigger(response, "spool:undo-toast", {
                "message": f"Removed from {watchlist.name}",
                "url": reverse("undo_remove_from_list"),
                "token": undo,
            })
        else:
            messages.success(request, f"Removed from {watchlist.name}")
    return response


def _after_remove(request, profile, watchlist, title, list_id):
    hx_target = request.headers.get("HX-Target") or ""
    if hx_target == "recommendations-block":
        return render(request, "tracker/partials/dashboard_recommendations.html", _recommendations_context(profile))
    if hx_target.startswith("list-popover-detail-"):
        return _render_title_detail_list_popover(request, profile, title)
    if hx_target.startswith("list-popover-"):
        return _render_poster_actions(request, profile, title)
    if request.headers.get("HX-Request"):
        return _render_list_items(request, watchlist, profile)
    return _list_action_redirect(request, list_id)


# Undo after removing a title from a list (mockup: the UI kit toast, 8 s).
# The token carries what the removed row had - position, date added, added
# by - signed, so the restore can't be pointed at anything else; it is only
# good for the person who removed it, for UNDO_MAX_AGE.
_UNDO_SALT = "spool.list-remove-undo"
UNDO_MAX_AGE = 10 * 60


def _undo_token(profile, item):
    return signing.dumps(
        {
            "p": profile.pk, "l": item.watchlist_id, "t": item.title_id, "pos": item.position,
            "at": item.added_at.isoformat(), "by": item.added_by_id,
        },
        salt=_UNDO_SALT,
    )


def _add_trigger(response, name, detail):
    events = {}
    if response.get("HX-Trigger"):
        try:
            events = json.loads(response["HX-Trigger"])
        except ValueError:
            events = {response["HX-Trigger"]: None}
    events[name] = detail
    response["HX-Trigger"] = json.dumps(events)
    return response


@login_required
@require_POST
@live.changes("list", title_from=None)
def undo_remove_from_list(request):
    """The toast's Undo: puts the title back with the same position, date
    added and "added by". Edit rights are checked again; if the title is on
    the list again already, nothing changes. Never sends a shared-list
    notification (list_alerts is only called from the add views)."""
    profile = Profile.objects.filter(user=request.user).first()
    try:
        data = signing.loads(request.POST.get("token", ""), salt=_UNDO_SALT, max_age=UNDO_MAX_AGE)
    except signing.BadSignature:
        return JsonResponse({"restored": False, "reason": "expired"}, status=400)
    if profile is None or data.get("p") != profile.pk:
        raise Http404
    watchlist = WatchList.objects.filter(pk=data.get("l")).first()
    title = Title.objects.filter(pk=data.get("t")).first()
    if watchlist is None or title is None or not watchlist.can_edit(profile):
        raise Http404
    if WatchListItem.objects.filter(watchlist=watchlist, title=title).exists():
        return JsonResponse({"restored": False, "reason": "already"})
    added_by = Profile.objects.filter(pk=data.get("by")).first() if data.get("by") else None
    try:
        with transaction.atomic():
            item = WatchListItem.objects.create(
                watchlist=watchlist, title=title, position=int(data.get("pos") or 0), added_by=added_by
            )
    except IntegrityError:
        return JsonResponse({"restored": False, "reason": "already"})
    added_at = parse_datetime(data.get("at") or "")
    if added_at is not None:
        WatchListItem.objects.filter(pk=item.pk).update(added_at=added_at)
    return JsonResponse({"restored": True, "title": title.pk})


@login_required
@require_POST
def reorder_list(request, list_id):
    """Fired by list_detail_items.html's drag-and-drop on dragend - item_id
    is posted in the exact new DOM order for whatever page was on screen
    (list_detail is paginated, LIST_PAGE_SIZE per page), not the whole
    list. The drag has already reordered the DOM client-side
    (window.flipReorder, live as you drag, not just on drop), so this is a
    pure persist - swap:'none' on the caller's htmx.ajax means the response
    body is discarded, there's nothing left for the server to hand back
    that the page doesn't already show. Only reachable when the list_detail
    view was unfiltered (can_reorder - see _list_detail_context), but
    re-checked here too rather than trusted from the client.

    Can't just write position=index for the posted ids the way a
    single-page list could - that would only be correct for page 1, and
    would collide with whatever page 2+ already holds otherwise. Instead,
    splice the posted (page-sized) batch back into its own slice of the
    full position-ordered id list, then renumber everyone 0..N-1 in one
    go - a full-list id fetch and rewrite, but only on this explicit,
    infrequent user action, not on every page view (which is exactly what
    pagination above exists to avoid)."""
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = get_object_or_404(WatchList, pk=list_id)
    if profile is None or not watchlist.can_edit(profile):
        raise Http404
    page_item_ids = [int(v) for v in request.POST.getlist("item_id") if v.isdigit()]
    if not page_item_ids:
        return HttpResponse(status=204)
    with transaction.atomic():
        all_ids = list(
            WatchListItem.objects.filter(watchlist=watchlist).order_by("position").values_list("id", flat=True)
        )
        page_id_set = set(page_item_ids)
        other_ids = [pk for pk in all_ids if pk not in page_id_set]
        # The posted batch is a contiguous page-sized slice of all_ids
        # pre-reorder, so the first posted id still found in all_ids marks
        # exactly where that slice began - everything before it in
        # other_ids is untouched by this reorder, everything after stays
        # after.
        first_index = next((i for i, pk in enumerate(all_ids) if pk in page_id_set), 0)
        new_order = other_ids[:first_index] + page_item_ids + other_ids[first_index:]
        WatchListItem.objects.bulk_update(
            [WatchListItem(pk=item_id, position=index) for index, item_id in enumerate(new_order)],
            ["position"],
            batch_size=500,
        )
    return HttpResponse(status=204)


@login_required
def search_titles(request, list_id):
    profile = Profile.objects.filter(user=request.user).first()
    watchlist = get_object_or_404(WatchList, pk=list_id)
    if profile is None or not watchlist.can_edit(profile):
        raise Http404
    query = request.GET.get("q", "").strip()
    results = []
    if query:
        existing_ids = watchlist.items.values_list("title_id", flat=True)
        results = Title.objects.filter(name__icontains=query).exclude(pk__in=existing_ids)[:8]
    return render(request, "tracker/partials/title_search_results.html", {"results": results, "watchlist": watchlist})


# "all" (the default, mockup 12) is every type, split movies / episodes.
GENRE_TYPES = {"all": None, "movie": MediaType.MOVIE, "tv": MediaType.TV, "anime": MediaType.ANIME}


def _build_heatmap_grid(counts, year):
    """Mon-start week columns for a whole year, GitHub-contribution-graph
    style — ported from the mockup's renderHeatmap(), server-side."""
    start, end = date(year, 1, 1), date(year, 12, 31)
    cells = [None] * start.weekday()
    d = start
    while d <= end:
        c = counts.get(d, 0)
        level = 0 if c == 0 else 1 if c == 1 else 2 if c <= 3 else 3 if c <= 5 else 4
        cells.append({"date": d, "count": c, "level": level})
        d += timedelta(days=1)
    while len(cells) % 7:
        cells.append(None)
    weeks = [cells[i : i + 7] for i in range(0, len(cells), 7)]

    month_labels, last_month = [], None
    for week in weeks:
        first_real = next((c for c in week if c), None)
        if first_real and first_real["date"].month != last_month:
            last_month = first_real["date"].month
            month_labels.append(first_real["date"].strftime("%b"))
        else:
            month_labels.append(None)
    return weeks, month_labels


def _resolve_stats_profile(request, profile_id):
    """Shared by stats/stats_heatmap/history's optional profile_id kwarg
    (only present on the member_* URLs) - another household profile is
    viewable read-only, but only if it shares its activity (the same
    share_activity switch the profile popup honours); a private profile
    404s, so it is indistinguishable from one that doesn't exist.
    profile_id=None (the plain, own-
    profile URLs) preserves the pre-existing "not linked to a profile yet"
    friendly message instead of a 404, unlike the member_* URLs, which
    404 outright if the viewer themselves has no profile."""
    viewer = Profile.objects.filter(user=request.user).first()
    if profile_id is not None:
        if viewer is None:
            raise Http404
        target = get_object_or_404(Profile, pk=profile_id)
        if target.pk != viewer.pk and not target.share_activity:
            raise Http404
    else:
        target = viewer
    is_own = target is not None and viewer is not None and target.id == viewer.id
    return target, is_own


def _profile_zone(profile):
    """A profile's own time zone (Profile.timezone), else the server's. Stats
    count days and hours in the zone of the profile being shown, so a member
    looking at someone else's Stats sees the same numbers they do (and one
    cached copy per period is right for everyone)."""
    name = getattr(profile, "timezone", "") or ""
    if name:
        try:
            return zoneinfo.ZoneInfo(name)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.get_default_timezone()


def _stats_period_links(request, period, today):
    """The period switch: each option's URL keeps the page's other choices
    (?compare=, the genre toggles) and is relative, so a member's Stats
    stays on that member."""
    links = []
    for key in stats_page.PERIODS:
        params = [(k, v) for k, v in request.GET.items() if k != "period"]
        if key != stats_page.DEFAULT_PERIOD:
            params.append(("period", key))
        links.append(
            {
                "key": key,
                "label": stats_page.period_labels(key, today)["switch"],
                "url": "?" + urlencode(params) if params else request.path,
                "active": key == period,
            }
        )
    return links


def _stats_section_links(request):
    """Each Stats section's own address (?section=), keeping the page's other
    choices (period, compare, genre toggles); relative, so a member's Stats
    stays on that member."""
    params = [(k, v) for k, v in request.GET.items() if k != "section"]
    return {key: "?" + urlencode(params + [("section", key)]) for key in STATS_SECTIONS}


def _stats_compare_context(request, profile, viewer, genre_type, genre_metric, period=stats_page.DEFAULT_PERIOD, own_sx=None):
    """The Compare section. The picker lists every other profile (greyed out and
    not pickable unless they share their activity); ?compare=<id> only takes
    effect for one that does - a private, unknown, own or non-numeric id is
    ignored as if nothing was chosen."""
    from django.utils.timesince import timesince

    others = selectors.compare_others(profile)
    context = {"compare_available": bool(others), "compare_sharing": False, "compare_picker": [], "compare": None}
    if not others:
        return context
    sharing = [p for p in others if p.share_activity]
    context["compare_sharing"] = bool(sharing)
    raw = request.GET.get("compare", "")
    chosen = next((p for p in sharing if str(p.pk) == raw), None)
    # With no ?compare= at all the first sharing profile is shown in brief
    # (mockup 12's "Compare 2026"); the full head-to-head waits for a pick.
    brief_with = chosen if chosen is not None else (sharing[0] if sharing and "compare" not in request.GET else None)
    if brief_with is not None:
        context["compare_brief"] = _compare_brief(profile, brief_with, period, own_sx)
    query = f"genre_type={genre_type}&genre_metric={genre_metric}"
    if period != stats_page.DEFAULT_PERIOD:
        query += f"&period={period}"
    picker = []
    for p in others:
        if p.share_activity:
            bits = []
            if badges.visible_to(viewer, p):
                bits.append(f"Level {badges.level_info(p.badge_xp).level}")
            bits.append(f"Active {timesince(p.last_seen_at).split(',')[0].replace(chr(160), ' ')} ago" if p.last_seen_at else "No activity yet")
            subtitle = ", ".join(bits)
        else:
            subtitle = "Does not share activity"
        picker.append(
            {
                "profile": p,
                "shares": p.share_activity,
                "subtitle": subtitle,
                "selected": chosen is not None and p.pk == chosen.pk,
                "url": f"?compare={p.pk}&{query}",
            }
        )
    context["compare_picker"] = picker
    context["compare_full_url"] = f"?compare={brief_with.pk}&{query}" if brief_with is not None else ""
    if chosen is None:
        return context
    compare = selectors.compare_profiles(profile, chosen)
    context["compare"] = compare
    context["compare_sides"] = (compare["a"], compare["b"])
    context["compare_rows"] = selectors.compare_rows(compare["a"], compare["b"])
    context["compare_match"] = compare["match"]
    context["level_a"] = badges.level_info(profile.badge_xp) if badges.visible_to(viewer, profile) else None
    context["level_b"] = badges.level_info(chosen.badge_xp) if badges.visible_to(viewer, chosen) else None
    return context


def _compare_brief(profile, other, period, own_sx=None):
    """Five figures for two profiles over the Stats period, the higher one marked:
    watch time, episodes, movies, longest streak, average rating. own_sx is the
    page's own stats_extras for `profile`, when it already has them."""
    a = (own_sx if own_sx is not None else stats_page.stats_extras(profile, period)) or {}
    b = stats_page.stats_extras(other, period) or {}

    def minutes(sx):
        spent = sx.get("spent") or {}
        return spent.get("days", 0) * 1440 + spent.get("hours", 0) * 60

    def spent(sx):
        s = sx.get("spent") or {}
        return f"{s.get('days', 0)}d {s.get('hours', 0)}h" if s.get("days") else f"{s.get('hours', 0)}h"

    def tile(sx, key):
        return (sx.get("tiles") or {}).get(key, 0) or 0

    def days(n):
        return f"{n} day{'s' if n != 1 else ''}"

    rows = [
        ("Watch time", minutes(a), minutes(b), spent(a), spent(b)),
        ("Episodes", tile(a, "episodes_year"), tile(b, "episodes_year"), f"{tile(a, 'episodes_year'):,}", f"{tile(b, 'episodes_year'):,}"),
        ("Movies", tile(a, "movies_year"), tile(b, "movies_year"), f"{tile(a, 'movies_year'):,}", f"{tile(b, 'movies_year'):,}"),
        ("Longest streak", tile(a, "longest_streak"), tile(b, "longest_streak"), days(tile(a, "longest_streak")), days(tile(b, "longest_streak"))),
        ("Average rating", a.get("rating_avg") or 0, b.get("rating_avg") or 0, a.get("rating_avg") or "-", b.get("rating_avg") or "-"),
    ]
    return {
        "other": other,
        "rows": [
            {
                "label": label, "a": da, "b": db, "a_wins": va > vb, "b_wins": vb > va,
                "a_pct": round(va * 100 / max(va, vb)) if max(va, vb) else 0,
                "b_pct": round(vb * 100 / max(va, vb)) if max(va, vb) else 0,
            }
            for label, va, vb, da, db in rows
        ],
    }


@login_required
def stats(request, profile_id=None):
    profile, is_own_stats = _resolve_stats_profile(request, profile_id)
    with timezone.override(_profile_zone(profile)):
        response = _stats(request, profile, is_own_stats)
    # The same URL answers with the whole page or, for the period switch, only
    # #stats-body: a cache must keep the two apart.
    patch_vary_headers(response, ["HX-Request", "HX-Target"])
    return response


# The Stats page's sections, in page order (stats_body.html). On phones only one
# shows, picked from the dropdown, at its own address (?section=, 0.218.0).
STATS_SECTIONS = ("overview", "when", "titles", "taste", "people", "household", "badges")


def _stats(request, profile, is_own_stats):
    period = stats_page.parse_period(request.GET.get("period"))
    # No ?section= is the whole page, as on computers; an unknown one is Overview.
    section = request.GET.get("section")
    if section is not None and section not in STATS_SECTIONS:
        section = "overview"
    shows = lambda *keys: section is None or section in keys
    today = timezone.localdate()
    genre_type = request.GET.get("genre_type")
    genre_type = genre_type if genre_type in GENRE_TYPES else "all"
    genre_metric = request.GET.get("genre_metric") if request.GET.get("genre_metric") == "duration" else "items"
    context = {
        "profile": profile,
        "is_own_stats": is_own_stats,
        "genre_type": genre_type,
        "genre_metric": genre_metric,
        "heatmap_base_url": reverse("stats_heatmap") if is_own_stats or profile is None else reverse("member_stats_heatmap", args=[profile.pk]),
        "history_url": reverse("history") if is_own_stats or profile is None else reverse("member_history", args=[profile.pk]),
        "genre_breakdown_base_url": reverse("stats_genre_breakdown") if is_own_stats or profile is None else reverse("member_stats_genre_breakdown", args=[profile.pk]),
        "period": period,
        "period_labels": stats_page.period_labels(period, today),
        "periods": _stats_period_links(request, period, today),
        "section": section,
        "section_links": _stats_section_links(request),
    }
    # Someone else's stats say their name where your own say "you"/"your"
    # (0.208.2): every heading, note, tooltip and screen reader text.
    own = is_own_stats or profile is None
    name = profile.display_name if profile is not None else ""
    context.update({
        "st_who": "you" if own else name,
        "st_Who": "You" if own else name,
        "st_poss": "your" if own else viewing.possessive(name),
        "st_Poss": "Your" if own else viewing.possessive(name),
        "st_watches": "you watch" if own else f"{name} watches",
    })
    if not own:
        context["vh"] = viewing.header(request, "stats", Profile.objects.filter(user=request.user).first(), profile)
    # The heatmap and the genre card load after the page (stats.html's lazy blocks),
    # each from its own endpoint, with the page's own genre toggles and period carried over.
    context["heatmap_url"] = context["heatmap_base_url"]
    context["genre_breakdown_url"] = (
        f"{context['genre_breakdown_base_url']}?genre_type={genre_type}&genre_metric={genre_metric}"
        + (f"&period={period}" if period != stats_page.DEFAULT_PERIOD else "")
    )
    if profile is not None:
        # All time: streaks, shows completed, the Watch time tile's totals. The
        # period's own figures (type split, part of the day, release years and
        # the rest) come from stats_page.stats_extras in the template.
        # One section (?section=): only what that section shows is worked out.
        if shows("overview"):
            context.update(selectors.stats_overview(profile))
            context["watch_time_breakdown"] = selectors.watch_time_breakdown(profile)
            context["daily_average"] = selectors.daily_average(profile)
        if shows("when"):
            context["daily_breakdown"] = selectors.daily_breakdown(profile)

        # The level tile (Overview), the Badges section and the section list need this.
        context["badge_summary"] = badges.popup_context(profile if is_own_stats else Profile.objects.filter(user=request.user).first(), profile)
        if context["badge_summary"].get("badges_shown") and shows("badges"):
            context["badge_latest"] = badges.latest_cards(profile)
        viewer = profile if is_own_stats else Profile.objects.filter(user=request.user).first()
        # The page's own figures once: the template's {% stats_extras %} and Compare both read them.
        context["stats_sx"] = stats_page.stats_extras(profile, period)
        if shows("household"):
            context.update(_stats_compare_context(request, profile, viewer, genre_type, genre_metric, period, context["stats_sx"]))
        else:
            context["compare_available"] = bool(selectors.compare_others(profile))
        # A section this profile doesn't have (no people yet, nobody to compare with,
        # badges hidden) shows Overview instead.
        if (
            (section == "people" and not (context["stats_sx"] or {}).get("people"))
            or (section == "household" and not context["compare_available"])
            or (section == "badges" and not context["badge_summary"].get("badges_shown"))
        ):
            return redirect(request.path + _stats_section_links(request)["overview"])
        if is_own_stats and shows("household"):
            other_profiles = Profile.objects.exclude(pk=profile.pk).order_by("display_name")
            compatibility = selectors.taste_compatibility_many(profile, other_profiles)
            context["taste_compatibility"] = sorted(
                (c for c in compatibility if c is not None), key=lambda c: -c["overlap_pct"]
            )
    # The period switch asks for #stats-body only. A history restore (Back with
    # nothing cached) asks for the whole page, so it never gets a bare fragment.
    if (
        request.headers.get("HX-Request")
        and request.headers.get("HX-Target") == "stats-body"
        and not request.headers.get("HX-History-Restore-Request")
    ):
        return render(request, "tracker/partials/stats_body.html", context)
    return render(request, "tracker/stats.html", context)


@login_required
def stats_heatmap(request, profile_id=None):
    profile, is_own_stats = _resolve_stats_profile(request, profile_id)
    with timezone.override(_profile_zone(profile)):
        return _stats_heatmap(request, profile, is_own_stats)


def _stats_heatmap(request, profile, is_own_stats):
    try:
        year = int(request.GET.get("year"))
    except (TypeError, ValueError):
        year = timezone.localdate().year

    context = {
        "heatmap_year": year,
        "heatmap_years": [],
        "heatmap_weeks": [],
        "heatmap_months": [],
        "heatmap_base_url": reverse("stats_heatmap") if is_own_stats or profile is None else reverse("member_stats_heatmap", args=[profile.pk]),
        "heatmap_history_url": reverse("history") if is_own_stats or profile is None else reverse("member_history", args=[profile.pk]),
        "heatmap_this_month": timezone.localdate().strftime("%Y-%m"),
        "heatmap_whose": "your" if is_own_stats or profile is None else viewing.possessive(profile.display_name),
    }
    if profile is not None:
        context["heatmap_years"] = selectors.heatmap_available_years(profile)
        context["heatmap_weeks"], context["heatmap_months"] = _build_heatmap_grid(
            selectors.heatmap_counts_by_day(profile, year), year
        )
        context["heatmap_active_days"] = sum(
            1 for w in context["heatmap_weeks"] for c in w if c and c["count"] > 0
        )
        if request.GET.get("variant") == "history":
            context["heatmap_month"] = _heatmap_month_summary(request, profile, year, context["heatmap_weeks"])
    return render(request, "tracker/partials/stats_heatmap.html", context)


def _heatmap_month_summary(request, profile, year, weeks):
    """History's heatmap head (mockup 11): one month's plays and watch time, with the
    months either side. The month is ?month=YYYY-MM (History's own month filter), else
    this month in this year, else December of the year shown."""
    import datetime as _dt

    from django.db.models import Sum
    from django.db.models.functions import Coalesce

    today = timezone.localdate()
    month = None
    raw = request.GET.get("month", "")
    try:
        y, m = (int(part) for part in raw.split("-"))
        if y == year and 1 <= m <= 12:
            month = date(y, m, 1)
    except ValueError:
        pass
    if month is None:
        month = date(year, today.month, 1) if year == today.year else date(year, 12, 1)
    nxt = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    prev = (month - timedelta(days=1)).replace(day=1)
    plays = sum(c["count"] for w in weeks for c in w if c and c["date"].year == month.year and c["date"].month == month.month)
    start = timezone.make_aware(_dt.datetime.combine(month, _dt.time()))
    end = timezone.make_aware(_dt.datetime.combine(nxt, _dt.time()))
    minutes = (
        WatchEvent.objects.filter(profile=profile, watched_at__gte=start, watched_at__lt=end)
        .aggregate(total=Sum(Coalesce("episode__runtime_minutes", "title__runtime_minutes", 0)))["total"]
        or 0
    )
    return {
        "date": month,
        "plays": plays,
        "time": selectors.format_hm(minutes) if minutes else "",
        "prev": prev.strftime("%Y-%m"),
        "next": nxt.strftime("%Y-%m") if nxt <= today else "",
    }


@login_required
def stats_genre_breakdown(request, profile_id=None):
    """Stats' "Your Top Genres" card, HTMX-refreshed in place for its By
    items/By watch time and TV Shows/Anime/Movies toggles - a full-page
    ?genre_type=/?genre_metric= reload scrolled all the way back to the
    top, same complaint (and same fix) as household_leaderboard.html's
    own This Week/This Year toggle - see views.activity_leaderboard's own
    docstring. hx-push-url on the template's own hx-get keeps the URL
    bookmarkable/shareable without a real navigation."""
    profile, is_own_stats = _resolve_stats_profile(request, profile_id)
    if profile is None:
        raise Http404
    genre_type = request.GET.get("genre_type")
    genre_type = genre_type if genre_type in GENRE_TYPES else "all"
    genre_metric = request.GET.get("genre_metric") if request.GET.get("genre_metric") == "duration" else "items"
    period = stats_page.parse_period(request.GET.get("period"))
    with timezone.override(_profile_zone(profile)):
        genres = selectors.genre_breakdown(profile, GENRE_TYPES[genre_type], genre_metric, period)
    return render(
        request,
        "tracker/partials/stats_genre_breakdown.html",
        {
            "genre_type": genre_type,
            "genre_metric": genre_metric,
            "period": period,
            "period_query": f"&period={period}" if period != stats_page.DEFAULT_PERIOD else "",
            "genre_breakdown": genres,
            "most_genre": genres[0] if genres else None,
            "least_genre": genres[-1] if genres else None,
            "genre_breakdown_base_url": (
                reverse("stats_genre_breakdown")
                if is_own_stats or profile is None
                else reverse("member_stats_genre_breakdown", args=[profile.pk])
            ),
        },
    )


# The title page's Cast and crew tab: up to this many from TMDB's (cached) credits;
# the first CAST_SHOWN show at once, the rest behind Show all.
CAST_LIMIT = 60
CAST_SHOWN = 24
# The household feed pages by day (Q3): this many days with activity a page, each
# day read on its own, at most ACTIVITY_FEED_WINDOW raw items a day before grouping
# (a binge collapses into one card), so a busy day never pushes older days out.
ACTIVITY_DAYS_PER_PAGE = 4
ACTIVITY_FEED_WINDOW = 500


def _local_day_start(day):
    """Midnight at the start of a local calendar day, as an aware datetime."""
    import datetime as _dt

    return timezone.make_aware(_dt.datetime.combine(day, _dt.time()))


def _group_activity_by_day(items):
    """Buckets an already-sorted (newest first) activity feed into day
    sections for the Activity page's timeline - "Today"/"Yesterday", or
    a weekday+date further back. Local calendar date (the same tzinfo
    every other day-bucketing selector already uses), not the UTC date
    watched_at/added_at is stored as. Composed by hand rather than
    strftime's no-leading-zero flag - spelled differently on Windows
    (%#d) than everywhere else (%-d), same portability note as
    notifications.py's own due-date formatting."""
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    groups = []
    current_day = None
    for item in items:
        day = timezone.localtime(item["timestamp"]).date()
        if day != current_day:
            if day == today:
                label = "Today"
            elif day == yesterday:
                label = "Yesterday"
            else:
                label = f"{day.strftime('%A')}, {day.strftime('%b')} {day.day}"
            groups.append({"label": label, "date": day, "items": []})
            current_day = day
        groups[-1]["items"].append(item)
    return groups


@login_required
def activity(request):
    # Hidden entirely (nav item + route) on single-profile instances,
    # not just an empty feed — spool-product-spec.md §5.
    if Profile.objects.count() <= 1:
        raise Http404

    profile = Profile.objects.filter(user=request.user).first()
    members = list(Profile.objects.filter(share_activity=True).order_by("display_name"))
    member_id = request.GET.get("member")
    selected_member_id = int(member_id) if member_id and member_id.isdigit() else None

    show = request.GET.get("show") if request.GET.get("show") in selectors.FEED_SHOW else "everything"
    kinds = selectors.FEED_SHOW[show]
    days = selectors.activity_days(profile_id=selected_member_id, kinds=kinds, viewer=profile)
    page_obj = Paginator(days, ACTIVITY_DAYS_PER_PAGE).get_page(request.GET.get("page"))
    feed = selectors.activity_feed_for_days(
        page_obj.object_list, _local_day_start, ACTIVITY_FEED_WINDOW,
        profile_id=selected_member_id, kinds=kinds, viewer=profile,
    )
    requested_period = request.GET.get("period")
    leaderboard_period = requested_period if requested_period in ("week", "year") else "week"
    leaderboard = selectors.household_leaderboard(leaderboard_period)
    # No explicit ?period= and a quiet week: open on This Year instead of
    # an empty card, as long as the year actually has plays. The card (and
    # its toggle) always renders now - see household_leaderboard.html.
    if requested_period not in ("week", "year") and not leaderboard:
        year_leaderboard = selectors.household_leaderboard("year")
        if year_leaderboard:
            leaderboard_period, leaderboard = "year", year_leaderboard

    query_without_page = request.GET.copy()
    query_without_page.pop("page", None)

    context = {
        "feed_groups": _group_activity_by_day(feed),
        "page_obj": page_obj,
        "base_query": query_without_page.urlencode(),
        "members": members,
        "selected_member_id": selected_member_id,
        "show": show,
        "recently_watching_count": selectors.recently_watching_count(),
        "leaderboard_period": leaderboard_period,
        "leaderboard": leaderboard,
        "top_titles": selectors.household_top_titles(),
        "time_format_str": _time_format_str(profile),
    }
    return render(request, "tracker/activity.html", context)


@login_required
def activity_leaderboard(request):
    """Household Activity's own Leaderboard card, HTMX-refreshed in place
    for its This Week/This Year toggle (household_leaderboard.html). Every
    other filter on this page (member pills, pagination) stays a plain
    ?param= link on purpose - see activity()'s own comment on why - but a
    full-page reload for just this one toggle scrolled all the way back
    to the top, reported live as disruptive on mobile where the
    leaderboard sits at the bottom of the single-column stacked layout.
    hx-push-url on the template's own hx-get keeps the URL bookmarkable/
    shareable without a real navigation, so the swap leaves scroll
    position alone."""
    if Profile.objects.count() <= 1:
        raise Http404
    member_id = request.GET.get("member")
    selected_member_id = int(member_id) if member_id and member_id.isdigit() else None
    leaderboard_period = request.GET.get("period") if request.GET.get("period") in ("week", "year") else "week"
    return render(
        request,
        "tracker/partials/household_leaderboard.html",
        {
            "leaderboard_period": leaderboard_period,
            "leaderboard": selectors.household_leaderboard(leaderboard_period),
            "selected_member_id": selected_member_id,
        },
    )


def _landing_page_url(page):
    """Resolves a Profile.LandingPage value to a real URL -
    movies/tv/anime need a category kwarg reverse() alone can't supply,
    so they're special-cased to the same trending category their own nav
    link points to; anything else reverses directly by name.

    "movies_tv" is handled as a legacy fallback: it's no longer a valid
    LandingPage choice (Movies & TV split into separate Movies/TV pages),
    but any profile that already had it stored as their preference before
    the split should still land somewhere sensible instead of falling
    through to the dashboard - the new Movies page is the closer match."""
    if page in (Profile.LandingPage.MOVIES, "movies_tv"):
        return reverse("movies", args=["trending"])
    if page == Profile.LandingPage.TV:
        return reverse("tv", args=["trending"])
    if page == Profile.LandingPage.ANIME:
        return reverse("anime", args=["trending"])
    if page in Profile.LandingPage.values:
        return reverse(page)
    return reverse("dashboard")


def _auth_artwork_url(profile=None):
    """Wide artwork for the sign-in pages and the 404 (mockups 23-25, 28).
    The sign-in page is public, so this never uses the household's own
    library: it is a backdrop from TMDB's trending lists, read from the cache
    only (tmdb.cache_only(), filled by the dashboard and Discover), so the
    page never waits on TMDB. "" = the plain page. Only the picture is
    shown: no title."""
    import random

    try:
        with tmdb.cache_only():
            # page_size=1: only TMDB's first page (the one the dashboard and
            # the Movies/TV heroes fill), never the threaded extra pages,
            # which don't see cache_only() and could go to the network.
            for media_type in ("movie", "tv"):
                results = (tmdb.discover(media_type, "trending", page=1, page_size=1) or {}).get("results") or []
                pictures = [r["backdrop_url"] for r in results if r.get("backdrop_url")]
                if pictures:
                    return random.choice(pictures)
    except Exception:
        logging.getLogger(__name__).debug("No sign-in artwork", exc_info=True)
    # Q25: nothing cached (after a restart or a cache clear). Fill it off the
    # request path so the next visit has a picture; this one stays plain.
    _queue_auth_artwork_warm()
    if profile is not None:
        # Signed in (the 404): the household's own stored artwork instead.
        try:
            from .models import TitleFanartCache

            pictures = list(
                TitleFanartCache.objects.exclude(backdrop_url="")
                .filter(title__watch_events__profile=profile)
                .values_list("backdrop_url", flat=True)
                .distinct()[:40]
            )
            if pictures:
                return random.choice(pictures)
        except Exception:
            logging.getLogger(__name__).debug("No library artwork", exc_info=True)
    return ""


def _queue_auth_artwork_warm():
    """Queue tasks.warm_auth_artwork at most once every 15 minutes. Never
    raises; skipped where there is no worker (the test suite)."""
    if not getattr(django_settings, "AUTH_ART_WARM_IN_BACKGROUND", True):
        return
    from django.core.cache import cache

    try:
        if not cache.add("auth-art-warm-queued", 1, 15 * 60):
            return
        from .tasks import warm_auth_artwork

        warm_auth_artwork.apply_async(retry=False)
    except Exception:
        logging.getLogger(__name__).warning("Could not queue the sign-in artwork warm-up", exc_info=True)


@requires_csrf_token
def page_not_found(request, exception):
    """404.html, with the artwork of mockup 28 for a signed-in profile
    (handler404). requires_csrf_token like Django's own handler: no view
    middleware runs for a 404, and base.html's forms need the token."""
    art = _auth_artwork_url(Profile.objects.filter(user=request.user).first()) if request.user.is_authenticated else ""
    body = template_loader.get_template("404.html").render({"err_art_url": art}, request)
    return HttpResponseNotFound(body)


class SpoolLoginView(auth_views.LoginView):
    """Same as Django's own LoginView, just honors the signed-in profile's
    default_landing_page (Settings → Appearance) instead of always
    dashboard - only when no explicit ?next= was given/POSTed, same
    precedence Django's own LoginView already gives that a priority over
    its own default redirect. Also rate-limits POSTs per client IP -
    Django's auth views have no brute-force protection of their own."""

    template_name = "tracker/login.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["auth_art_url"] = _auth_artwork_url()
        return context

    def post(self, request, *args, **kwargs):
        if ratelimit.is_rate_limited(request, "login", limit=10, window_seconds=300):
            # The sign-in page itself, with its "Too many attempts" alert, still a 429.
            self.object = None
            context = self.get_context_data(form=self.get_form_class()(request), rate_limited=True)
            return render(request, self.template_name, context, status=429)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        """"Keep me signed in" (checked by default, matching this app's
        prior no-checkbox-at-all behavior) keeps Django's own persistent
        session (SESSION_COOKIE_AGE, an idle timeout - see settings.py)
        - unchecking it is the only way to opt into the browser-close-
        expires session Django's set_expiry(0) gives, since
        SESSION_EXPIRE_AT_BROWSER_CLOSE isn't set globally (every other
        login flow - bootstrap_admin's first-run account, etc. - still
        wants the normal persistent session by default).

        A profile with 2FA on (Settings → Security) never reaches
        auth_login() here at all, even though the password's already
        verified by this point (form.get_user() only succeeds once
        AuthenticationForm's own clean() has confirmed it) - that's
        deliberate: TotpChallengeView is the only place that actually
        calls auth_login(), once a real code (or backup code) comes back
        too, so a correct password alone is never enough on its own to
        establish a session for a 2FA-enabled profile. Stashed in the
        (still-anonymous) session, not a hidden form field or query
        param the challenge step would otherwise have to trust blindly."""
        user = form.get_user()
        profile = Profile.objects.filter(user=user).first()
        if profile is not None and profile.totp_enabled:
            self.request.session["pending_2fa_user_id"] = user.pk
            self.request.session["pending_2fa_remember_me"] = bool(self.request.POST.get("remember_me"))
            next_url = self.request.POST.get("next") or self.request.GET.get("next") or ""
            if next_url:
                self.request.session["pending_2fa_next"] = next_url
            return redirect("totp_challenge")
        response = super().form_valid(form)
        if not self.request.POST.get("remember_me"):
            self.request.session.set_expiry(0)
        return response

    def get_default_redirect_url(self):
        profile = Profile.objects.filter(user=self.request.user).first()
        if profile is not None:
            return _landing_page_url(profile.default_landing_page)
        return super().get_default_redirect_url()


def _parse_log_date(value):
    """Settings' Logs tab date-range filter - GET params from a plain
    <input type="date">, but still user-editable text as far as the
    server's concerned, so an invalid value is ignored (filtered out
    entirely) rather than raising or silently misbehaving."""
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _logs_tab_context(request):
    """Settings' Logs tab data - shared by _settings_page_context (the
    full page's first load) and logs_table_partial (the self-polling
    fragment that keeps a "running" row honest without a manual refresh,
    see settings_logs_table.html). Kept in one place so the filter/sort/
    page GET params are only ever read once."""
    log_params = {
        "log_profile": request.GET.get("log_profile", ""),
        "log_sort": request.GET.get("log_sort", "newest"),
        "log_action_type": request.GET.get("log_action_type", ""),
        "log_provider": request.GET.get("log_provider", ""),
        "log_status": request.GET.get("log_status", ""),
        "log_date_from": request.GET.get("log_date_from", ""),
        "log_date_to": request.GET.get("log_date_to", ""),
        # Grouped (one collapsible row per run) is the default; "flat" is the
        # plain newest-first table.
        "log_view": "flat" if request.GET.get("log_view") == "flat" else "",
        "log_category": request.GET.get("log_category", "")
        if request.GET.get("log_category") in dict(selectors.LOG_CATEGORIES)
        else "",
    }
    # The dates are only ever kept as a real, re-formatted date (or ""): the raw
    # text comes from the address bar and ends up in the Filters form and in a
    # script expression, so anything that isn't a date is dropped here.
    date_from = _parse_log_date(log_params["log_date_from"])
    date_to = _parse_log_date(log_params["log_date_to"])
    log_params["log_date_from"] = date_from.isoformat() if date_from else ""
    log_params["log_date_to"] = date_to.isoformat() if date_to else ""
    filters = {
        "profile_id": log_params["log_profile"] or None,
        "oldest_first": log_params["log_sort"] == "oldest",
        "action_type": log_params["log_action_type"] or None,
        "provider": log_params["log_provider"] or None,
        "status": log_params["log_status"] or None,
        "date_from": date_from,
        "date_to": date_to,
    }
    grouped = log_params["log_view"] != "flat"
    failure_streaks = selectors.sync_failure_streaks()
    if grouped:
        logs_page, logs_summary = selectors.combined_log_groups(
            request.GET.get("page"),
            page_size=LOGS_GROUPS_PER_PAGE,
            category=log_params["log_category"] or None,
            covered_syncs={(streak["profile_id"], streak["provider"]) for streak in failure_streaks},
            dismissed_at=Profile.objects.filter(user=request.user).values_list("logs_attention_dismissed_at", flat=True).first(),
            **filters,
        )
        entries_on_page = [entry for group in logs_page.object_list for entry in group["entries"]]
    else:
        logs_page = selectors.combined_logs(request.GET.get("page"), page_size=LOGS_PAGE_SIZE, **filters)
        logs_summary = None
        entries_on_page = logs_page.object_list
    # The links for the view toggle and category chips: every filter kept, the
    # page dropped (a different view or category starts back at page 1).
    kept = {k: v for k, v in log_params.items() if v}

    def tab_link(**changes):
        merged = {**kept, **changes}
        return "?" + urlencode({"tab": "logs", **{k: v for k, v in merged.items() if v}})

    if request.GET.get("page"):
        log_params["page"] = request.GET["page"]
    return {
        "logs_page": logs_page,
        "logs_grouped": grouped,
        "logs_summary": logs_summary,
        "logs_has_running": any(entry["status"] == "running" for entry in entries_on_page),
        "logs_query_string": urlencode({k: v for k, v in log_params.items() if v}),
        "logs_qs_nopage": urlencode({k: v for k, v in kept.items()}),
        "log_view": log_params["log_view"],
        "log_category": log_params["log_category"],
        "log_category_choices": [
            ("nightly", "Nightly jobs"), ("syncs", "Syncs"), ("hourly", "Hourly jobs"), ("manual", "Manual runs"),
        ],
        "logs_view_links": {"grouped": tab_link(log_view="", log_category=""), "flat": tab_link(log_view="flat", log_category="")},
        "logs_category_links": [
            {
                "key": key,
                "label": label,
                "count": logs_summary["category_counts"][key] if logs_summary else 0,
                "url": tab_link(log_category=key),
                "active": log_params["log_category"] == key,
            }
            for key, label in selectors.LOG_CATEGORIES
        ],
        "logs_all_url": tab_link(log_category=""),
        "log_profile_id": log_params["log_profile"],
        "log_sort": log_params["log_sort"],
        "log_action_type": log_params["log_action_type"],
        "log_provider": log_params["log_provider"],
        "log_status": log_params["log_status"],
        "log_date_from": log_params["log_date_from"],
        "log_date_to": log_params["log_date_to"],
        "log_action_types": selectors.LOG_ACTION_TYPES,
        "log_provider_choices": LOG_PROVIDER_CHOICES,
        "log_status_choices": DataLog.Status.choices,
        "failure_streaks": failure_streaks,
    }


def _connected_app_rows(external_accounts, nuvio_connection, configured):
    """Every account that keeps syncing, for Settings > Connected apps: a dict per
    service with what the page needs to show it connected (account) or available
    (configured / connect link). `configured` maps provider -> whether the server
    owner has set it up (the username-based and Nuvio ones never need that)."""
    rows = [
        {"key": "nuvio", "name": "Nuvio", "kind": "nuvio", "icon": "nuvio", "icon_class": "",
         "description": "Sync watch history and continue-watching progress",
         "account": nuvio_connection,
         "account_label": (
             f"{nuvio_connection.email}, "
             + (nuvio_connection.nuvio_profile_name or f"Profile {nuvio_connection.nuvio_profile_id}")
         ) if nuvio_connection else ""},
        {"key": "trakt", "name": "Trakt", "kind": "oauth", "icon": "trakt", "icon_class": "text-trakt",
         "description": "Sync watched history, ratings and lists", "connect_url": reverse("trakt_connect")},
        {"key": "simkl", "name": "Simkl", "kind": "oauth", "icon": "simkl", "icon_class": "text-simkl",
         "description": "Import history and anime progress", "connect_url": reverse("simkl_connect")},
        {"key": "wetrakr", "name": "WeTrakr", "kind": "oauth", "icon": "wetrakr", "icon_class": "text-ink-dim",
         "description": "Sync watched history and ratings", "connect_url": reverse("wetrakr_connect")},
        {"key": "tmdb", "name": "TMDB", "kind": "oauth", "icon": "tmdb", "icon_class": "text-tmdb",
         "description": "Sync favorites and watchlist (movies and TV)", "connect_url": reverse("tmdb_connect"),
         "help": "You sign in on TMDB, and Spool never sees your password."},
        {"key": "mal", "name": "MyAnimeList", "kind": "oauth", "icon": "myanimelist", "icon_class": "text-mal",
         "description": "Sync anime list, progress and ratings", "connect_url": reverse("mal_connect")},
        {"key": "anilist", "name": "AniList", "kind": "username", "icon": "anilist", "icon_class": "text-anilist",
         "description": "Sync your anime list and progress by username",
         "help": "Your list has to be public. There is nothing to sign in to, and Spool only reads it."},
        {"key": "kitsu", "name": "Kitsu", "kind": "username", "icon": "kitsu", "icon_class": "text-kitsu",
         "description": "Sync your anime library and progress by username",
         "help": "Your list has to be public. There is nothing to sign in to, and Spool only reads it."},
    ]
    for row in rows:
        if row["kind"] != "nuvio":
            row["account"] = external_accounts.get(row["key"])
            if row["key"] == "wetrakr" and row["account"]:
                row["signed_out"] = _wetrakr_signed_out(row["account"])
            if row["key"] in ("anilist", "kitsu") and row["account"]:
                row["account_label"] = f"Reading the list of {row['account'].external_username}"
            else:
                row.setdefault("account_label", "")
        elif row["account"]:
            from . import nuvio_jobs

            # 0.220.1: a quiet note while Nuvio has asked for a break.
            row["nuvio_break"] = bool(nuvio_jobs.break_until(row["account"]))
        row["configured"] = True if row["kind"] in ("username", "nuvio") else bool(configured.get(row["key"]))
        row["connected"] = row["account"] is not None
        # Danger zone's "Disconnect and wipe": the services whose imported history it can find again.
        row["wipeable"] = row["key"] in ("trakt", "simkl", "wetrakr", "mal", "nuvio")
        if row["kind"] == "oauth" and not row["configured"]:
            row["help"] = f"Not available yet. Ask your server owner to set up {row['name']} first."
    return rows


def _avatar_swatches(profile):
    """The colours Settings > Account offers: the eight in the picker, plus the
    profile's own when it is one of the older palette's (so what they have now
    stays selectable). [{"hex", "name"}]."""
    swatches = [{"hex": hex_color, "name": name, "tone": avatar_tone(hex_color)} for hex_color, name in PROFILE_AVATAR_COLORS]
    if profile.avatar_color not in {s["hex"] for s in swatches}:
        swatches.insert(0, {"hex": profile.avatar_color, "name": "Current colour", "tone": profile.avatar_tone})
    return swatches


def _profile_now_watching(profile):
    """The newest thing this profile watched in the last two weeks, for the
    "How housemates see you" preview - the line the Activity feed would show.
    Local data only (the title's stored poster and the episode numbers): the
    Settings page makes no TMDB call for it. None when there is nothing recent."""
    event = (
        WatchEvent.objects.filter(profile=profile, watched_at__gte=timezone.now() - timedelta(days=14))
        .select_related("title", "episode")
        .order_by("-watched_at")
        .first()
    )
    if event is not None:
        # Mockup 30: "Watched today, 07:48" - the day, then the clock time in
        # the profile's own 12/24-hour format.
        from .templatetags.tracker_extras import day_header

        when = timezone.localtime(event.watched_at)
        day = day_header(when.date())
        day = day.lower() if day in ("Today", "Yesterday") else day
        clock = when.strftime("%H:%M") if profile.time_format == "24h" else when.strftime("%I:%M %p").lstrip("0")
        event.watched_label = f"Watched {day}, {clock}"
    return event


def _attach_last_activity(profiles, viewer):
    """Settings > Profiles (mockup 38): what each person did last, as one
    short sentence on p.last_activity - "Watching Low Orbit now." or
    "Watched today.". Only for profiles that share their activity (and the
    viewer's own), the same share_activity rule as the household popup, so
    an owner sees nothing a member keeps private. One query for everyone."""
    from django.db.models import Max

    visible = [p.pk for p in profiles if p.share_activity or p.pk == viewer.pk]
    last = dict(
        WatchEvent.objects.filter(profile_id__in=visible)
        .values("profile_id")
        .annotate(latest=Max("watched_at"))
        .values_list("profile_id", "latest")
    )
    tz = selectors.profile_zoneinfo(viewer)
    today = timezone.now().astimezone(tz).date()
    for p in profiles:
        p.last_activity = ""
        if p.pk not in visible:
            continue
        if p.watching_now is not None:
            p.last_activity = f"Watching {p.watching_now.name} now."
            continue
        latest = last.get(p.pk)
        if latest is None:
            continue
        days = (today - latest.astimezone(tz).date()).days
        if days <= 0:
            p.last_activity = "Watched today."
        elif days == 1:
            p.last_activity = "Watched yesterday."
        elif days < 30:
            p.last_activity = f"Watched {days} days ago."
        else:
            local = latest.astimezone(tz)
            p.last_activity = f"Last watched {local.day} {local:%b %Y}."


def _schedule_settings_context(request, profile):
    """Settings > My schedule. After a refused save (the same start and end
    time) the form shows once more as it was typed, with the message - see
    schedule_views.schedule_save; nothing of it was saved."""
    from django.http import QueryDict

    refused = request.session.pop(schedule_views.FORM_SESSION_KEY, None)
    if refused:
        post = QueryDict(mutable=True)
        for key, values in (refused.get("post") or {}).items():
            post.setlist(key, values)
        return schedule_views._settings_context(
            profile, schedule_views.typed_plan(profile, post), refused.get("errors") or {}
        )
    return schedule_views._settings_context(profile, planner.get_plan(profile))


def _settings_page_context(request, profile):
    """Shared context for the merged Settings/My Profile/Admin Dashboard
    page - settings_view, my_profile, and admin_dashboard all render the
    same template off this, so every section's data needs to be present
    regardless of which of the three URLs was actually hit. The
    owner-only Admin sections' data is only computed when the profile
    actually is one, so a non-owner's response never carries it at all -
    the template's own {% if profile.is_owner %} then has real data to
    gate, not just markup hidden by CSS."""
    external_accounts = {a.provider: a for a in ExternalAccount.objects.filter(profile=profile)}
    nuvio_connection_row = NuvioConnection.objects.filter(profile=profile).first()
    other_owner_exists = Profile.objects.filter(user__is_superuser=True).exclude(pk=profile.pk).exists()
    push_devices = list(profile.push_subscriptions.all())
    context = {
        "profile": profile,
        "notification_table": notification_prefs.table(profile),
        "schedule_settings": _schedule_settings_context(request, profile),
        # "Your week with this" (mockup 33): the stored plan only, never replanned here.
        "schedule_upcoming": planner.upcoming(profile),
        "schedule_time_format": schedule_views._time_format_str(profile),
        "push_devices": push_devices,
        "push_ready": bool(
            (profile.push_notifications_enabled and profile.get_push_notification_urls().strip()) or push_devices
        ),
        "connected_providers": set(external_accounts.keys()),
        "external_accounts": external_accounts,
        # Nuvio's connect status is per-viewer, same as Trakt/Simkl's own
        # connect status above - not admin-only, so this lives outside
        # the `if profile.is_owner:` block below.
        "nuvio_connection": nuvio_connection_row,
        "languages": DISCOVER_LANGUAGES,
        "discover_regions": DISCOVER_REGIONS,
        # The model's label for the dashboard is "Dashboard"; the nav and
        # everywhere else call it Home (mockup 31). Relabelled here so the
        # stored value and its migration stay as they are.
        # Settings > API and sharing: the outside Wrapped switch can only be turned
        # on once an outside service has a read-only report key.
        "outside_wrapped_ready": ServiceAPIKey.objects.filter(scope="reports:read").exists(),
        "landing_pages": [
            (value, "Home" if value == Profile.LandingPage.DASHBOARD else label)
            for value, label in Profile.LandingPage.choices
        ],
        "wrapped_card_stats": _wrapped_card_stats(),
        "wrapped_hidden": _wrapped_hidden(profile),
        "wrapped_preview": _wrapped_preview(profile),
        "trakt_configured": bool(instance_config.get_trakt_credentials()[0]),
        "simkl_configured": bool(instance_config.get_simkl_credentials()[0]),
        "wetrakr_configured": bool(instance_config.get_wetrakr_credentials()[0]),
        "wetrakr_redirect_uri": instance_config.get_wetrakr_redirect_uri(),
        # SPL-63: the device code, or "the other way" (WeTrakr's approval
        # link and, with an out-of-band Redirect URI, the code box) - one
        # panel, never both.
        "wetrakr_device": _wetrakr_device_context(request),
        "timezones": PROFILE_TIMEZONES,
        "timezone_groups": PROFILE_TIMEZONE_GROUPS,
        "server_time_zone": django_settings.TIME_ZONE,
        "server_time_zone_city": timezone_city(django_settings.TIME_ZONE),
        "avatar_swatches": _avatar_swatches(profile),
        "bio_max_length": PROFILE_BIO_MAX_LENGTH,
        "name_max_length": PROFILE_NAME_MAX_LENGTH,
        "max_avatar_bytes": MAX_AVATAR_IMAGE_SIZE,
        "connected_apps_count": len(external_accounts) + (1 if nuvio_connection_row else 0),
        "profile_now_watching": _profile_now_watching(profile),
        "connected_app_rows": _connected_app_rows(
            external_accounts,
            nuvio_connection_row,
            {
                "trakt": bool(instance_config.get_trakt_credentials()[0]),
                "simkl": bool(instance_config.get_simkl_credentials()[0]),
                "wetrakr": bool(instance_config.get_wetrakr_credentials()[0]),
                "tmdb": bool(instance_config.get_tmdb_api_key()),
                "mal": bool(instance_config.get_mal_credentials()[0]),
            },
        ),
        "profile_form_config": json.dumps(
            {
                "name": profile.display_name,
                "bio": profile.bio,
                "color": profile.avatar_color,
                # Stored key -> the muted colour it is drawn in (Q32).
                "tones": {s["hex"]: s["tone"] for s in _avatar_swatches(profile)},
                "photoUrl": profile.avatar_image.url if profile.avatar_image else "",
                "bioMax": PROFILE_BIO_MAX_LENGTH,
                "nameMax": PROFILE_NAME_MAX_LENGTH,
                "maxBytes": MAX_AVATAR_IMAGE_SIZE,
                "nameCheckUrl": reverse("profile_name_check"),
            }
        ),
        "can_delete_own_account": not profile.is_owner or other_owner_exists,
        "api_tokens": profile.api_tokens.all(),
        "max_api_tokens": ApiToken.MAX_TOKENS_PER_PROFILE,
        **_security_card_context(profile),
        **_backup_card_context(request, profile),
        **_transfer_activity_context(profile),
    }
    connected_total = sum(1 for row in context["connected_app_rows"] if row["connected"])
    context["any_connected_app"] = connected_total > 0
    context["sole_connected_app"] = connected_total == 1  # Sync now is the amber button only when it is alone
    if profile.is_owner:
        all_profiles = list(Profile.objects.select_related("user", "watching_title").order_by("display_name"))
        _attach_last_activity(all_profiles, profile)
        db_engine = django_settings.DATABASES["default"]["ENGINE"].rsplit(".", 1)[-1]
        context.update(
            {
                "backup_redirect_uris": {
                    kind: request.build_absolute_uri(reverse("backup_callback", args=[kind]))
                    for kind in ("gdrive", "dropbox")
                },
                "gdrive_backup_configured": all(instance_config.get_backup_credentials("gdrive")),
                "dropbox_backup_configured": all(instance_config.get_backup_credentials("dropbox")),
                "profiles": all_profiles,
                "owner_profiles": [p for p in all_profiles if p.is_owner],
                "member_profiles": [p for p in all_profiles if not p.is_owner],
                "cfg": InstanceConfig.load(),
                "tmdb_configured": bool(instance_config.get_tmdb_api_key()),
                "mal_configured": bool(instance_config.get_mal_credentials()[0]),
                "mdblist_configured": bool(instance_config.get_mdblist_api_key()),
                "fanart_configured": bool(instance_config.get_fanart_api_key()),
                **_doesthedogdie_card_context(),
                "sso_shared_secret_configured": bool(instance_config.get_spool_wrapped_config()[1]),
                "service_api_keys": ServiceAPIKey.objects.all(),
                "django_version": ".".join(map(str, django.VERSION[:3])),
                "db_engine": db_engine,
                "db_name": {"postgresql": "PostgreSQL", "sqlite3": "SQLite", "mysql": "MySQL"}.get(db_engine, db_engine),
                "merge_previewed": _merge_previewed(request),
                "tmdb_removed_rows": _tmdb_removed_rows(),
                "debug": django_settings.DEBUG,
                "time_zone": django_settings.TIME_ZONE,
                "audit_log": AdminAuditLogEntry.objects.select_related("actor")[:15],
                **_logs_tab_context(request),
                **_integration_rows_context(request),
            }
        )
    return context


# "Where do I find these?" (mockup 39): only links already in this repo's docs
# (.env.example, docs/IMPORTING.md, docs/BACKUPS.md). Services whose official
# page isn't recorded there link to Spool's own setup guide instead.
_SPOOL_DOCS = "https://github.com/aljaz-h/spool-tracker/blob/master/docs/"
INTEGRATION_HELP_LINKS = {
    "tmdb": _SPOOL_DOCS + "CONFIGURATION.md#environment-variables-env",
    "mdblist": "https://mdblist.com/api",
    "fanart": "https://fanart.tv/get-an-api-key/",
    "doesthedogdie": "https://api.doesthedogdie.com/api/3.0",
    "trakt": _SPOOL_DOCS + "IMPORTING.md#trakt--simkl--wetrakr",
    "simkl": _SPOOL_DOCS + "IMPORTING.md#trakt--simkl--wetrakr",
    "wetrakr": "https://wetrakr.com/profile/settings/api",
    "mal": "https://myanimelist.net/apiconfig",
    "gdrive": _SPOOL_DOCS + "BACKUPS.md#google-drive-and-dropbox",
    "dropbox": "https://www.dropbox.com/developers/apps",
}


def _integration_status(service):
    """Settings > Integrations' status for one service (mockup 39), only from
    what Spool already stores - never a fresh request on page load:
    "not_set_up" with no key; "working" when the last request that used the
    key is recorded as a success; "key_not_working" only when the last one is
    recorded as refused because of the key itself; otherwise "on"."""
    if not instance_config.key_is_set(service):
        return "not_set_up"
    if service == "mdblist":
        # MDBList has no per-person tokens, so a 401/403 can only be the key.
        last_ok = TitleRatingsCache.objects.filter(last_fetched_at__isnull=False).aggregate(m=Max("last_fetched_at"))["m"]
        last_fail = (
            DataLog.objects.filter(action=DataLog.Action.MDBLIST_REFRESH, status=DataLog.Status.FAILED)
            .order_by("-created_at").values("created_at", "detail").first()
        )
        if last_fail and (last_ok is None or last_fail["created_at"] > last_ok):
            return "key_not_working" if last_fail["detail"].startswith("unauthorized") else "on"
        return "working" if last_ok else "on"
    if service in ("trakt", "simkl", "wetrakr", "mal", "tmdb"):
        from .models import SyncLog

        # A failed sync can be one person's expired sign-in rather than the
        # server's key, so a failure never reads as "Key not working" here.
        last = (
            SyncLog.objects.filter(provider=service, status__in=[SyncLog.Status.SUCCESS, SyncLog.Status.FAILED])
            .order_by("-started_at", "-id").values_list("status", flat=True).first()
        )
        return "working" if last == SyncLog.Status.SUCCESS else "on"
    if service == "doesthedogdie":
        # Only the saved copies - never a request on page load.
        last = ContentWarnings.objects.exclude(status=ContentWarnings.Status.PENDING).order_by("-last_attempt_at").first()
        if last and last.error_code == "unauthorized":
            return "key_not_working"
        return "working" if ContentWarnings.objects.filter(status=ContentWarnings.Status.OK).exists() else "on"
    if service in ("gdrive", "dropbox"):
        from .models import BackupDestination

        dest = BackupDestination.objects.filter(kind=service).exclude(last_success_at=None, last_error="")
        newest = dest.order_by("-last_success_at").values("last_success_at", "last_error").first()
        if newest and newest["last_success_at"] and not newest["last_error"]:
            return "working"
        return "on"
    return "on"


def _doesthedogdie_card_context():
    """The DoesTheDogDie card: whether a key is set, this month's requests
    and how many titles are saved. Reads only; never a request."""
    from . import content_warnings

    configured = bool(instance_config.get_doesthedogdie_api_key())
    if not configured:
        return {"doesthedogdie_configured": False}
    use = content_warnings.usage()
    return {
        "doesthedogdie_configured": True,
        "dtdd_usage": use,
        "dtdd_used_percent": min(100, round(100 * use["used"] / use["limit"])) if use["limit"] else 0,
        "dtdd_saved_titles": ContentWarnings.objects.filter(
            status__in=[ContentWarnings.Status.OK, ContentWarnings.Status.NOT_FOUND]
        ).count(),
    }


def _integration_rows_context(request):
    """Status, redirect address and help link for each Integrations row."""
    redirect = {
        name: request.build_absolute_uri(reverse(f"{name}_callback"))
        for name in ("trakt", "simkl", "wetrakr", "mal")
    }
    return {
        "integration_status": {s: _integration_status(s) for s in INTEGRATION_HELP_LINKS},
        "integration_help": INTEGRATION_HELP_LINKS,
        "oauth_redirect_uris": redirect,
    }


# Settings has 12 sections (mockups 30-41). Tabs that were folded into
# another section keep working: an old ?tab= link redirects to the section
# that holds it now (logs_tab picks the Logs sub-tab, the fragment scrolls
# to the card).
SETTINGS_TAB_ALIASES = {
    "security": ("account", "", "security"),
    "danger": ("account", "", "danger-zone"),
    "backups": ("data", "", "backups"),
    "activity_log": ("logs", "changes", ""),
    "query_performance": ("logs", "queries", ""),
}


def _settings_tab_alias_redirect(request):
    """A redirect for a GET with an old settings ?tab= key, else None."""
    if request.method != "GET":
        return None
    alias = SETTINGS_TAB_ALIASES.get(request.GET.get("tab", ""))
    if alias is None:
        return None
    tab, logs_tab, fragment = alias
    params = request.GET.copy()
    params["tab"] = tab
    if logs_tab:
        params["logs_tab"] = logs_tab
    # Built from the settings route, never from request.path (CodeQL #21).
    # /profile/ and /admin-dashboard/ render the same settings page, and the
    # ?tab= in the address picks the tab, so they all land in the same place.
    url = f"{reverse('settings')}?{params.urlencode()}"
    return redirect(url + (f"#{fragment}" if fragment else ""))


@login_required
def settings_view(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    if (alias := _settings_tab_alias_redirect(request)) is not None:
        return alias
    # Mockup 30 / Q8: a bare /settings/ opens Account and security. Every
    # redirect back here names its tab, so none of them relies on this default.
    return render(request, "tracker/settings.html", {**_settings_page_context(request, profile), "active_tab": "account"})


@login_required
def discover_preference_options(request):
    """Preferences tab's genre/provider chip pickers - lazily loaded
    (settings/preferences.html loads it when the tab is shown) rather than baked into
    _settings_page_context, which settings_view/my_profile/admin_dashboard
    all share and render unconditionally on every hit regardless of which
    tab a viewer actually opens. tmdb.genres()/watch_provider_catalog()
    are real (if 6h-cached) TMDB calls - paying that cost on every single
    Settings-family page load, including the vast majority that never
    touch Preferences, isn't worth it when a one-time per-session fetch
    on actually opening the tab does the same job."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    # Each list on its own: if TMDB is down (or the key is missing) one failing
    # call can't turn the whole fragment into an error that leaves the page's
    # placeholder up for good - an empty list shows a plain message instead.
    def safely(call):
        try:
            return call() or []
        except Exception:
            logging.getLogger(__name__).exception("discover_preference_options: TMDB lookup failed")
            return []

    providers = safely(lambda: tmdb.watch_provider_catalog("movie", region=profile.preferred_region))
    saved = set(profile.preferred_provider_ids or [])
    for provider in providers:
        # Picked if any of the service's plans was saved (an older pick may be a plan's id).
        provider["selected"] = bool(set(tmdb.provider_ids_of(provider)) & saved)
    context = {
        "profile": profile,
        "discover_genres": safely(lambda: tmdb.genres("movie")),
        "discover_providers": providers,
    }
    return render(request, "tracker/partials/discover_preference_options.html", context)


def _api_tokens_card_context(profile):
    return {
        "profile": profile,
        "api_tokens": profile.api_tokens.all(),
        "max_api_tokens": ApiToken.MAX_TOKENS_PER_PROFILE,
    }


@login_required
@require_POST
def create_api_token(request):
    """Settings -> Integrations "Custom Player" card's "+ Add token" form -
    one named token per app/device, up to ApiToken.MAX_TOKENS_PER_PROFILE.
    The cap is enforced here, not just hidden client-side once 5 already
    exist - a direct POST past that point still needs to be rejected."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    name = request.POST.get("name", "").strip()[:60]
    if not name:
        messages.error(request, "Give the token a name so you can tell it apart later.")
    elif profile.api_tokens.count() >= ApiToken.MAX_TOKENS_PER_PROFILE:
        messages.error(request, f"You can have at most {ApiToken.MAX_TOKENS_PER_PROFILE} tokens - delete one first.")
    else:
        ApiToken.objects.create(profile=profile, name=name, token=ApiToken.generate_value())
        messages.success(request, "New API token generated - update your player's config with it.")
    return render(request, "tracker/partials/api_tokens_card.html", _api_tokens_card_context(profile))


@login_required
@require_POST
def regenerate_api_token(request, pk):
    """Rotates one token's value in place, keeping its name - the old
    value stops working the moment this returns (see ApiToken.regenerate),
    same as the single-token version this replaced."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    token = get_object_or_404(ApiToken, pk=pk, profile=profile)
    token.regenerate()
    messages.success(request, "New API token generated - update your player's config with it.")
    return render(request, "tracker/partials/api_tokens_card.html", _api_tokens_card_context(profile))


@login_required
@require_POST
def delete_api_token(request, pk):
    """Frees up a slot toward ApiToken.MAX_TOKENS_PER_PROFILE - whatever
    was using this token starts getting 401s immediately."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    token = get_object_or_404(ApiToken, pk=pk, profile=profile)
    token.delete()
    messages.success(request, "Token deleted.")
    return render(request, "tracker/partials/api_tokens_card.html", _api_tokens_card_context(profile))


@login_required
def admin_dashboard(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    if (alias := _settings_tab_alias_redirect(request)) is not None:
        return alias
    return render(request, "tracker/settings.html", {**_settings_page_context(request, profile), "active_tab": "profiles"})


@login_required
def logs_table_partial(request):
    """The Logs tab's self-polling fragment - settings_logs_table.html
    gives itself hx-trigger="every 4s" whenever a row is still "running",
    re-requesting this view until a poll comes back with nothing running
    left, at which point the returned fragment carries no trigger and
    htmx stops on its own (no JS timer to manage)."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    return render(request, "tracker/partials/settings_logs_table.html", _logs_tab_context(request))


@login_required
@require_POST
def logs_attention_dismiss(request):
    """"Dismiss" on the Logs tab's "Needs attention" strip: what is listed now
    is hidden for this profile; anything that goes wrong later shows again.
    The runs themselves stay in the log, still marked."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    profile.logs_attention_dismissed_at = timezone.now()
    profile.save(update_fields=["logs_attention_dismissed_at"])
    return render(request, "tracker/partials/settings_logs_table.html", _logs_tab_context(request))


_INSTANCE_CONFIG_FIELDS = [
    "trakt_client_id", "trakt_client_secret",
    "simkl_client_id", "simkl_client_secret",
    "wetrakr_client_id", "wetrakr_client_secret", "wetrakr_redirect_uri",
    "mal_client_id", "mal_client_secret",
    "tmdb_api_key", "mdblist_api_key", "fanart_api_key", "doesthedogdie_api_key",
    "spool_wrapped_url", "sso_shared_secret",
    "google_client_id", "google_client_secret",
    "dropbox_app_key", "dropbox_app_secret",
]
_INSTANCE_CONFIG_PROVIDER_DISPLAY_NAMES = {
    "trakt": "Trakt", "simkl": "Simkl", "wetrakr": "WeTrakr", "mal": "MyAnimeList",
    "tmdb": "TMDB", "mdblist": "MDBList", "fanart": "Fanart.tv", "doesthedogdie": "DoesTheDogDie",
}
_INSTANCE_CONFIG_CLEARABLE = {**_INSTANCE_CONFIG_PROVIDER_DISPLAY_NAMES, "gdrive": "Google Drive", "dropbox": "Dropbox"}


def _render_server_integrations(request, profile):
    """Re-renders the Server Integrations tab in place instead of
    redirecting, echoing back whatever fields were actually part of this
    POST (save/test/clear) - a fresh GET still never shows a previously-
    stored secret (see InstanceConfig's own docstring for why), but
    without this, saving or testing a field the admin just typed into
    made it look like the value had vanished, even though nothing was
    lost - blank only ever means "leave unchanged" here, not "clear"
    (reported live: exactly this confusion, twice - once after Test,
    once after Save)."""
    field_values = {f: v for f in _INSTANCE_CONFIG_FIELDS if (v := request.POST.get(f, "").strip())}
    context = {
        **_settings_page_context(request, profile),
        "active_tab": "server_integrations",
        "integration_field_values": field_values,
    }
    return render(request, "tracker/settings.html", context)


@login_required
@require_POST
def save_instance_config(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    cfg = InstanceConfig.load()
    # Blank submitted value = "leave as-is", not "clear it" (see
    # clear_instance_config_field for the explicit way to actually clear
    # a field) - a blank field only ever means the admin didn't type a
    # replacement.
    for field in [
        "trakt_client_id", "simkl_client_id", "wetrakr_client_id", "mal_client_id",
        "spool_wrapped_url", "google_client_id", "dropbox_app_key",
    ]:
        value = request.POST.get(field, "").strip()
        if value:
            setattr(cfg, field, value)
    # The Redirect URI is shown pre-filled (it is not a secret), so for it a
    # blank submission means "clear it" - the way to go back to Spool's own
    # callback without wiping the client ID and secret too.
    if "wetrakr_redirect_uri" in request.POST:
        cfg.wetrakr_redirect_uri = request.POST["wetrakr_redirect_uri"].strip()
    # Secret fields are encrypted at rest (see InstanceConfig's own
    # get_*/set_* accessors) - set_* handles the encryption, so these
    # can't go through the same plain setattr loop as the client ids above.
    for field, setter in [
        ("trakt_client_secret", cfg.set_trakt_client_secret),
        ("simkl_client_secret", cfg.set_simkl_client_secret),
        ("wetrakr_client_secret", cfg.set_wetrakr_client_secret),
        ("mal_client_secret", cfg.set_mal_client_secret),
        ("tmdb_api_key", cfg.set_tmdb_api_key),
        ("mdblist_api_key", cfg.set_mdblist_api_key),
        ("fanart_api_key", cfg.set_fanart_api_key),
        ("doesthedogdie_api_key", cfg.set_doesthedogdie_api_key),
        ("sso_shared_secret", cfg.set_sso_shared_secret),
        ("google_client_secret", cfg.set_google_client_secret),
        ("dropbox_app_secret", cfg.set_dropbox_app_secret),
    ]:
        value = request.POST.get(field, "").strip()
        if value:
            setter(value)
    if request.POST.get("keep_tmdb_copies_submitted"):
        # 0.215.0: the switch (tmdb_copies.py). Turned off, the copies of
        # titles still on TMDB go with the next nightly run.
        cfg.keep_tmdb_copies = bool(request.POST.get("keep_tmdb_copies"))
    cfg.save()
    messages.success(request, "Saved integration credentials.")
    return _render_server_integrations(request, profile)


# The encrypted field each Server Integrations "Clear" link empties.
_INSTANCE_CONFIG_SECRET_FIELD = {
    "gdrive": "encrypted_google_client_secret", "dropbox": "encrypted_dropbox_app_secret",
    "trakt": "encrypted_trakt_client_secret", "simkl": "encrypted_simkl_client_secret",
    "wetrakr": "encrypted_wetrakr_client_secret", "mal": "encrypted_mal_client_secret",
    "tmdb": "encrypted_tmdb_api_key", "fanart": "encrypted_fanart_api_key",
    "doesthedogdie": "encrypted_doesthedogdie_api_key", "mdblist": "encrypted_mdblist_api_key",
}


@login_required
@require_POST
def clear_instance_config_field(request, provider):
    """Server Integrations' "Clear" links - the only way to actually blank
    a previously-saved credential, since a blank field on the main form
    always means "leave unchanged" (see save_instance_config). Clears the
    id+secret together for Trakt/Simkl (a client id without its secret,
    or vice versa, isn't usable on its own) - falls back to whatever's in
    .env afterward, same as if it had never been set in the database."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    if provider not in _INSTANCE_CONFIG_CLEARABLE:
        raise Http404

    cfg = InstanceConfig.load()
    if provider == "gdrive":
        cfg.google_client_id = ""
        cfg.set_google_client_secret("")
    elif provider == "dropbox":
        cfg.dropbox_app_key = ""
        cfg.set_dropbox_app_secret("")
    elif provider == "trakt":
        cfg.trakt_client_id = ""
        cfg.set_trakt_client_secret("")
    elif provider == "simkl":
        cfg.simkl_client_id = ""
        cfg.set_simkl_client_secret("")
    elif provider == "wetrakr":
        cfg.wetrakr_client_id = ""
        cfg.wetrakr_redirect_uri = ""
        cfg.set_wetrakr_client_secret("")
    elif provider == "mal":
        cfg.mal_client_id = ""
        cfg.set_mal_client_secret("")
    elif provider == "tmdb":
        cfg.set_tmdb_api_key("")
    elif provider == "fanart":
        cfg.set_fanart_api_key("")
    elif provider == "doesthedogdie":
        cfg.set_doesthedogdie_api_key("")
    else:
        cfg.set_mdblist_api_key("")
    # The owner asked for it: a saved secret the current key can't read goes
    # too (an empty value given to a setter keeps one - tracker/crypto.py).
    setattr(cfg, _INSTANCE_CONFIG_SECRET_FIELD[provider], "")
    cfg.save()
    if provider == "doesthedogdie" and not instance_config.get_doesthedogdie_api_key():
        # Removing the key removes everything saved from them.
        from . import content_warnings

        content_warnings.forget_everything()
    messages.success(request, f"Cleared {_INSTANCE_CONFIG_CLEARABLE[provider]} credentials.")
    return _render_server_integrations(request, profile)


@login_required
@require_POST
def test_provider_credentials(request, provider):
    """Server Integrations' "Test connection" buttons - shares
    save_instance_config's own form (same fields; the button posts here
    instead via formaction) and the same blank-means-keep-existing
    convention: a field left blank tests whatever's already saved rather
    than nothing, so testing works both before and after hitting Save."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404

    if provider not in _INSTANCE_CONFIG_PROVIDER_DISPLAY_NAMES:
        raise Http404
    display_name = _INSTANCE_CONFIG_PROVIDER_DISPLAY_NAMES[provider]

    if provider == "trakt":
        credential = request.POST.get("trakt_client_id", "").strip() or instance_config.get_trakt_credentials()[0]
        caveat = " (this only confirms the client ID is live - Trakt only checks the secret during the OAuth flow, not here)"
    elif provider == "simkl":
        credential = request.POST.get("simkl_client_id", "").strip() or instance_config.get_simkl_credentials()[0]
        caveat = " (best effort - Simkl's API beyond OAuth isn't fully documented, see Server Integrations)"
    elif provider == "wetrakr":
        credential = request.POST.get("wetrakr_client_id", "").strip() or instance_config.get_wetrakr_credentials()[0]
        caveat = " (this only confirms the client ID is live - WeTrakr only checks the secret during the OAuth flow, not here)"
    elif provider == "mal":
        credential = request.POST.get("mal_client_id", "").strip() or instance_config.get_mal_credentials()[0]
        caveat = " (this only confirms the client ID is live - MyAnimeList only checks the secret during the OAuth flow, not here)"
    elif provider == "mdblist":
        credential = request.POST.get("mdblist_api_key", "").strip() or instance_config.get_mdblist_api_key()
        caveat = ""
    elif provider == "fanart":
        credential = request.POST.get("fanart_api_key", "").strip() or instance_config.get_fanart_api_key()
        caveat = ""
    elif provider == "doesthedogdie":
        credential = request.POST.get("doesthedogdie_api_key", "").strip() or instance_config.get_doesthedogdie_api_key()
        caveat = ""
    else:
        credential = request.POST.get("tmdb_api_key", "").strip() or instance_config.get_tmdb_api_key()
        caveat = ""

    if not credential:
        messages.error(request, f"No {display_name} credentials to test - fill in a value first.")
        return _render_server_integrations(request, profile)

    if provider == "doesthedogdie":
        _test_doesthedogdie(request, credential)
        return _render_server_integrations(request, profile)

    try:
        if provider == "trakt":
            trakt.test_credentials(credential)
        elif provider == "simkl":
            simkl.test_credentials(credential)
        elif provider == "wetrakr":
            wetrakr.test_credentials(credential)
        elif provider == "mal":
            myanimelist.test_credentials(credential)
        elif provider == "mdblist":
            mdblist.test_api_key(credential)
        elif provider == "fanart":
            fanart.test_api_key(credential)
        elif not tmdb.test_api_key(credential):
            raise requests.RequestException("TMDB reported the key as invalid")
    except requests.RequestException as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        reason = f"HTTP {status}" if status else str(e) or "couldn't reach the API"
        messages.error(request, f"{display_name} connection failed ({reason}).")
    else:
        messages.success(request, f"{display_name} connection succeeded{caveat}.")
    return _render_server_integrations(request, profile)


def _test_doesthedogdie(request, credential):
    """The key test is one counted request on the free plan, so it goes
    through the same monthly and per-minute counts as a lookup."""
    from . import content_warnings
    from .integrations import doesthedogdie

    try:
        content_warnings.send(doesthedogdie.test_api_key, credential)
    except content_warnings.MonthUsedUp:
        messages.error(request, "DoesTheDogDie: this month's requests are used up, so the key wasn't tested.")
    except content_warnings.Wait as e:
        messages.error(request, f"DoesTheDogDie: too many requests this minute - try again in {int(e.seconds)} seconds.")
    except content_warnings.Failed as e:
        reason = "the key was refused" if str(e) == "unauthorized" else str(e) or "couldn't reach the API"
        messages.error(request, f"DoesTheDogDie connection failed ({reason}). This used 1 request.")
    else:
        messages.success(request, "DoesTheDogDie connection succeeded. This used 1 of this month's requests.")


@login_required
@require_POST
def create_service_api_key(request):
    """Server Integrations' spool-wrapped card - mints a new ServiceAPIKey,
    always scope="reports:read" (the only scope this app currently
    issues; the field exists on the model for a future scope without a
    migration, not because there's a picker for it yet). Owner-only,
    unlike ApiToken minting - a ServiceAPIKey can read every opted-in
    profile's history, not just act as one profile, so this is squarely
    an admin action (see ServiceAPIKey's own docstring)."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    name = request.POST.get("name", "").strip()[:60]
    if not name:
        messages.error(request, "Give the key a name so you can tell it apart later.")
    else:
        ServiceAPIKey.objects.create(name=name, key=ServiceAPIKey.generate_value())
        messages.success(request, "New service API key generated - copy it into the other service's config now.")
    return _render_server_integrations(request, profile)


@login_required
@require_POST
def revoke_service_api_key(request, pk):
    """Deletes the key outright rather than a soft-revoke flag - nothing
    else references a ServiceAPIKey row (unlike ApiToken, which
    WatchEvent.source etc. never point at either), so there's no history
    to preserve by keeping a dead row around."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    key = get_object_or_404(ServiceAPIKey, pk=pk)
    key.delete()
    messages.success(request, "Service API key revoked.")
    return _render_server_integrations(request, profile)


@login_required
def manage_wrapped(request):
    """Server Integrations' "Manage Wrapped" button - signs a short-lived
    SSO token and redirects the browser into spool-wrapped's own admin UI
    (contract.md's "SSO handshake" section). itsdangerous embeds its own
    timestamp in the token; spool-wrapped enforces the 60-second expiry
    and replay protection on its side (see that repo's app/auth.py) - this
    side only needs to sign, not track anything itself. The exact
    serializer class and salt ("spool-wrapped-sso") matter: spool-wrapped
    verifies with itsdangerous.URLSafeTimedSerializer using that same
    salt, and its wire format doesn't match django.core.signing's, so
    these two must agree exactly or every handshake fails silently."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    spool_wrapped_url, sso_shared_secret = instance_config.get_spool_wrapped_config()
    if not spool_wrapped_url or not sso_shared_secret:
        messages.error(request, "Set spool-wrapped's URL and shared secret in Server Integrations first.")
        return redirect("admin_dashboard")
    serializer = URLSafeTimedSerializer(sso_shared_secret, salt="spool-wrapped-sso")
    token = serializer.dumps({"iss": "spool", "sub": request.user.username})
    return redirect(f"{spool_wrapped_url.rstrip('/')}/auth/sso?token={token}")


@login_required
@require_POST
def save_log_retention(request):
    """Logs tab's "Keep logs for N days" field - auto-saves on change,
    same hx-post/hx-trigger=change/204-no-content convention as
    save_privacy/save_appearance. Blank clears it back to "keep forever"
    (PositiveIntegerField's null, not 0 - 0 days would mean "delete
    everything nightly", not "don't prune", so blank has to map to None
    rather than being coerced to 0). Actual pruning happens nightly via
    tasks.prune_old_logs - saving this only changes what that task does
    on its next run, nothing is deleted immediately."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    cfg = InstanceConfig.load()
    raw = request.POST.get("log_retention_days", "").strip()
    if not raw:
        cfg.log_retention_days = None
    else:
        try:
            cfg.log_retention_days = max(1, min(3650, int(raw)))
        except ValueError:
            return HttpResponse(status=204)
    cfg.save(update_fields=["log_retention_days"])
    return HttpResponse(status=204)


@login_required
def sync_log(request):
    """Moved into Settings' Logs tab - kept as a redirect so old
    bookmarks/links to this URL still land somewhere useful."""
    return redirect(f"{reverse('settings')}?tab=logs")


@login_required
def change_credentials(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.must_change_credentials:
        return redirect("dashboard")

    if request.method == "POST":
        if ratelimit.is_rate_limited(request, "change_credentials", limit=10, window_seconds=300):
            messages.error(request, "Too many attempts. Please wait a few minutes and try again.")
            return render(request, "tracker/change_credentials.html", {"profile": profile})
        new_username = request.POST.get("username", "").strip()
        new_password = request.POST.get("password", "")
        confirm_password = request.POST.get("confirm_password", "")
        if not new_username or not new_password:
            messages.error(request, "Username and password are both required.")
        elif new_password != confirm_password:
            messages.error(request, "Passwords don't match.")
        elif len(new_password) < 8:
            messages.error(request, "Password must be at least 8 characters.")
        elif User.objects.filter(username=new_username).exclude(pk=request.user.pk).exists():
            messages.error(request, f'Username "{new_username}" is already taken.')
        else:
            request.user.username = new_username
            request.user.set_password(new_password)
            request.user.save()
            profile.must_change_credentials = False
            profile.save(update_fields=["must_change_credentials"])
            # Changing the password rotates the session auth hash - without
            # this the user would be immediately logged out by their own
            # password change and have to sign back in with the new one.
            update_session_auth_hash(request, request.user)
            messages.success(request, "Your username and password have been updated.")
            return redirect("dashboard")

    return render(request, "tracker/change_credentials.html", {"profile": profile})


MAX_AVATAR_IMAGE_SIZE = 5 * 1024 * 1024  # 5MB - a profile picture, not a photo album


def _is_valid_image_upload(uploaded_file):
    """Confirms the uploaded bytes actually decode as an image (Pillow),
    rather than trusting the browser-supplied filename/content-type -
    those are just client-side hints, not a security boundary. verify()
    consumes the file, so the caller needs to seek(0) before actually
    using it (for a save, a second read, etc.)."""
    from PIL import Image, UnidentifiedImageError

    try:
        Image.open(uploaded_file).verify()
    except (UnidentifiedImageError, OSError):
        return False
    return True


def _display_name_problem(profile, name):
    """Why `name` can't be this profile's display name, or "" when it can. The
    name a profile already has is always fine (an older duplicate stays until it
    is changed); otherwise it has to fit and be unique on the server,
    ignoring case."""
    if not name:
        return "Display name is required."
    if len(name) > PROFILE_NAME_MAX_LENGTH:
        return f"Display name has to be {PROFILE_NAME_MAX_LENGTH} characters or fewer."
    if name != profile.display_name and Profile.objects.filter(display_name__iexact=name).exclude(pk=profile.pk).exists():
        return "Another profile already uses that name."
    return ""


@login_required
@require_GET
def profile_name_check(request):
    """Settings > Account's "is this name free" check while typing. Answers
    only yes/no and the same message the save would give - profile names are
    already visible to everyone on the server."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    problem = _display_name_problem(profile, request.GET.get("name", "").strip())
    return JsonResponse({"available": not problem, "message": problem or "Available"})


@login_required
def my_profile(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404

    if request.method == "POST" and request.POST.get("action") == "update_profile":
        display_name = request.POST.get("display_name", "").strip()
        avatar_color = request.POST.get("avatar_color", "").strip()
        bio = request.POST.get("bio", "").strip()
        name_error = _display_name_problem(profile, display_name)
        if name_error:
            messages.error(request, name_error)
            return redirect("my_profile")
        # An older, longer bio is kept while it is unchanged; anything new has to fit.
        if len(bio) > PROFILE_BIO_MAX_LENGTH and bio != profile.bio:
            messages.error(request, f"Bio has to be {PROFILE_BIO_MAX_LENGTH} characters or fewer.")
            return redirect("my_profile")

        profile.display_name = display_name
        profile.bio = bio
        if avatar_color in AVATAR_COLOR_CHOICES:
            profile.avatar_color = avatar_color
        update_fields = ["display_name", "avatar_color", "bio"]

        if request.POST.get("remove_photo"):
            profile.avatar_image.delete(save=False)
            update_fields.append("avatar_image")
        elif request.FILES.get("avatar_image"):
            uploaded = request.FILES["avatar_image"]
            if uploaded.size > MAX_AVATAR_IMAGE_SIZE:
                messages.error(request, "That image is too large. Please use one under 5MB.")
                return redirect("my_profile")
            if not _is_valid_image_upload(uploaded):
                messages.error(request, "That file doesn't look like a valid image.")
                return redirect("my_profile")
            uploaded.seek(0)
            profile.avatar_image = uploaded
            update_fields.append("avatar_image")

        profile.save(update_fields=update_fields)
        messages.success(request, "Saved.")
        return redirect("my_profile")

    if request.method == "POST" and request.POST.get("action") == "change_password":
        # "Change password" is in Account and security (the old Security
        # tab), in its own card - every redirect out of this branch lands
        # on that card (Alpine's tab state reads the URL param over the
        # view's own hardcoded active_tab below).
        security_tab_url = reverse("my_profile") + "?tab=account#security"
        if ratelimit.is_rate_limited(request, "change_password", limit=10, window_seconds=300):
            messages.error(request, "Too many attempts. Please wait a few minutes and try again.")
            return redirect(security_tab_url)
        current_password = request.POST.get("current_password", "")
        new_password = request.POST.get("new_password", "")
        confirm_password = request.POST.get("confirm_password", "")
        if not request.user.check_password(current_password):
            messages.error(request, "Current password is incorrect.")
        elif not new_password:
            messages.error(request, "New password is required.")
        elif new_password != confirm_password:
            messages.error(request, "New passwords don't match.")
        elif len(new_password) < 8:
            messages.error(request, "Password must be at least 8 characters.")
        else:
            request.user.set_password(new_password)
            request.user.save()
            # Same reason as change_credentials above - without this the
            # user's own password change immediately logs them out.
            update_session_auth_hash(request, request.user)
            messages.success(request, "Password changed.")
        return redirect(security_tab_url)

    if (alias := _settings_tab_alias_redirect(request)) is not None:
        return alias
    return render(request, "tracker/settings.html", {**_settings_page_context(request, profile), "active_tab": "account"})


def _security_card_context(profile, backup_codes_to_show=None, error=None):
    """Settings → Security's own card (settings_security_card.html) is a
    self-contained htmx fragment, same pattern as api_tokens_card.html -
    setup/verify/disable all swap just this card, not the whole
    settings page. Not-yet-enabled always carries a totp_secret (a fresh
    one generated and persisted here the first time this is rendered
    with none set) so the QR code stays the same one across page
    reloads mid-setup - see Profile.totp_secret's own docstring for why
    a stable-but-unconfirmed secret, not an ephemeral one regenerated on
    every view, is what avoids a scan that silently never gets used.

    error is a plain context key, not messages.error() - toasts.html's
    own docstring is explicit that the toast stack only ever drains on a
    full page load, never an htmx partial swap, so a message queued from
    here (this always renders just this one card, via hx-swap) would sit
    unseen until some unrelated later page happened to trigger a full
    reload. Rendered inline in the template instead, same reasoning
    recommendation_result.html's own plain error/reply context already
    uses for exactly this class of htmx-only response."""
    if not profile.totp_enabled and not profile.totp_secret:
        profile.totp_secret = totp.generate_secret()
        profile.save(update_fields=["totp_secret"])
    context = {"profile": profile, "error": error}
    if not profile.totp_enabled:
        context["totp_qr_data_uri"] = totp.provisioning_qr_data_uri(profile.totp_secret, profile.user.username)
        context["totp_secret_display"] = profile.totp_secret
    if backup_codes_to_show:
        context["backup_codes_to_show"] = backup_codes_to_show
    return context


@login_required
def settings_security_card(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    return render(request, "tracker/partials/settings_security_card.html", _security_card_context(profile))


@login_required
@require_POST
def enable_totp(request):
    """Settings → Security's "Turn on" flow - requires one real code back
    from whatever scanned the QR shown by _security_card_context before
    actually flipping totp_enabled (see Profile.totp_secret's own
    docstring for why), then issues this profile's one and only set of
    backup codes, shown in the response this once and never again in
    plaintext."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    if ratelimit.is_rate_limited(request, "totp_setup", limit=10, window_seconds=300):
        context = _security_card_context(profile, error="Too many attempts. Please wait a few minutes and try again.")
        return render(request, "tracker/partials/settings_security_card.html", context)
    if not totp.verify_code(profile.totp_secret, request.POST.get("code", "")):
        context = _security_card_context(profile, error="That code didn't match. Check your authenticator app and try again.")
        return render(request, "tracker/partials/settings_security_card.html", context)
    plain_codes = totp.generate_backup_codes()
    profile.totp_enabled = True
    profile.totp_backup_codes = totp.hash_backup_codes(plain_codes)
    profile.save(update_fields=["totp_enabled", "totp_backup_codes"])
    return render(
        request,
        "tracker/partials/settings_security_card.html",
        _security_card_context(profile, backup_codes_to_show=plain_codes),
    )


@login_required
@require_POST
def disable_totp(request):
    """Requires the account password again, not just being signed in -
    the same "prove it's really you" bar delete_own_account/change_password
    already set for anything this consequential, since turning 2FA back
    off is exactly what an attacker with a hijacked, still-logged-in
    session would want to do first."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    if ratelimit.is_rate_limited(request, "totp_disable", limit=10, window_seconds=300):
        context = _security_card_context(profile, error="Too many attempts. Please wait a few minutes and try again.")
        return render(request, "tracker/partials/settings_security_card.html", context)
    if not request.user.check_password(request.POST.get("current_password", "")):
        context = _security_card_context(profile, error="Current password is incorrect.")
        return render(request, "tracker/partials/settings_security_card.html", context)
    profile.totp_secret = ""
    profile.totp_enabled = False
    profile.totp_backup_codes = []
    profile.save(update_fields=["totp_secret", "totp_enabled", "totp_backup_codes"])
    return render(request, "tracker/partials/settings_security_card.html", _security_card_context(profile))


class TotpChallengeView(View):
    """Second step of login for a profile with 2FA enabled - SpoolLoginView's
    form_valid defers the actual auth_login() call to here once the
    password's already been verified, stashing which user is mid-login in
    the (still-anonymous) session rather than trusting a hidden form
    field, which anyone could tamper with to claim to be finishing
    someone else's login. GET with nothing pending (this page reloaded
    directly, a stale bookmark, the session having since expired) just
    sends them back to start over at the real login form."""

    template_name = "tracker/totp_challenge.html"

    def _pending_user(self, request):
        user_id = request.session.get("pending_2fa_user_id")
        return User.objects.filter(pk=user_id).first() if user_id else None

    def get(self, request):
        if self._pending_user(request) is None:
            return redirect("login")
        return render(request, self.template_name, {"auth_art_url": _auth_artwork_url()})

    def post(self, request):
        user = self._pending_user(request)
        if user is None:
            return redirect("login")
        if ratelimit.is_rate_limited(request, "totp_challenge", limit=10, window_seconds=300):
            messages.error(request, "Too many attempts. Please wait a few minutes and try again.")
            return render(request, self.template_name, {"auth_art_url": _auth_artwork_url()})
        profile = Profile.objects.filter(user=user).first()
        code = request.POST.get("code", "")
        verified = totp.verify_code(profile.totp_secret, code)
        if not verified:
            # A backup code is a fallback for "lost the authenticator
            # device entirely", not a second guess at the same code - only
            # tried once the real TOTP check has already failed, and
            # consumed (removed from the profile's remaining list) the
            # moment it succeeds, so it can never be reused.
            remaining = totp.consume_backup_code(profile.totp_backup_codes, code)
            if remaining is not None:
                profile.totp_backup_codes = remaining
                profile.save(update_fields=["totp_backup_codes"])
                verified = True
        if not verified:
            messages.error(request, "That code didn't match. You can also use one of your backup codes.")
            return render(request, self.template_name, {"auth_art_url": _auth_artwork_url()})

        remember_me = request.session.pop("pending_2fa_remember_me", True)
        next_url = request.session.pop("pending_2fa_next", "")
        request.session.pop("pending_2fa_user_id", None)
        auth_login(request, user)
        if not remember_me:
            request.session.set_expiry(0)
        return _safe_next_redirect(request, {"next": next_url}, redirect(_landing_page_url(profile.default_landing_page)))


@login_required
@require_POST
def delete_own_account(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    other_owner_exists = Profile.objects.filter(user__is_superuser=True).exclude(pk=profile.pk).exists()
    if profile.is_owner and not other_owner_exists:
        messages.error(request, "You're the only owner. Promote another profile to owner first.")
        return redirect("my_profile")

    display_name = profile.display_name
    AdminAuditLogEntry.objects.create(
        actor=profile, action=AdminAuditLogEntry.Action.PROFILE_SELF_DELETED, target_display_name=display_name
    )
    user = request.user
    logout(request)
    user.delete()  # cascades to the Profile via the OneToOne FK
    return redirect("login")


@login_required
@require_POST
def create_profile(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    username = request.POST.get("username", "").strip()
    password = request.POST.get("password", "")
    display_name = request.POST.get("display_name", "").strip()
    avatar_color = request.POST.get("avatar_color", "").strip()
    if not username or not password or not display_name:
        messages.error(request, "Username, password, and display name are all required.")
        return redirect("admin_dashboard")
    try:
        user = User.objects.create_user(username=username, password=password)
    except IntegrityError:
        messages.error(request, f'Username "{username}" is already taken.')
        return redirect("admin_dashboard")
    # No avatar_color kwarg unless one was actually chosen - letting the
    # model's own default (a random, not-already-taken palette color)
    # apply is better than a hardcoded fallback every new profile would
    # otherwise share.
    create_kwargs = {"user": user, "display_name": display_name}
    if avatar_color in AVATAR_COLOR_CHOICES:
        create_kwargs["avatar_color"] = avatar_color
    Profile.objects.create(**create_kwargs)
    AdminAuditLogEntry.objects.create(
        actor=profile, action=AdminAuditLogEntry.Action.PROFILE_CREATED, target_display_name=display_name
    )
    messages.success(request, f"Added profile for {display_name}.")
    return redirect("admin_dashboard")


@login_required
@require_POST
def delete_profile(request, profile_id):
    profile = Profile.objects.filter(user=request.user).first()
    target = get_object_or_404(Profile, pk=profile_id)
    if profile is None or not profile.is_owner:
        messages.error(request, "Only the server owner can remove profiles.")
    elif target.id == profile.id:
        messages.error(request, "You can't remove your own profile.")
    else:
        target_display_name = target.display_name
        target.user.delete()  # cascades to the Profile via the OneToOne FK
        AdminAuditLogEntry.objects.create(
            actor=profile, action=AdminAuditLogEntry.Action.PROFILE_REMOVED, target_display_name=target_display_name
        )
        messages.success(request, f"Removed {target_display_name}.")
    return redirect("admin_dashboard")


@login_required
@require_POST
def promote_to_owner(request, profile_id):
    profile = Profile.objects.filter(user=request.user).first()
    target = get_object_or_404(Profile, pk=profile_id)
    if profile is None or not profile.is_owner:
        messages.error(request, "Only the server owner can promote profiles.")
    elif target.is_owner:
        messages.error(request, f"{target.display_name} is already an owner.")
    else:
        target.user.is_superuser = True
        target.user.save(update_fields=["is_superuser"])
        AdminAuditLogEntry.objects.create(
            actor=profile, action=AdminAuditLogEntry.Action.PROFILE_PROMOTED, target_display_name=target.display_name
        )
        messages.success(request, f"{target.display_name} is now an owner.")
    return redirect("admin_dashboard")


@login_required
@require_POST
def demote_from_owner(request, profile_id):
    profile = Profile.objects.filter(user=request.user).first()
    target = get_object_or_404(Profile, pk=profile_id)
    if profile is None or not profile.is_owner:
        messages.error(request, "Only the server owner can demote profiles.")
    elif target.id == profile.id:
        messages.error(request, "You can't demote yourself - have another owner do it instead.")
    elif not target.is_owner:
        messages.error(request, f"{target.display_name} is already a member.")
    else:
        target.user.is_superuser = False
        target.user.save(update_fields=["is_superuser"])
        AdminAuditLogEntry.objects.create(
            actor=profile, action=AdminAuditLogEntry.Action.PROFILE_DEMOTED, target_display_name=target.display_name
        )
        messages.success(request, f"{target.display_name} is now a member.")
    return redirect("admin_dashboard")


@login_required
@require_POST
def admin_reset_password(request, profile_id):
    """Owner-only "Reset password" in the Profiles tab, for when a member
    forgets theirs and can't get to their own Change Password form. No
    update_session_auth_hash call here, unlike change_credentials/
    my_profile's own password changes - those exist specifically so a
    user's *own* change doesn't log out their *own* session; here the
    target is someone else's account, so their other active sessions
    should (and, via Django's normal session auth-hash check, will)
    become invalid on their next request - the correct outcome for an
    owner-forced reset."""
    profile = Profile.objects.filter(user=request.user).first()
    target = get_object_or_404(Profile, pk=profile_id)
    new_password = request.POST.get("new_password", "")
    confirm_password = request.POST.get("confirm_password", "")
    if profile is None or not profile.is_owner:
        messages.error(request, "Only the server owner can reset passwords.")
    elif target.id == profile.id:
        messages.error(request, "Use “Change password” in your Account tab to change your own password.")
    elif not new_password or new_password != confirm_password:
        messages.error(request, "Passwords don't match.")
    elif len(new_password) < 8:
        messages.error(request, "Password must be at least 8 characters.")
    else:
        target.user.set_password(new_password)
        target.user.save(update_fields=["password"])
        AdminAuditLogEntry.objects.create(
            actor=profile,
            action=AdminAuditLogEntry.Action.PROFILE_PASSWORD_RESET,
            target_display_name=target.display_name,
        )
        messages.success(request, f"Reset {target.display_name}'s password.")
    return redirect("admin_dashboard")


def _summarize_for_toast(output, max_lines=8):
    """Toast notifications (toasts.html) render in a fixed ~320px-wide box
    and auto-dismiss after 5 seconds - fine for the usual one-or-two-line
    command output, but merge_duplicate_titles can legitimately print one
    line per duplicate found, and a real library's first-ever run of it
    can easily find dozens. Caps what actually lands in the toast; the
    command's own full stdout is still there in the server's own logs
    (see settings.LOGGING) for anyone who needs the complete list."""
    lines = output.splitlines()
    if len(lines) <= max_lines:
        return output
    shown = lines[:max_lines]
    return "\n".join(shown) + f"\n... and {len(lines) - max_lines} more line(s) - see the server logs for the full list."


def _query_stats_response(request, profile):
    from django.db import connection

    from tracker import query_stats

    sort = request.POST.get("sort") or request.GET.get("sort")
    return render(request, "tracker/partials/settings_query_stats.html", query_stats.snapshot(connection, sort))


@login_required
def query_stats_partial(request):
    """Settings -> Server -> "Query performance": the slowest queries and
    probable missing indexes from Postgres's own statistics. Lazy-loaded
    (HTMX) the first time the tab is opened. Owner only - it shows the
    app's SQL."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    return _query_stats_response(request, profile)


@login_required
@require_POST
def query_stats_reset(request):
    """Clears pg_stat_statements so the next window starts clean (handy right
    after a fix). No-op unless the extension is actually ready."""
    from django.db import connection

    from tracker import query_stats

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    if query_stats.status(connection) == query_stats.READY:
        query_stats.reset(connection)
    return _query_stats_response(request, profile)


def _tmdb_removed_rows():
    """Settings > Maintenance's list of titles TMDB removed (0.215.0)."""
    rows = []
    for title in tmdb_copies.removed_titles():
        ref = tmdb_copies.tmdb_ref(title)
        candidate = None
        if title.tmdb_candidate_id:
            candidate = (
                Title.objects.filter(external_ids__tmdb=str(title.tmdb_candidate_id)).exclude(pk=title.pk).first()
            )
        source = other_sources.for_title(title)
        rows.append({
            "title": title,
            "ref": f"{ref[0]}/{ref[1]}" if ref else "",
            # 0.215.2: a show another episode list answers for, and the
            # watched episodes that list doesn't have (never deleted).
            "source": source,
            "source_on": other_sources.saved_on(title) if source else None,
            "mismatches": other_sources.mismatches(title) if source else [],
            "saved_on": tmdb_copies.copy_saved_on(title),
            "candidate_id": title.tmdb_candidate_id,
            "candidate": candidate,
        })
    return rows


def _owner_or_404(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    return profile


@login_required
@require_POST
def tmdb_removed_look_again(request, pk):
    """Maintenance: is a removed title back on TMDB (or moved)? (0.215.0)"""
    _owner_or_404(request)
    title = get_object_or_404(Title, pk=pk, tmdb_removed_on__isnull=False)
    result = tmdb_copies.look_again(title)
    text = {
        "back": f"{title.name} is back on TMDB.",
        "moved": f"{title.name} is on TMDB under a new entry now.",
        "gone": f"{title.name} is still not on TMDB.",
        "down": "TMDB couldn't be reached. Try again later.",
    }[result]
    (messages.success if result in ("back", "moved") else messages.info)(request, text)
    return redirect(f"{reverse('admin_dashboard')}?tab=maintenance")


@login_required
@require_POST
def tmdb_removed_use_id(request, pk):
    """Maintenance: point a removed title at another TMDB entry, by its id
    or its themoviedb.org address (0.215.0). The entry must exist on TMDB."""
    _owner_or_404(request)
    title = get_object_or_404(Title, pk=pk, tmdb_removed_on__isnull=False)
    back = f"{reverse('admin_dashboard')}?tab=maintenance"
    raw = request.POST.get("tmdb_id", "").strip()
    match = re.match(r"\s*(\d+)", raw.rstrip("/").rsplit("/", 1)[-1])
    ref = tmdb_copies.tmdb_ref(title)
    if not match or not ref:
        messages.error(request, "Enter a TMDB id, like 37854, or the title's themoviedb.org address.")
        return redirect(back)
    kind, old_id = ref
    new_id = int(match.group(1))
    if new_id == old_id:
        messages.error(request, "That's the entry TMDB removed.")
        return redirect(back)
    try:
        found = tmdb_copies._fetch(f"{kind}/{new_id}")
    except tmdb_copies.Gone:
        found = False
    if found is None:
        messages.error(request, "TMDB couldn't be reached. Try again later.")
        return redirect(back)
    if not found:
        messages.error(request, f"TMDB has no {'movie' if kind == 'movie' else 'show'} with the id {new_id}.")
        return redirect(back)
    other = Title.objects.filter(external_ids__tmdb=str(new_id)).exclude(pk=title.pk).first()
    tmdb_copies.move_to(title, kind, old_id, new_id)
    if other:
        messages.success(
            request,
            f"{title.name} now uses TMDB's {kind}/{new_id}. {other.name} already had it: "
            "Merge duplicate titles below can combine the two.",
        )
    else:
        messages.success(request, f"{title.name} now uses TMDB's {kind}/{new_id}.")
    return redirect(back)


@login_required
@require_POST
def run_merge_duplicates(request):
    """Maintenance tab - wraps management/commands/merge_duplicate_titles.py,
    which is pure DB queries with no external calls, so both preview and
    commit run inline rather than dispatching to Celery (unlike the three
    TMDB-touching backfills below). A preview doesn't change anything, so
    it doesn't write a DataLog row; a commit always does, even "no
    duplicates found" - that's still a completed run worth showing in the
    Logs tab."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404

    commit = request.POST.get("mode") == "commit"
    # Merge stays off until a preview has been looked at (mockup 40) - checked
    # here too, not only by the disabled button.
    if commit and not _merge_previewed(request):
        messages.error(request, "Preview the duplicates first, then merge.")
        return redirect(f"{reverse('admin_dashboard')}?tab=maintenance")
    buf = StringIO()
    call_command("merge_duplicate_titles", *(["--commit"] if commit else []), stdout=buf)
    output = buf.getvalue().strip()

    if commit:
        request.session.pop(MERGE_PREVIEWED_KEY, None)
        DataLog.objects.create(
            profile=profile,
            action=DataLog.Action.MERGE_DUPLICATES,
            status=DataLog.Status.SUCCESS,
            detail=(output.splitlines()[-1][:255] if output else ""),
        )
        messages.success(request, _summarize_for_toast(output) if output else "Done.")
    else:
        request.session[MERGE_PREVIEWED_KEY] = timezone.now().timestamp()
        messages.info(request, _summarize_for_toast(output) if output else "No duplicate titles found.")
    return redirect(f"{reverse('admin_dashboard')}?tab=maintenance")


MERGE_PREVIEWED_KEY = "merge_previewed_at"
MERGE_PREVIEW_FRESH_FOR = 60 * 60  # seconds a preview keeps Merge open


def _merge_previewed(request):
    """True while this browser previewed the duplicates within the last hour."""
    at = request.session.get(MERGE_PREVIEWED_KEY)
    return bool(at) and timezone.now().timestamp() - at < MERGE_PREVIEW_FRESH_FOR


# Logs' "Run now" on a nightly job that didn't run (mockup 41): the same task
# its own schedule runs (scheduling.py), queued once, right away.
NIGHTLY_JOB_TASKS = {
    DataLog.Action.RELEASE_SYNC: tasks.sync_release_schedules,
    DataLog.Action.RELEASE_NOTIFICATIONS: tasks.generate_release_notifications,
    DataLog.Action.UPDATE_CHECK: tasks.check_for_new_version,
    DataLog.Action.WATCHLIST_STALE: tasks.generate_watchlist_stale_notifications,
    DataLog.Action.LOG_RETENTION: tasks.prune_old_logs,
    DataLog.Action.RECLASSIFY_ANIME: tasks.reclassify_anime_titles,
}


@login_required
@require_POST
def run_nightly_job(request, action):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner or action not in NIGHTLY_JOB_TASKS:
        raise Http404
    _dispatch_sync_task_safely(NIGHTLY_JOB_TASKS[action], [])
    messages.success(request, f"{DataLog.Action(action).label} started. It shows up here when it's done.")
    return redirect(f"{reverse('settings')}?tab=logs")


@login_required
def maintenance_counts(request):
    """Settings > Maintenance's "3 titles missing" / "None missing" next to
    the two jobs where a count means something (mockup 40). Loaded by HTMX
    only once the Maintenance section is on screen, so Settings itself stays
    as fast as before; two COUNT queries. Owners only, like the jobs."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    no_tmdb = ~Q(external_ids__has_key="tmdb") | Q(external_ids__tmdb="") | Q(external_ids__tmdb=None)
    counts = {
        # Same rule as backfill_posters: no poster, or no TMDB id.
        "posters": Title.objects.filter(Q(poster_url="") | no_tmdb).count(),
        # Same rule as backfill_genres: has a TMDB id but no genres.
        "genres": Title.objects.filter(genres__isnull=True).exclude(no_tmdb).distinct().count(),
    }
    from . import title_details

    return render(request, "tracker/partials/maintenance_counts.html", {
        "counts": counts, "details": title_details.progress(),
    })


# (task, DataLog.Action, is_async, provider) - "is_async" ones make one
# TMDB call per title with a deliberate throttle (see each command's own
# docstring) and can run well past a normal request's timeout for a real
# library, so they dispatch to Celery instead of running inline like
# backfill_rewatches. provider="tmdb" for the three that actually call
# TMDB (lets Settings' Logs tab Provider filter find them); rewatches is
# pure DB work, no provider.
MAINTENANCE_TASKS = {
    "backfill_posters": (tasks.run_backfill_posters, DataLog.Action.BACKFILL_POSTERS, True, "tmdb"),
    "backfill_genres": (tasks.run_backfill_genres, DataLog.Action.BACKFILL_GENRES, True, "tmdb"),
    "backfill_completion": (tasks.run_backfill_completion, DataLog.Action.BACKFILL_COMPLETION, True, "tmdb"),
    "backfill_rewatches": (None, DataLog.Action.BACKFILL_REWATCHES, False, ""),
}


@login_required
@require_POST
def run_maintenance_task(request, task_key):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or not profile.is_owner:
        raise Http404
    if task_key not in MAINTENANCE_TASKS:
        raise Http404
    task, action, is_async, provider = MAINTENANCE_TASKS[task_key]

    if is_async:
        log = DataLog.objects.create(
            profile=profile, action=action, provider=provider, status=DataLog.Status.RUNNING
        )
        _dispatch_sync_task_safely(task, [log.id])
        messages.success(request, "Started. Check the Logs tab in a bit.")
    else:
        buf = StringIO()
        call_command(task_key, stdout=buf)
        output = buf.getvalue().strip()
        DataLog.objects.create(
            profile=profile,
            action=action,
            provider=provider,
            status=DataLog.Status.SUCCESS,
            detail=(output.splitlines()[-1][:255] if output else ""),
        )
        messages.success(request, output or "Done.")
    return redirect(f"{reverse('admin_dashboard')}?tab=maintenance")


@login_required
@require_POST
def save_appearance(request):
    """One endpoint for every Appearance control (time format, default
    landing page, preferred language, Discover watched/watchlisted display,
    genre/provider/region preferences, interface animations) - each field
    only touches update_fields it actually received, so any single
    control's htmx submit (they each post independently, on change) leaves
    the others untouched."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    update_fields = []
    # Own hidden marker, not the checkbox's own name - same reasoning as
    # the genre/provider chip forms below: unchecked vanishes from POST
    # entirely, so "turned off" would otherwise be indistinguishable from
    # "a different control's form was submitted".
    if "animations_enabled_submitted" in request.POST:
        profile.animations_enabled = bool(request.POST.get("animations_enabled"))
        update_fields.append("animations_enabled")
    if "blur_unwatched_episodes_submitted" in request.POST:
        profile.blur_unwatched_episodes = bool(request.POST.get("blur_unwatched_episodes"))
        update_fields.append("blur_unwatched_episodes")
    for badge_field in ("show_badges", "badge_notifications", "badges_to_feed"):
        if f"{badge_field}_submitted" in request.POST:
            setattr(profile, badge_field, bool(request.POST.get(badge_field)))
            update_fields.append(badge_field)
    time_format = request.POST.get("time_format")
    if time_format in Profile.TimeFormat.values:
        profile.time_format = time_format
        update_fields.append("time_format")
    landing_page = request.POST.get("default_landing_page")
    if landing_page in Profile.LandingPage.values:
        profile.default_landing_page = landing_page
        update_fields.append("default_landing_page")
    if "preferred_language" in request.POST:
        language = request.POST.get("preferred_language", "")
        if language == "" or language in dict(DISCOVER_LANGUAGES):
            profile.preferred_language = language
            update_fields.append("preferred_language")
    # A hidden marker inside the genre/provider chip forms, not the
    # checkboxes' own name - unchecked checkboxes vanish from POST
    # entirely, so "every chip unchecked" (a legitimate "clear my
    # preference" submit) would otherwise be indistinguishable from
    # "this form wasn't the one submitted" (leave untouched).
    if "preferred_genre_ids_submitted" in request.POST:
        profile.preferred_genre_ids = [int(g) for g in request.POST.getlist("preferred_genre_ids") if g.isdigit()]
        update_fields.append("preferred_genre_ids")
    if "preferred_provider_ids_submitted" in request.POST:
        profile.preferred_provider_ids = [
            int(p) for p in request.POST.getlist("preferred_provider_ids") if p.isdigit()
        ]
        update_fields.append("preferred_provider_ids")
    if "preferred_region" in request.POST:
        region = request.POST.get("preferred_region", "")
        if region in dict(DISCOVER_REGIONS):
            profile.preferred_region = region
            update_fields.append("preferred_region")
    if "timezone" in request.POST:
        tzname = request.POST.get("timezone", "")
        if tzname == "" or tzname in PROFILE_TIMEZONES:
            profile.timezone = tzname
            update_fields.append("timezone")
    watched_display = request.POST.get("discover_watched_display")
    if watched_display in Profile.DiscoverDisplay.values:
        profile.discover_watched_display = watched_display
        update_fields.append("discover_watched_display")
    watchlisted_display = request.POST.get("discover_watchlisted_display")
    if watchlisted_display in Profile.DiscoverDisplay.values:
        profile.discover_watchlisted_display = watchlisted_display
        update_fields.append("discover_watchlisted_display")
    # One hidden marker for the whole Wrapped card (not one per checkbox)
    # since all three fields submit together from a single form here -
    # still needed at all because wrapped_enabled/wrapped_email_enabled
    # are plain checkboxes, which vanish from POST entirely when
    # unchecked (same reasoning as animations_enabled_submitted above).
    if "wrapped_settings_submitted" in request.POST:
        from .wrapped import service as wrapped_service

        profile.wrapped_recaps_enabled = bool(request.POST.get("wrapped_recaps_enabled"))
        # With "Make my recaps" off the switches under it are disabled, so the
        # page doesn't send them: keep their saved values for when it's back on.
        if profile.wrapped_recaps_enabled:
            profile.wrapped_monthly = bool(request.POST.get("wrapped_monthly"))
            profile.wrapped_yearly = bool(request.POST.get("wrapped_yearly"))
            profile.wrapped_year_in_review = bool(request.POST.get("wrapped_year_in_review"))
        profile.wrapped_hidden_stats = [
            key for key, _label in _wrapped_card_stats() if not request.POST.get(f"wrapped_show_{key}")
        ]
        webhook = request.POST.get("wrapped_webhook_url", "").strip()
        # Only a Discord webhook address is kept (the server posts to it); a
        # blank clears it, anything else is ignored and the old value stays.
        if not webhook or wrapped_service.is_discord_webhook(webhook):
            profile.wrapped_webhook_url = webhook
        # Posting to Discord is the person's own choice, never implied by
        # recaps being on or a webhook being saved.
        profile.wrapped_discord_enabled = bool(request.POST.get("wrapped_discord_enabled"))
        update_fields.extend(
            [
                "wrapped_recaps_enabled", "wrapped_monthly", "wrapped_yearly", "wrapped_year_in_review",
                "wrapped_hidden_stats", "wrapped_webhook_url", "wrapped_discord_enabled",
            ]
        )
    if "wrapped_sharing_submitted" in request.POST:
        # External Reports API sharing (Settings > API and sharing, mockup 37).
        # Off always works. On only once the owner has made a read-only report
        # key (Integrations > Outside Wrapped app) - without one nothing could
        # read it, so the switch is disabled on the page and refused here.
        wanted = bool(request.POST.get("wrapped_enabled"))
        if not wanted or ServiceAPIKey.objects.filter(scope="reports:read").exists():
            profile.wrapped_enabled = wanted
            update_fields.append("wrapped_enabled")
    if update_fields:
        profile.save(update_fields=update_fields)
    return HttpResponse(status=204)


@login_required
@require_POST
def save_privacy(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    # Absent entirely from POST when unchecked - a plain HTML checkbox,
    # same convention as import_lists/is_shared elsewhere in this app.
    profile.share_activity = bool(request.POST.get("share_activity"))
    profile.save(update_fields=["share_activity"])
    return HttpResponse(status=204)


@login_required
@require_POST
def save_notifications(request):
    """All toggles (and the push-notification card's textarea/master
    switch) submit together (one form, hx-trigger=change) - same
    reasoning as save_appearance bundling its own fields. A <textarea>'s
    own "change" event only fires on blur, not per keystroke, so
    push_notification_urls doesn't need its own debounce/separate form
    to avoid saving on every character typed.

    push_notification_urls only ever persists the subset that passes
    push.validate_urls's scheme allowlist - silently, not a rejected-
    save error: this endpoint's hx-swap="none" response body is never
    shown to the user (see toasts.html's own docstring - a
    messages.error() here would be set but never rendered, since
    nothing re-renders the page after this response), so there's no way
    to surface *which* URL got dropped and why from here. "Send test"
    is the real feedback loop for that - a full page redirect, so its
    own messages.error() actually shows - and it runs the exact same
    validate_urls check, same wording, before ever sending anything."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    profile.notification_prefs = notification_prefs.parse_post(profile, request.POST)
    profile.push_notifications_enabled = bool(request.POST.get("push_notifications_enabled"))
    valid_urls, _errors = push.validate_urls(request.POST.get("push_notification_urls", ""))
    profile.set_push_notification_urls("\n".join(valid_urls))
    profile.save(
        update_fields=[
            "notification_prefs", "push_notifications_enabled", "encrypted_push_notification_urls",
        ]
    )
    return HttpResponse(status=204)


@login_required
@require_POST
def test_push_notification(request):
    """Push notifications card's "Send test" button - fires immediately
    and synchronously (the person is sitting there waiting on an
    answer, not something to queue through Celery), against whatever is
    currently in the textarea rather than what's saved, so this works
    mid-edit without a save round-trip first - same "test what's in the
    form, not what's in the database" convention test_provider_credentials
    uses. Mutates a throwaway, unsaved copy of push_notification_urls on
    the profile instance rather than widening push.send()'s own
    signature just for this one caller.

    Scheme-allowlist rejections (push.validate_urls) get a specific,
    named error - unlike an actual delivery failure below, which stays
    deliberately generic (never reveals *why* a target failed - network
    unreachable vs. service down vs. bad credentials would all read
    identically, so this button can't become a reachability oracle for
    probing internal hosts). Naming the URL/scheme here is safe either
    way: it's a pure, local, pre-network string check against Spool's
    own supported-service list, not something that depends on - or
    reveals anything about - what's actually reachable from the server."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    raw_urls = request.POST.get("push_notification_urls", "")
    if not raw_urls.strip():
        messages.error(request, "Add at least one Apprise URL first.")
        return redirect(f"{reverse('settings')}?tab=notifications")
    valid_urls, errors = push.validate_urls(raw_urls)
    if errors:
        supported = ", ".join(sorted(set(push.ALLOWED_SCHEMES.values())))
        for error in errors:
            messages.error(request, f"{error} Supported: {supported}.")
        if not valid_urls:
            return redirect(f"{reverse('settings')}?tab=notifications")
    profile.set_push_notification_urls("\n".join(valid_urls))
    ok = push.send(profile, title="Spool test notification", message="If you can see this, push notifications are working.")
    if ok:
        messages.success(request, "Test notification sent - check your configured service(s).")
    else:
        messages.error(request, "Couldn't deliver a test notification - double-check the URL(s) above.")
    return redirect(f"{reverse('settings')}?tab=notifications")


def _notifications_badge_oob(request, profile):
    """Appended to an HTMX response body alongside the notifications
    panel fragment so the header bell's unread-count badge - outside
    the panel's own hx-target, and otherwise only ever refreshed by a
    full page reload - updates immediately after mark-as-read/mark-all/
    clear-all (see notification_badge.html's own docstring)."""
    count = Notification.objects.filter(profile=profile, in_app=True, read=False).count()
    return render_to_string(
        "tracker/partials/notification_badge.html",
        {"unread_notification_count": count, "oob": True},
        request=request,
    )


_SYSTEM_NOTIFICATION_KINDS = {Notification.Kind.SYNC_FAILED, Notification.Kind.SYSTEM_UPDATE}


def _notification_display_message(notification):
    """The row text once it's about to render under a date header that
    already carries the same information - only UPCOMING_RELEASE's own
    "Coming Sep 3: " prefix is stripped (NEW_RELEASE's "Now available: "
    is a status, not a date, so it stays - see
    _group_notifications_for_panel's own docstring). Splitting on the
    first ": " is safe even though a title's own name might contain a
    colon further into the string, since generate_release_notifications
    always builds this exact "Coming <when>: <label>" shape and <when>
    itself never contains a colon."""
    if notification.kind == Notification.Kind.UPCOMING_RELEASE:
        return notification.message.split(": ", 1)[-1]
    return notification.message


def _group_notifications_by_day(items, date_fn):
    """Buckets an already date_fn-sorted list into {"date", "items"}
    groups - same groupby-on-date shape as _group_history_by_day above,
    just parameterized on the date function since this is reused for two
    different date axes (see _group_notifications_for_panel)."""
    return [{"date": day, "items": list(day_items)} for day, day_items in groupby(items, key=date_fn)]


def _group_notifications_for_panel(items):
    """Splits a profile's recent notifications into the panel/full
    page's personal/system tabs (the same split the template's per-row
    x-show used to make client-side, moved server-side so a date header
    only ever appears on a tab that actually has something under it -
    see below), then within each tab into a "recent" activity feed and
    an "upcoming" calendar preview:

    - "recent" is everything except UPCOMING_RELEASE, grouped by when
      the notification itself fired (created_at's local date) - items
      arrive pre-sorted newest-first (Notification.Meta.ordering), and
      date only moves monotonically backward along that ordering, so
      groupby's adjacency requirement holds without an extra sort, same
      assumption _group_history_by_day's own docstring relies on.
    - "upcoming" is UPCOMING_RELEASE only, grouped by the release's own
      future date instead (re-sorted soonest-first first, since a
      reminder generated last night for a release 3 days out needs to
      file under *that* future date, not "today"). This is the "one is
      a past-tense confirmation, one is a future date" split - a lone
      "Now available: X" reads fine under "Today", but eight
      "Coming Sep 3: X" episode rows collapsing under one "Sep 3" header
      is the whole point of grouping this by release date at all.

    Doing this split in Python rather than filtering rows with Alpine at
    render time (as before) is what lets an empty tab/section simply
    never render its header at all, instead of an empty "Today" heading
    showing up on System because all of today's actual activity happens
    to be personal-kind."""
    now = timezone.now()
    result = {}
    for category, is_system in (("personal", False), ("system", True)):
        bucket = [n for n in items if (n.kind in _SYSTEM_NOTIFICATION_KINDS) == is_system]
        for n in bucket:
            n.display_message = _notification_display_message(n)
        upcoming = [
            n
            for n in bucket
            if n.kind == Notification.Kind.UPCOMING_RELEASE
            # Excludes a release whose date has since passed - nothing
            # here ever converts/removes an UPCOMING_RELEASE row once its
            # release_date is behind us (generate_release_notifications
            # only ever creates new NEW_RELEASE rows alongside it, never
            # touches the old one), so without this a reminder generated
            # a week ago for a release that already happened sits here
            # forever, and since it's the *oldest* release date, ascending
            # sort below puts it first - reading as the whole section
            # being backwards. A row with no release_schedule at all
            # (synthetic/test data) is kept, same as always.
            and not (n.release_schedule and n.release_schedule.release_date <= now)
        ]
        recent = [n for n in bucket if n.kind != Notification.Kind.UPCOMING_RELEASE]
        upcoming.sort(key=lambda n: n.release_schedule.release_date if n.release_schedule else n.created_at)
        result[category] = {
            # The tab's unread count (the panel's "For you 3").
            "unread": sum(1 for n in bucket if not n.read),
            "recent": _group_notifications_by_day(recent, lambda n: timezone.localtime(n.created_at).date()),
            "upcoming": _group_notifications_by_day(
                upcoming,
                lambda n: timezone.localtime(n.release_schedule.release_date if n.release_schedule else n.created_at).date(),
            ),
        }
    return result


def _render_notifications_panel(request, profile):
    items = list(
        Notification.objects.filter(profile=profile, in_app=True).select_related("title", "release_schedule", "release_schedule__episode")[:20]
    )
    context = {"has_notifications": bool(items), "groups": _group_notifications_for_panel(items)}
    response = render(request, "tracker/partials/notifications_panel.html", context)
    response.write(_notifications_badge_oob(request, profile))
    return response


@login_required
def nav_counts(request):
    """The navbar menus' small figures (selectors.nav_counts), as out-of-band
    spans. Loaded the first time a menu button is pointed at, so ordinary
    page loads run none of these queries."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        return HttpResponse("")
    return render(request, "tracker/partials/nav_counts.html", {"nc": selectors.nav_counts(profile)})


@login_required
def household_sheet(request):
    """The phone Household sheet's rows (partials/household_sheet_rows.html,
    0.216.0): everyone else in the household with what they did last and
    their level. Asked for when the sheet opens, so ordinary page loads run
    none of this. "What they did last" is the newest row the Household
    page's own feed would show for them (selectors._feed_raw_items, with its
    sharing rules: nothing from someone who turned activity sharing off),
    and "watching now" comes first when they are."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        return HttpResponse("")
    others = Profile.objects.exclude(pk=profile.pk).select_related("watching_title").order_by("display_name")
    rows = []
    for p in others:
        last = None
        if not p.watching_now:
            items, _ = selectors._feed_raw_items(1, profile_id=p.pk, kinds={"watched", "rated", "added_to_list"})
            last = items[0] if items else None
        level = badges.level_info(p.badge_xp).level if badges.visible_to(profile, p) else None
        rows.append({"p": p, "last": last, "level": level})
    return render(request, "tracker/partials/household_sheet_rows.html", {"rows": rows})


@login_required
def notifications_panel(request):
    """The header bell's dropdown content - also included directly on
    first page load in base.html, same self-swapping-partial pattern as
    the Stats heatmap/episode browser (an hx-get back to this same view
    re-renders it after mark-as-read)."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    return _render_notifications_panel(request, profile)


NOTIFICATIONS_LIST_PAGE_SIZE = 30


@login_required
def notifications_list(request):
    """The panel's "View all" footer link - the same row/date-grouping
    rendering as the dropdown (_group_notifications_for_panel), just
    over a full paginated queryset instead of a fixed top-20. Its own
    Mark all read/Clear all buttons and per-row dismiss all POST to the
    exact same views the dropdown uses, but as plain forms rather than
    htmx - this page can't render the dropdown's fragment shape, so
    those views redirect back here instead when the request isn't
    htmx (see mark_notification_read/mark_all_notifications_read/
    clear_all_notifications' own non-HTMX branches). That also means no
    live fade here the way the dropdown's own outerHTML swap gets -
    a plain full-page redirect instead."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    page_obj = Paginator(
        Notification.objects.filter(profile=profile, in_app=True).select_related(
            "title", "release_schedule", "release_schedule__episode"
        ),
        NOTIFICATIONS_LIST_PAGE_SIZE,
    ).get_page(request.GET.get("page"))
    items = list(page_obj.object_list)
    groups = _group_notifications_for_panel(items)
    _attach_notification_actions(profile, items)
    return render(
        request,
        "tracker/notifications.html",
        {
            "page_obj": page_obj, "has_notifications": bool(items), "groups": groups,
            "feed_buckets": _notification_week_buckets([n for n in items if n.kind != Notification.Kind.UPCOMING_RELEASE]),
            "watchlist_pk": WatchList.objects.filter(profile=profile, is_watchlist=True).values_list("pk", flat=True).first(),
        },
    )


def _notification_week_buckets(items):
    """Q28 / mockup 03: the page's feed under Today, Yesterday, Earlier this week
    (2 to 6 days ago), Last week (7 to 13) and then one group per month. Items
    arrive newest first. Each bucket says how its rows show their time."""
    today = timezone.localdate()
    buckets = []
    for n in items:
        d = timezone.localtime(n.created_at).date()
        age = (today - d).days
        if age <= 0:
            key, label, when = "today", "Today", "ago"
        elif age == 1:
            key, label, when = "yesterday", "Yesterday", "clock"
        elif age < 7:
            key, label, when = "week", "Earlier this week", "day"
        elif age < 14:
            key, label, when = "lastweek", "Last week", "day"
        else:
            key = d.strftime("%Y-%m")
            label = d.strftime("%B") if d.year == today.year else d.strftime("%B %Y")
            when = "day"
        if not buckets or buckets[-1]["key"] != key:
            buckets.append({"key": key, "label": label, "when": when, "items": []})
        buckets[-1]["items"].append(n)
    return buckets


def _attach_notification_actions(profile, items):
    """Q29 / mockup 03: what a row offers besides Remove. A new episode you haven't
    seen: Mark watched; the first episode of a later season: Start season N (its
    episode page); a recommendation to you: Add to watchlist. n.episode_line is
    "S3E8, Name" when the release knows its episode."""
    from .formatting import episode_code

    episodes = {
        n.pk: n.release_schedule.episode
        for n in items
        if n.kind == Notification.Kind.NEW_RELEASE and n.title_id and n.release_schedule and n.release_schedule.episode
    }
    seen = set(
        WatchEvent.objects.filter(profile=profile, episode__in=[e.pk for e in episodes.values()]).values_list("episode_id", flat=True)
    )
    on_watchlist = set(
        WatchListItem.objects.filter(
            watchlist__profile=profile, watchlist__is_watchlist=True,
            title_id__in=[n.title_id for n in items if n.title_id],
        ).values_list("title_id", flat=True)
    )
    for n in items:
        n.action = None
        ep = (n.release_schedule.episode if n.release_schedule else None)
        n.episode_line = (
            episode_code(ep.season, ep.episode) + (f", {ep.name}" if ep.name else "") if ep is not None else ""
        )
        if n.pk in episodes and episodes[n.pk].pk not in seen:
            e = episodes[n.pk]
            if e.episode == 1 and e.season > 1:
                n.action = {"kind": "start_season", "season": e.season, "episode": e}
            else:
                n.action = {"kind": "mark_watched", "episode": e}
        elif n.kind == Notification.Kind.RECOMMENDATION_RECEIVED and n.title_id and n.title_id not in on_watchlist:
            n.action = {"kind": "add_watchlist"}


@login_required
@require_POST
@live.changes("notif", title_from=None)
def remove_notification(request, pk):
    """Mockup 03's per-row Remove. The row leaves the app (in_app=False, read) but
    is kept, like a push-only row: the nightly release job keys on it, so
    deleting it would bring the same notification back the next night."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    Notification.objects.filter(pk=pk, profile=profile).update(in_app=False, read=True)
    if request.headers.get("HX-Request"):
        return _render_notifications_panel(request, profile)
    return _safe_next_redirect(request, request.POST, redirect("notifications_list"))


@login_required
@require_POST
@live.changes("notif", title_from=None)
def mark_notification_read(request, pk):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    notification = get_object_or_404(Notification, pk=pk, profile=profile)
    if not notification.read:
        notification.read = True
        notification.save(update_fields=["read"])
    if request.headers.get("HX-Request"):
        return _render_notifications_panel(request, profile)
    # Plain-form fallback for notifications_list.html's own dismiss
    # button, which isn't htmx (see notifications_list's own docstring
    # for why that page's dismiss doesn't share the dropdown's live
    # fade) - back to wherever the form said to return to, validated via
    # _safe_next_redirect same as login/logout's own ?next=.
    return _safe_next_redirect(request, request.POST, redirect("notifications_list"))


@login_required
@require_POST
@live.changes("notif", title_from=None)
def mark_all_notifications_read(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    Notification.objects.filter(profile=profile, in_app=True, read=False).update(read=True)
    if request.headers.get("HX-Request"):
        return _render_notifications_panel(request, profile)
    # notifications_list.html's own "Mark all read" button - a plain
    # form, not htmx, same reasoning as mark_notification_read's own
    # non-HTMX branch (that page can't render the dropdown's fragment
    # shape).
    return _safe_next_redirect(request, request.POST, redirect("notifications_list"))


@login_required
@require_POST
@live.changes("notif", title_from=None)
def clear_all_notifications(request):
    """The header bell's eraser button - deletes every one of this
    profile's notifications outright (not just marking them read, which
    mark_all_notifications_read already covers), same "empty the panel
    entirely" action Trakt/Simkl-style notification dropdowns offer."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    # Push-only rows (in_app=False) stay: they are what stops a release
    # that was already pushed from being pushed again.
    Notification.objects.filter(profile=profile, in_app=True).delete()
    if request.headers.get("HX-Request"):
        return _render_notifications_panel(request, profile)
    return _safe_next_redirect(request, request.POST, redirect("notifications_list"))


_CSV_FORMULA_TRIGGERS = ("=", "+", "-", "@")


def _csv_safe(value):
    """Neutralizes CSV/formula injection (OWASP's "CSV Injection") for a
    value about to be written to an exported CSV - a title name starting
    with =/+/-/@ is a formula trigger to Excel/Sheets/LibreOffice when
    this export is later opened as a spreadsheet, not just text to a
    plain viewer. A title is the only genuinely free-text field this
    export writes (it can arrive via CSV/JSON import, unlike the
    enum/numeric/date columns alongside it) - the ones most likely to
    carry an attacker-crafted string, since export_csv's own docstring's
    round-trip guarantee otherwise round-trips *any* title text straight
    from an import into this file, unmodified. Checked against the
    leading char after stripping whitespace, not value[0] directly - a
    leading space/tab before the trigger character still gets treated as
    a formula by some spreadsheet apps. Only prefixes when actually
    needed, so the overwhelming majority of titles are untouched and
    still round-trip through a re-import byte-for-byte - this only
    changes output for the rare title that already starts with one of
    these characters."""
    text = str(value)
    stripped = text.lstrip()
    if stripped and stripped[0] in _CSV_FORMULA_TRIGGERS:
        return "'" + text
    return value


@login_required
def export_csv(request):
    """Same column names csv_import.py's own COLUMN_ALIASES canonical
    keys use (title/media_type/year/season/episode/watched_at/rating), so
    a re-import of this exact file round-trips cleanly."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="spool-export-{timezone.localdate().isoformat()}.csv"'
    writer = csv.writer(response)
    writer.writerow(["title", "media_type", "year", "season", "episode", "watched_at", "rating"])
    events = (
        WatchEvent.objects.filter(profile=profile)
        .select_related("title", "episode")
        .order_by("watched_at")
    )
    written = 0
    for event in events:
        writer.writerow(
            [
                _csv_safe(event.title.name),
                event.title.media_type,
                event.title.year or "",
                event.episode.season if event.episode else "",
                event.episode.episode if event.episode else "",
                event.watched_at.isoformat(),
                event.user_rating or "",
            ]
        )
        written += 1
    DataLog.objects.create(
        profile=profile, action=DataLog.Action.EXPORT, status=DataLog.Status.SUCCESS,
        item_count=written, detail="CSV",
    )
    return response


@login_required
def export_trakt_json(request):
    """Trakt's own /sync/history shape (see integrations/trakt.py's
    fetch_history/upsert_history_items, which consume exactly this shape
    the other direction) - movie/show ids are only included when this
    Title actually carries a trakt/tmdb id in external_ids, which won't
    be true for anything that only ever came in via CSV import."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    events = (
        WatchEvent.objects.filter(profile=profile)
        .select_related("title", "episode")
        .order_by("watched_at")
    )
    items = []
    for event in events:
        ids = {}
        trakt_id = event.title.external_ids.get("trakt")
        if trakt_id:
            ids["trakt"] = trakt_id
        tmdb_id = event.title.external_ids.get("tmdb")
        if tmdb_id:
            ids["tmdb"] = int(tmdb_id) if str(tmdb_id).isdigit() else tmdb_id
            if event.title.external_ids.get("tmdb_kind"):
                ids["tmdb_kind"] = event.title.external_ids["tmdb_kind"]
        if event.episode:
            items.append(
                {
                    "type": "episode",
                    "watched_at": event.watched_at.isoformat(),
                    "show": {"title": event.title.name, "year": event.title.year, "ids": ids},
                    "episode": {
                        "season": event.episode.season,
                        "number": event.episode.episode,
                        "title": event.episode.name,
                    },
                }
            )
        else:
            items.append(
                {
                    "type": "movie",
                    "watched_at": event.watched_at.isoformat(),
                    "movie": {"title": event.title.name, "year": event.title.year, "ids": ids},
                }
            )
        if event.title.media_type == MediaType.ANIME:
            # Extra, non-Trakt field so Spool re-imports it as anime.
            items[-1]["media_type"] = MediaType.ANIME
    response = JsonResponse(items, safe=False, json_dumps_params={"indent": 2})
    filename = f"spool-trakt-export-{timezone.localdate().isoformat()}.json"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    DataLog.objects.create(
        profile=profile, action=DataLog.Action.EXPORT, status=DataLog.Status.SUCCESS,
        item_count=len(items), detail="Trakt JSON",
    )
    return response



@login_required
def export_spool_backup(request):
    """Spool's full backup (tracker/backup.py): history with ratings plus
    every list, the Watchlist included. Importing this file through the
    normal JSON import restores both."""
    from tracker import backup

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    data = backup.build_backup(profile)
    response = JsonResponse(data, json_dumps_params={"indent": 2})
    filename = f"spool-backup-{timezone.localdate().isoformat()}.json"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    list_items = sum(len(entry["items"]) for entry in data["lists"])
    DataLog.objects.create(
        profile=profile, action=DataLog.Action.EXPORT, status=DataLog.Status.SUCCESS,
        item_count=len(data["history"]) + list_items,
        detail=f"Spool backup ({len(data['lists'])} lists)",
    )
    return response

@login_required
def export_format_preview(request, fmt):
    """What an export in another service's layout would hold, before it is
    downloaded: each kind of data as exported, partly exported or left out."""
    from tracker import exports
    from tracker.exports import imdb_ids

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or fmt not in exports.FORMATS:
        raise Http404
    result_summary, _result, data = exports.preview(profile, fmt)
    imdb_missing = imdb_fillable = 0
    if fmt in ("letterboxd", "imdb"):
        imdb_missing, imdb_fillable = imdb_ids.missing(profile, data)
    return render(
        request,
        "tracker/export_preview.html",
        {
            "fmt": fmt,
            "fmt_label": exports.FORMAT_LABELS[fmt],
            "blurb": exports.BLURBS[fmt],
            "summary": result_summary,
            "will": [i for i in result_summary["items"] if i["status"] == "yes"],
            "partly": [i for i in result_summary["items"] if i["status"] == "partly"],
            "wont": [i for i in result_summary["items"] if i["status"] == "no"],
            "nothing": [i for i in result_summary["items"] if i["status"] == "nothing"],
            "percent": round(100 * result_summary["done"] / result_summary["counted"]) if result_summary["counted"] else 0,
            "imdb_missing": imdb_missing,
            "imdb_fillable": imdb_fillable,
            "filling": DataLog.objects.filter(
                profile=profile, action=DataLog.Action.FILL_IMDB_IDS, status=DataLog.Status.RUNNING
            ).exists(),
            "background": exports.is_large(profile),
            "keep_days": exports.KEEP_DAYS,
        },
    )


@login_required
@require_POST
def export_format_download(request, fmt):
    from tracker import exports

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or fmt not in exports.FORMATS:
        raise Http404
    if exports.is_large(profile):
        return _start_background_export(request, profile, fmt)
    handle, result_summary, result = exports.build_zip(profile, fmt)
    DataLog.objects.create(
        profile=profile, action=DataLog.Action.EXPORT, status=DataLog.Status.SUCCESS,
        item_count=sum(result.exported.get(k, 0) for k in ("history", "rewatches", "movie_ratings", "show_ratings", "season_ratings", "watchlist", "lists")),
        detail=f"{exports.FORMAT_LABELS[fmt]} ZIP ({result_summary['done']} of {result_summary['counted']} kinds of data)",
    )
    filename = f"{exports.FILE_STEMS[fmt]}-{timezone.localdate().isoformat()}.zip"
    return FileResponse(handle, as_attachment=True, filename=filename, content_type="application/zip")


def _start_background_export(request, profile, fmt):
    """A big library is built by a worker: a job, a Logs row and a notification
    that turns into the download link."""
    from tracker import exports

    label = exports.FORMAT_LABELS[fmt]
    job = ExportJob.objects.create(profile=profile, fmt=fmt)
    log = DataLog.objects.create(
        profile=profile, action=DataLog.Action.EXPORT, status=DataLog.Status.RUNNING, detail=f"{label} ZIP (building)"
    )
    note, _ = notifications.notify(
        profile, Notification.Kind.EXPORT_STATUS, lookup={"link": f"{reverse('settings')}?tab=data&export={job.id}"},
        message=f"Preparing your {label} export…", read=True,
    )
    job.data_log, job.notification = log, note
    job.save(update_fields=["data_log", "notification"])
    _dispatch_sync_task_safely(tasks.build_export, [job.id])
    messages.success(request, f"Your {label} export is being built. You will get a notification when it is ready.")
    return redirect(f"{reverse('settings')}?tab=data")


@login_required
def export_job_download(request, pk):
    from tracker import exports

    job = get_object_or_404(ExportJob, pk=pk, profile__user=request.user)
    path = exports.job_path(job)
    if path is None or exports.is_expired(job):
        messages.error(request, "That export is no longer available. Export again to get a fresh file.")
        return redirect(f"{reverse('settings')}?tab=data")
    filename = f"{exports.FILE_STEMS[job.fmt]}-{timezone.localdate(job.finished_at).isoformat()}.zip"
    return FileResponse(open(path, "rb"), as_attachment=True, filename=filename, content_type="application/zip")


@login_required
@require_POST
def export_fill_imdb_ids(request, fmt):
    """Starts the IMDb-id fill-in for this profile (a worker; one request to
    TMDB per title, once)."""
    from tracker import exports

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or fmt not in exports.FORMATS:
        raise Http404
    if DataLog.objects.filter(profile=profile, action=DataLog.Action.FILL_IMDB_IDS, status=DataLog.Status.RUNNING).exists():
        messages.info(request, "Already filling in IMDb IDs.")
    else:
        log = DataLog.objects.create(
            profile=profile, action=DataLog.Action.FILL_IMDB_IDS, provider="tmdb", status=DataLog.Status.RUNNING,
            detail="Looking up missing IMDb IDs",
        )
        _dispatch_sync_task_safely(tasks.fill_imdb_ids, [profile.id, log.id])
        messages.success(request, "Looking up the missing IMDb IDs. Reload this page in a bit.")
    return redirect("export_format_preview", fmt=fmt)


PROVIDER_MODULES = {"trakt": trakt, "simkl": simkl}
SYNC_TASKS = {
    "trakt": tasks.sync_trakt_history, "simkl": tasks.sync_simkl_history, "nuvio": tasks.sync_nuvio_history,
    "wetrakr": tasks.sync_wetrakr_history, "tmdb": tasks.sync_tmdb_lists, "mal": tasks.sync_mal_history,
    "anilist": tasks.sync_anilist_history, "kitsu": tasks.sync_kitsu_history,
}
# Anime lists read by public username - no OAuth app, so no server setup and
# nothing for an owner to configure (see tracker/integrations/animelist.py).
ANIME_LIST_PROVIDERS = {"anilist": "AniList", "kitsu": "Kitsu"}
# Providers whose FIRST connection goes through Import Review instead of
# an immediate sync (see oauth_callback) - grows as Simkl/Nuvio's own
# scan adapters (tasks.SCAN_HANDLERS) land in later stages. A provider
# missing here keeps today's connect-triggers-immediate-sync behavior
# unchanged, so half-wiring this set never leaves a provider connecting
# into a review session with no scan implementation behind it.
IMPORT_REVIEW_PROVIDERS = {"trakt", "simkl", "nuvio", "wetrakr", "tmdb", "mal", "anilist", "kitsu"}


def _begin_direction_choice(request, connection, provider):
    """A brand new connection does nothing until the person has said what
    it may do: it starts "not syncing" (so nothing can read or change
    their history before they choose) and goes straight to the choice."""
    connection.sync_direction = sync_direction.OFF
    connection.save(update_fields=["sync_direction"])
    scheduling.ensure_periodic_task(connection)
    messages.success(request, f"Connected to {_provider_name(provider)} - choose what Spool should do with it.")
    return redirect("sync_direction_setup", provider=provider)


def _provider_name(provider):
    return {"mal": "MyAnimeList", "nuvio": "Nuvio", "wetrakr": "WeTrakr", "anilist": "AniList", "kitsu": "Kitsu"}.get(
        provider, provider.title()
    )


def _start_import_review(profile, provider):
    """The scan that precedes a reviewed import: nothing is written until
    the person confirms it on the Import Review page."""
    session = ImportSession.objects.create(
        profile=profile, source=provider, status=ImportSession.Status.SCANNING,
        expires_at=timezone.now() + IMPORT_SESSION_EXPIRY,
    )
    _dispatch_sync_task_safely(tasks.scan_import_session, [session.id])
    return session


@login_required
def oauth_connect(request, provider):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    if provider == "tmdb":
        # TMDB has no client_id/client_secret pair at all - its v3
        # request-token flow (see tracker/integrations/tmdb_account.py's
        # own module docstring) just needs *a* valid TMDB API key, the
        # exact same one catalog lookups already use, so this branches
        # out before the generic client_id lookup below rather than
        # trying to make get_credentials() return something client_id-
        # shaped for a provider that doesn't have one.
        api_key = instance_config.get_tmdb_api_key()
        if not api_key:
            messages.error(
                request,
                "TMDB isn't configured on this server. Set a TMDB API key under "
                "Settings → Server Integrations, or via TMDB_API_KEY in the "
                "environment and restart.",
            )
            return redirect(f"{reverse('settings')}?tab=connected_apps")
        redirect_uri = request.build_absolute_uri(reverse("tmdb_callback"))
        try:
            request_token = tmdb_account.create_request_token(api_key)
        except requests.RequestException:
            messages.error(request, "Couldn't start the TMDB connection. Please try again.")
            return redirect(f"{reverse('settings')}?tab=connected_apps")
        # Survives only this one connect->approve->callback round trip -
        # read back and popped in oauth_callback below, never persisted
        # anywhere past that, same lifetime as wetrakr's own PKCE
        # verifier just below.
        request.session["tmdb_oauth_request_token"] = request_token
        return redirect(tmdb_account.authenticate_url(request_token, redirect_uri))
    client_id, _ = instance_config.get_credentials(provider)
    if not client_id:
        messages.error(
            request,
            f"{provider.title()} isn't configured on this server. Set it up under "
            f"Settings & Import → Admin, or via {provider.upper()}_CLIENT_ID / "
            f"{provider.upper()}_CLIENT_SECRET in the environment and restart.",
        )
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    state = secrets.token_urlsafe(24)
    request.session[f"{provider}_oauth_state"] = state
    redirect_uri = request.build_absolute_uri(reverse(f"{provider}_callback"))
    if provider == "wetrakr":
        return redirect(_start_wetrakr_other_way(request, client_id, state))
    if provider == "mal":
        # MyAnimeList also requires PKCE, but only supports the "plain"
        # method (challenge == verifier, no S256 - see
        # myanimelist.generate_pkce_pair) - same stash-in-session/read-
        # back-in-callback lifetime as WeTrakr's own verifier above.
        code_verifier, code_challenge = myanimelist.generate_pkce_pair()
        request.session["mal_oauth_verifier"] = code_verifier
        return redirect(myanimelist.authorize_url(redirect_uri, state, client_id, code_challenge))
    return redirect(PROVIDER_MODULES[provider].authorize_url(redirect_uri, state, client_id))


CONNECT_ACTIONS = {
    "trakt": DataLog.Action.TRAKT_CONNECT,
    "simkl": DataLog.Action.SIMKL_CONNECT,
    "wetrakr": DataLog.Action.WETRAKR_CONNECT,
    "tmdb": DataLog.Action.TMDB_CONNECT,
    "mal": DataLog.Action.MAL_CONNECT,
}


def _finish_tmdb_connect(request, profile):
    """oauth_callback's tmdb branch - a separate function the way Nuvio's
    own _finish_nuvio_connect is, since TMDB's callback carries none of
    the code/state GET params the shared OAuth2 flow above checks for
    (no state round trip at all - see oauth_connect's own tmdb branch
    for why that's safe here) and TMDB's "tokens" are a session_id +
    account_id, not an access/refresh token pair."""
    request_token = request.session.pop("tmdb_oauth_request_token", None)
    if not request_token:
        DataLog.objects.create(
            profile=profile, action=DataLog.Action.TMDB_CONNECT, provider="tmdb", status=DataLog.Status.FAILED,
            error_message="Connection request expired or was invalid.",
        )
        messages.error(request, "That connection request expired or was invalid. Please try connecting again.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    api_key = instance_config.get_tmdb_api_key()
    try:
        # create_session fails outright if the user denied the request
        # or the token's since expired - there's no separate "approved"
        # flag to check before this (see tmdb_account.py's own docstring).
        session_id = tmdb_account.create_session(api_key, request_token)
        account_id = tmdb_account.get_account_id(api_key, session_id)
    except requests.RequestException as e:
        # TMDB's v3 endpoints take api_key as a query param, which
        # RequestException's own str() echoes back via the request URL -
        # log the status code only, never the raw exception text, so the
        # key never ends up readable in DataLog.
        status = getattr(getattr(e, "response", None), "status_code", None)
        DataLog.objects.create(
            profile=profile, action=DataLog.Action.TMDB_CONNECT, provider="tmdb", status=DataLog.Status.FAILED,
            error_message=f"TMDB request failed (HTTP {status})" if status else "TMDB request failed",
        )
        messages.error(request, "Couldn't complete the TMDB connection. Please try again.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    account, created = ExternalAccount.objects.get_or_create(profile=profile, provider="tmdb")
    account.set_access_token(session_id)
    account.tmdb_account_id = account_id
    account.save(update_fields=["encrypted_access_token", "tmdb_account_id"])
    scheduling.ensure_periodic_task(account)
    DataLog.objects.create(
        profile=profile, action=DataLog.Action.TMDB_CONNECT, provider="tmdb", status=DataLog.Status.SUCCESS,
        detail="connected",
    )

    if created:
        return _begin_direction_choice(request, account, "tmdb")

    if sync_direction.allows_pull(account):
        _dispatch_sync_task_safely(SYNC_TASKS["tmdb"], [profile.id])
        messages.success(request, "Reconnected to TMDB. Syncing your lists now.")
    else:
        messages.success(request, f"Reconnected to TMDB. It is set to \"{account.get_sync_direction_display()}\".")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


# SPL-63: WeTrakr's device sign-in. The flow lives in the person's own
# session (the device_code is a one-time secret, kept like the PKCE verifier
# above), so a reload or a second tab shows the same code.
WETRAKR_DEVICE_SESSION = "wetrakr_device"
WETRAKR_DEVICE_ERRORS = {
    "expired": "The code expired before it was allowed on WeTrakr.",
    "denied": "Access was denied on WeTrakr.",
    "used": "That code was already used.",
    "invalid": "WeTrakr doesn't know that code any more.",
    "too_many": "Too many tries. WeTrakr allows 5 new codes every 15 minutes, so wait a few minutes.",
    "bad_key": "WeTrakr didn't accept this server's app key. Ask your server owner to check it.",
    "suspended": "WeTrakr has suspended this server's app key.",
    "not_set_up": "WeTrakr isn't set up on this server yet.",
    "failed": "Couldn't reach WeTrakr. Check the connection and try again.",
}
# Polled no faster than WeTrakr's interval; a "slow down" adds this much.
WETRAKR_SLOW_DOWN_SECONDS = 5
# "Use the other way": WeTrakr's approval page (the redirect sign-in) in
# place of the device code. Kept as {"url", "redirect_uri"} so a reload
# shows the same approval link and code box.
WETRAKR_OTHER_WAY_SESSION = "wetrakr_other_way"


def _start_wetrakr_other_way(request, client_id, state=None):
    """Sets up WeTrakr's redirect sign-in and returns its approval URL.
    Cancels any device code first: only one way is ever open."""
    state = state or secrets.token_urlsafe(24)
    request.session["wetrakr_oauth_state"] = state
    redirect_uri = _wetrakr_redirect_uri(request)
    # An out-of-band Redirect URI (urn:...) never comes back to Spool:
    # WeTrakr shows a code, which the user pastes into Connected apps.
    if _is_out_of_band(redirect_uri):
        request.session["wetrakr_awaiting_code"] = redirect_uri
    else:
        request.session.pop("wetrakr_awaiting_code", None)
    # WeTrakr requires PKCE on top of the plain authorization-code flow
    # Trakt/Simkl use - the verifier only ever needs to survive this one
    # connect->callback round trip, so it's stashed in the session the same
    # way `state` already is, never persisted anywhere past oauth_callback
    # (or wetrakr_paste_code) reading it back.
    code_verifier, code_challenge = wetrakr.generate_pkce_pair()
    request.session["wetrakr_oauth_verifier"] = code_verifier
    url = wetrakr.authorize_url(redirect_uri, state, client_id, code_challenge)
    request.session.pop(WETRAKR_DEVICE_SESSION, None)
    request.session[WETRAKR_OTHER_WAY_SESSION] = {"url": url, "redirect_uri": redirect_uri}
    return url


def _forget_wetrakr_other_way(request):
    for key in (WETRAKR_OTHER_WAY_SESSION, "wetrakr_awaiting_code", "wetrakr_oauth_verifier", "wetrakr_oauth_state"):
        request.session.pop(key, None)


def _wetrakr_device_state(request):
    state = request.session.get(WETRAKR_DEVICE_SESSION)
    if state and not state.get("error") and time.time() >= state.get("expires_at", 0):
        state = {"error": "expired"}
        request.session[WETRAKR_DEVICE_SESSION] = state
    return state or None


def _wetrakr_device_context(request):
    """What wetrakr_device_panel.html shows, or None when no sign-in is
    going on."""
    state = _wetrakr_device_state(request)
    if not state:
        other = request.session.get(WETRAKR_OTHER_WAY_SESSION)
        if not other:
            return None
        if other.get("redirect_uri") != _wetrakr_redirect_uri(request):
            # The server's Redirect URI changed since: that approval link
            # can't finish any more, so back to the plain row.
            _forget_wetrakr_other_way(request)
            return None
        return {"other_way": True, "authorize_url": other["url"], "out_of_band": _is_out_of_band(other["redirect_uri"])}
    if state.get("error"):
        return {"error": state["error"], "message": WETRAKR_DEVICE_ERRORS.get(state["error"], WETRAKR_DEVICE_ERRORS["failed"])}
    return {
        "user_code": state["user_code"],
        "activate_url": wetrakr.activate_url(state["user_code"]),
        "interval": state["interval"],
        "minutes_left": max(1, round((state["expires_at"] - time.time()) / 60)),
    }


def _wetrakr_device_reply(request):
    if request.headers.get("HX-Request"):
        return render(request, "tracker/partials/wetrakr_device_panel.html", {"device": _wetrakr_device_context(request)})
    return redirect(f"{reverse('settings')}?tab=connected_apps")


def _wetrakr_device_fail(request, profile, error, detail=""):
    """detail: what WeTrakr itself answered (wetrakr.refusal_detail), for the
    log only - the person sees the plain message."""
    request.session[WETRAKR_DEVICE_SESSION] = {"error": error}
    message = WETRAKR_DEVICE_ERRORS[error]
    if detail:
        message = f"{message} {detail}"
    DataLog.objects.create(
        profile=profile, action=CONNECT_ACTIONS["wetrakr"], provider="wetrakr", status=DataLog.Status.FAILED,
        error_message=message[:500],
    )


@login_required
@require_POST
def wetrakr_device_start(request):
    """Connect (and Try again): asks WeTrakr for a new device code and shows
    it with an Open WeTrakr button. Needs no redirect address, so it works on
    a home network too."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    client_id, _ = instance_config.get_credentials("wetrakr")
    _forget_wetrakr_other_way(request)  # never both ways at once
    if not client_id:
        request.session[WETRAKR_DEVICE_SESSION] = {"error": "not_set_up"}
        return _wetrakr_device_reply(request)
    try:
        data = wetrakr.request_device_code(client_id)
    except requests.HTTPError as e:
        status = getattr(e.response, "status_code", None)
        _wetrakr_device_fail(
            request, profile, {429: "too_many", 401: "bad_key", 423: "suspended"}.get(status, "failed"),
            wetrakr.refusal_detail(e),
        )
        return _wetrakr_device_reply(request)
    except requests.RequestException:
        _wetrakr_device_fail(request, profile, "failed")
        return _wetrakr_device_reply(request)
    if not data.get("device_code") or not data.get("user_code"):
        _wetrakr_device_fail(request, profile, "failed")
        return _wetrakr_device_reply(request)
    interval = max(1, int(data.get("interval") or 5))
    now = time.time()
    request.session[WETRAKR_DEVICE_SESSION] = {
        "device_code": data["device_code"],
        "user_code": data["user_code"],
        "interval": interval,
        "expires_at": now + int(data.get("expires_in") or 600),
        "next_poll_at": now + interval,
    }
    return _wetrakr_device_reply(request)


def _wetrakr_code_changed_meanwhile(request, device_code):
    """True when the stored session no longer waits on device_code (another
    request cancelled it or switched to the other way while this poll was
    asking WeTrakr). The whole session is saved on every request, so this
    request then takes the stored copy, not its own old one, and saves that."""
    if not request.session.session_key:
        return False
    stored = request.session.__class__(request.session.session_key)
    fresh = dict(stored.items())
    if (fresh.get(WETRAKR_DEVICE_SESSION) or {}).get("device_code") == device_code:
        return False
    request.session.clear()
    request.session.update(fresh)
    return True


@login_required
@require_POST
def wetrakr_device_poll(request):
    """Asked by the code panel every few seconds: one question to WeTrakr at
    most per interval. Approved finishes the connection exactly like the
    redirect way does; pending keeps waiting; anything else ends with a
    message and Try again."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    state = _wetrakr_device_state(request)
    if not state or state.get("error"):
        return _wetrakr_device_reply(request)
    now = time.time()
    if now < state.get("next_poll_at", 0):
        return _wetrakr_device_reply(request)
    client_id, _ = instance_config.get_credentials("wetrakr")
    try:
        status, data = wetrakr.poll_device_token(state["device_code"], client_id)
    except requests.RequestException:
        status, data = None, {}  # a network blip: ask again next time
    if _wetrakr_code_changed_meanwhile(request, state["device_code"]):
        # Cancel, "Use the other way" or a new code happened while WeTrakr
        # was answering: that wins, and this answer is dropped.
        if request.headers.get("HX-Request"):
            return HttpResponse(status=204)
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    if status == 200 and data.get("access_token"):
        request.session.pop(WETRAKR_DEVICE_SESSION, None)
        response = _finish_oauth_connect(request, profile, "wetrakr", data, "")
        if request.headers.get("HX-Request"):
            reply = HttpResponse(status=204)
            reply["HX-Redirect"] = response.url
            return reply
        return response
    error = {404: "invalid", 409: "used", 410: "expired", 418: "denied", 401: "bad_key"}.get(status)
    if status == 400 and (data.get("error") or "authorization_pending") != "authorization_pending":
        error = "failed"  # the request itself was wrong, not a pending answer
    if error:
        _wetrakr_device_fail(
            request, profile, error,
            wetrakr.describe_refusal(status, data, hide=(state["device_code"], state.get("user_code"))),
        )
        return _wetrakr_device_reply(request)
    if status == 429:
        state["interval"] = state["interval"] + WETRAKR_SLOW_DOWN_SECONDS
    state["next_poll_at"] = now + state["interval"]
    request.session[WETRAKR_DEVICE_SESSION] = state
    return _wetrakr_device_reply(request)


@login_required
@require_POST
def wetrakr_device_cancel(request):
    """Cancel or Close, on either way: back to the plain row."""
    request.session.pop(WETRAKR_DEVICE_SESSION, None)
    _forget_wetrakr_other_way(request)
    return _wetrakr_device_reply(request)


@login_required
@require_POST
def wetrakr_other_way(request):
    """"Use the other way" in the device panel: cancels the device code and
    puts WeTrakr's approval link (and, with an out-of-band Redirect URI, the
    code box) in its place."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    client_id, _ = instance_config.get_credentials("wetrakr")
    if not client_id:
        _forget_wetrakr_other_way(request)
        request.session[WETRAKR_DEVICE_SESSION] = {"error": "not_set_up"}
        return _wetrakr_device_reply(request)
    _start_wetrakr_other_way(request, client_id)
    return _wetrakr_device_reply(request)


def _wetrakr_signed_out(account):
    """True when this person's last finished WeTrakr run failed because
    WeTrakr refused the refresh token for good (SPL-63)."""
    from .models import SyncLog

    last = (
        SyncLog.objects.filter(profile=account.profile, provider="wetrakr")
        .exclude(status=SyncLog.Status.RUNNING)
        .order_by("-started_at", "-id")
        .first()
    )
    return bool(last and last.status == SyncLog.Status.FAILED and last.error_message == wetrakr.SIGNED_OUT_MESSAGE)


def _wetrakr_redirect_uri(request):
    """What Spool sends WeTrakr as redirect_uri: the one registered on the app
    when the admin set it under Server Integrations, else Spool's callback."""
    return instance_config.get_wetrakr_redirect_uri() or request.build_absolute_uri(reverse("wetrakr_callback"))


def _is_out_of_band(redirect_uri):
    return not redirect_uri.lower().startswith(("http://", "https://"))


@login_required
@require_POST
def wetrakr_paste_code(request):
    """Finishes a WeTrakr connection whose app uses the out-of-band Redirect URI
    (urn:ietf:wg:oauth:2.0:oob): WeTrakr shows the user a code instead of
    redirecting, and they paste it here. PKCE ties it to the browser session
    that started the connection, so no `state` comes back to check."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    if "cancel" in request.POST:
        _forget_wetrakr_other_way(request)
        return _wetrakr_device_reply(request)
    redirect_uri = request.session.get("wetrakr_awaiting_code")
    code_verifier = request.session.get("wetrakr_oauth_verifier")
    code = request.POST.get("code", "").strip()
    if not redirect_uri or not code_verifier:
        messages.error(request, "Start the WeTrakr connection again, then paste the code it shows you.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    if not code:
        messages.error(request, "Paste the code WeTrakr showed you.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    client_id, client_secret = instance_config.get_credentials("wetrakr")
    try:
        token_data = wetrakr.exchange_code(code, redirect_uri, client_id, client_secret, code_verifier)
    except requests.RequestException as e:
        DataLog.objects.create(
            profile=profile, action=CONNECT_ACTIONS["wetrakr"], provider="wetrakr", status=DataLog.Status.FAILED,
            error_message=wetrakr.refusal_detail(e, hide=(code, code_verifier, client_secret)),
        )
        messages.error(request, "WeTrakr didn't accept that code - it may have expired. Press Open WeTrakr to get a new one.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    _forget_wetrakr_other_way(request)
    return _finish_oauth_connect(request, profile, "wetrakr", token_data, redirect_uri)


@login_required
def oauth_callback(request, provider):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    if provider == "tmdb":
        return _finish_tmdb_connect(request, profile)
    connect_action = CONNECT_ACTIONS[provider]

    expected_state = request.session.pop(f"{provider}_oauth_state", None)
    if provider == "wetrakr":
        # That approval link is used up whatever happens next (its state is
        # gone), so the panel shouldn't keep offering it.
        request.session.pop(WETRAKR_OTHER_WAY_SESSION, None)
    if not expected_state or request.GET.get("state") != expected_state:
        DataLog.objects.create(
            profile=profile, action=connect_action, provider=provider, status=DataLog.Status.FAILED,
            error_message="Connection request expired or was invalid (state mismatch).",
        )
        messages.error(request, "That connection request expired or was invalid. Please try connecting again.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    code = request.GET.get("code")
    if not code:
        DataLog.objects.create(
            profile=profile, action=connect_action, provider=provider, status=DataLog.Status.FAILED,
            error_message=f"{provider.title()} didn't return an authorization code.",
        )
        messages.error(request, f"{provider.title()} didn't return an authorization code.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    redirect_uri = request.build_absolute_uri(reverse(f"{provider}_callback"))
    if provider == "wetrakr":
        redirect_uri = _wetrakr_redirect_uri(request)
    client_id, client_secret = instance_config.get_credentials(provider)
    code_verifier = None
    try:
        if provider == "wetrakr":
            code_verifier = request.session.pop("wetrakr_oauth_verifier", None)
            token_data = wetrakr.exchange_code(code, redirect_uri, client_id, client_secret, code_verifier)
        elif provider == "mal":
            code_verifier = request.session.pop("mal_oauth_verifier", None)
            token_data = myanimelist.exchange_code(code, redirect_uri, client_id, client_secret, code_verifier)
        else:
            token_data = PROVIDER_MODULES[provider].exchange_code(code, redirect_uri, client_id, client_secret)
    except requests.RequestException as e:
        if provider == "wetrakr":
            error_message = wetrakr.refusal_detail(e, hide=(code, code_verifier, client_secret))
        else:
            error_message = str(e)[:500]
        DataLog.objects.create(
            profile=profile, action=connect_action, provider=provider, status=DataLog.Status.FAILED,
            error_message=error_message,
        )
        messages.error(request, f"Couldn't complete the {provider.title()} connection. Please try again.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    return _finish_oauth_connect(request, profile, provider, token_data, redirect_uri)


def _finish_oauth_connect(request, profile, provider, token_data, redirect_uri):
    """Stores the tokens an OAuth exchange returned and starts the first import
    review (new connection) or a sync (reconnect). Shared by oauth_callback and
    WeTrakr's paste-the-code step."""
    if provider == "wetrakr":
        request.session.pop(WETRAKR_OTHER_WAY_SESSION, None)
    connect_action = CONNECT_ACTIONS[provider]
    expires_in = token_data.get("expires_in")
    # access_token/refresh_token are encrypted at rest (see
    # ExternalAccount's own set_access_token/set_refresh_token) - update_
    # or_create's defaults= can't call those, so this fetches-or-creates
    # first and sets them explicitly instead. `created`: a brand new
    # connection goes through Import Review below instead of an
    # immediate sync - an existing account (reconnecting after a token
    # issue, or one connected before this feature existed) keeps today's
    # exact behavior, so nothing changes for it.
    account, created = ExternalAccount.objects.get_or_create(profile=profile, provider=provider)
    account.set_access_token(token_data.get("access_token", ""))
    account.set_refresh_token(token_data.get("refresh_token", ""))
    account.token_expires_at = timezone.now() + timedelta(seconds=expires_in) if expires_in else None
    account.redirect_uri = redirect_uri
    account.save(update_fields=["encrypted_access_token", "encrypted_refresh_token", "token_expires_at", "redirect_uri"])
    # Routine sync's own recurring registration happens either way -
    # review-gating a first import never delays when daily sync starts.
    scheduling.ensure_periodic_task(account)
    DataLog.objects.create(
        profile=profile, action=connect_action, provider=provider, status=DataLog.Status.SUCCESS, detail="connected"
    )

    if created:
        return _begin_direction_choice(request, account, provider)

    # The connection itself (the ExternalAccount row above) must succeed
    # independently of the broker being reachable right now. Confirmed by
    # reproducing it locally: a down broker makes .apply_async() block for
    # ~16s even with retry=False and short socket timeouts configured
    # (redis-py's own internal retry-with-backoff sits underneath both),
    # so config alone doesn't bound this — a hard thread-join timeout
    # does. Worst case, a broker hiccup costs nothing worse than "today's
    # sync happens on the next daily beat run instead of immediately."
    if sync_direction.allows_pull(account):
        _dispatch_sync_task_safely(SYNC_TASKS[provider], [profile.id])
        messages.success(request, f"Reconnected to {provider.title()}. Syncing your history now.")
    else:
        messages.success(request, f"Reconnected to {provider.title()}. It is set to \"{account.get_sync_direction_display()}\".")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


ANIME_LIST_CONNECT_ACTIONS = {
    "anilist": DataLog.Action.ANILIST_CONNECT,
    "kitsu": DataLog.Action.KITSU_CONNECT,
}


@login_required
@require_POST
def anime_list_connect(request, provider):
    """Connect AniList or Kitsu by public username - the "connection" is just
    the name to read, so there is no redirect and nothing to authorise. The
    name is checked first (one small request) so a typo or a private list is
    reported here instead of failing a scan later. A new connection goes
    through the usual direction choice and Import Review; changing the name
    on an existing one just re-syncs from the new list."""
    if provider not in ANIME_LIST_PROVIDERS:
        raise Http404
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    action = ANIME_LIST_CONNECT_ACTIONS[provider]
    name = ANIME_LIST_PROVIDERS[provider]
    try:
        username = animelist.check_user(provider, request.POST.get("username", ""))
    except animelist.AnimeListError as e:
        DataLog.objects.create(
            profile=profile, action=action, provider=provider, status=DataLog.Status.FAILED, error_message=str(e)[:500]
        )
        messages.error(request, redact_secrets(str(e)))
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    account, created = ExternalAccount.objects.get_or_create(profile=profile, provider=provider)
    account.external_username = username
    account.save(update_fields=["external_username"])
    scheduling.ensure_periodic_task(account)
    DataLog.objects.create(
        profile=profile, action=action, provider=provider, status=DataLog.Status.SUCCESS, detail=f"connected as {username}"
    )
    if created:
        return _begin_direction_choice(request, account, provider)
    if sync_direction.allows_pull(account):
        _dispatch_sync_task_safely(SYNC_TASKS[provider], [profile.id])
        messages.success(request, f"{name} is now reading {username}'s list - syncing it now.")
    else:
        messages.success(request, f"{name} now points at {username}. Sync is set to \"{account.get_sync_direction_display()}\".")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def import_animexml_upload(request):
    """Upload a MyAnimeList-format XML export (MAL's "Export my list", or one
    converted from AniList/Kitsu) straight into Import Review. The file is
    read and checked here so a wrong file is reported at once; the scan itself
    reads the staged copy."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        return redirect(f"{reverse('settings')}?tab=data")
    upload = request.FILES.get("csv_file")
    if not upload:
        messages.error(request, "Choose a file first.")
        return redirect(f"{reverse('settings')}?tab=data")
    if upload.size > MAX_CSV_IMPORT_SIZE:
        messages.error(request, f'"{upload.name}" is too large. Please upload a file under 50MB.')
        return redirect(f"{reverse('settings')}?tab=data")
    if not upload.name.lower().endswith((".xml", ".xml.gz", ".gz")):
        messages.error(request, f'"{upload.name}" is not an .xml (or .xml.gz) file.')
        return redirect(f"{reverse('settings')}?tab=data")
    data = upload.read()
    try:
        entries = animelist.parse_mal_xml(data)
    except animelist.AnimeListError as e:
        messages.error(request, f'"{upload.name}": {e}')
        return redirect(f"{reverse('settings')}?tab=data")

    os.makedirs(CSV_IMPORT_DIR, exist_ok=True)
    path = os.path.join(CSV_IMPORT_DIR, f"{uuid.uuid4().hex}.xml")
    with open(path, "wb") as f:
        f.write(data)
    session = ImportSession.objects.create(
        profile=profile, source=ImportSession.Source.ANIMEXML, status=ImportSession.Status.SCANNING,
        source_filename=upload.name, source_metadata={"path": path, "entries": len(entries)},
        expires_at=timezone.now() + IMPORT_SESSION_EXPIRY,
    )
    _dispatch_sync_task_safely(tasks.scan_import_session, [session.id])
    return redirect("import_review", session_id=session.id)


def _finish_nuvio_connect(request, profile, email, refresh_token, nuvio_profile):
    """Creates/updates this profile's NuvioConnection, encrypts+saves the
    refresh token, and (re)schedules the daily sync - the Nuvio-flow
    equivalent of oauth_callback's ExternalAccount.objects.get_or_create
    + scheduling.ensure_periodic_task block above. Shared by
    nuvio_connect_submit's single-profile happy path and
    nuvio_select_profile's multi-profile finish, so both end up in
    exactly the same state. Returns the redirect response the caller
    should return directly - same created-gated branch as oauth_callback
    (a brand new connection goes through Import Review; reconnecting an
    already-connected profile - NuvioConnection is a OneToOneField, so
    "created" here means exactly that - keeps the old immediate-sync
    behavior)."""
    nuvio_profile_id = int(nuvio_profile.get("profile_index") or 0)
    previous = NuvioConnection.objects.filter(profile=profile).first()
    if previous is not None and (
        previous.email.strip().lower() != email.strip().lower() or previous.nuvio_profile_id != nuvio_profile_id
    ):
        # Another Nuvio account or profile: what was sent to the old one
        # says nothing about this one.
        from . import nuvio_push

        nuvio_push.forget_sent(profile)
    connection, created = NuvioConnection.objects.update_or_create(
        profile=profile,
        defaults={
            "email": email,
            "nuvio_profile_id": nuvio_profile_id,
            "nuvio_profile_name": nuvio_profile.get("name") or "",
            # A reconnect may be another account or Nuvio profile: sending
            # there (SPL-57) waits for a new review, never inherits the old
            # go-ahead.
            "push_confirmed_at": None,
            "watchlist_confirmed_at": None,
            # Another account or profile has its own change feed (SPL-61).
            "watched_cursor": None,
            "progress_cursor": None,
        },
    )
    connection.set_refresh_token(refresh_token)
    connection.save(update_fields=["encrypted_refresh_token"])
    scheduling.ensure_periodic_task(connection)
    DataLog.objects.create(
        profile=profile,
        action=DataLog.Action.NUVIO_CONNECT,
        provider="nuvio",
        status=DataLog.Status.SUCCESS,
        detail="connected",
    )

    if created:
        return _begin_direction_choice(request, connection, "nuvio")

    if sync_direction.allows_pull(connection):
        _dispatch_sync_task_safely(SYNC_TASKS["nuvio"], [profile.id])
        messages.success(request, "Reconnected to Nuvio. Syncing your history now.")
    else:
        messages.success(request, f"Reconnected to Nuvio. It is set to \"{connection.get_sync_direction_display()}\".")
    if sync_direction.allows_push(connection):
        return redirect("nuvio_send_preview")
    if connection.send_watchlist:
        return redirect("nuvio_watchlist_preview")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def nuvio_connect_submit(request):
    """Nuvio has no OAuth redirect flow - the connect form lives inline
    in Settings' Integrations panel and posts straight here. The
    password is used only for this one sign-in call and is never stored
    or put in the session; only the resulting refresh token is (see
    tracker/crypto.py). An account with more than one Nuvio profile
    (like Trakt slate) can't be resolved to one NuvioConnection yet, so
    it's routed to nuvio_select_profile instead of finishing here."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404

    email = request.POST.get("email", "").strip()
    password = request.POST.get("password", "")
    if not email or not password:
        messages.error(request, "Enter both your Nuvio email and password.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    try:
        session, profiles = nuvio.authenticate(email, password)
    except nuvio.NuvioRateLimited:
        messages.info(request, "Nuvio asked for a break. Try signing in again in a little while.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    except requests.RequestException as e:
        DataLog.objects.create(
            profile=profile, action=DataLog.Action.NUVIO_CONNECT, status=DataLog.Status.FAILED,
            error_message=str(e)[:500],
        )
        messages.error(request, "Couldn't sign in to Nuvio. Check your email and password and try again.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    if not profiles:
        DataLog.objects.create(
            profile=profile, action=DataLog.Action.NUVIO_CONNECT, status=DataLog.Status.FAILED,
            error_message="Nuvio account has no profiles.",
        )
        messages.error(request, "That Nuvio account has no profiles to sync from.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    if len(profiles) == 1:
        return _finish_nuvio_connect(request, profile, email, session["refresh_token"], profiles[0])

    # Stashed encrypted, same as NuvioConnection.encrypted_refresh_token -
    # this is Django's server-side DB-backed session by default, but
    # encrypting here too costs nothing and doesn't depend on that.
    request.session["nuvio_connect_pending"] = {
        "email": email,
        "refresh_token": crypto.encrypt(session["refresh_token"]),
        "profiles": profiles,
    }
    return redirect("nuvio_select_profile")


@login_required
def nuvio_select_profile(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    pending = request.session.get("nuvio_connect_pending")
    if not pending:
        messages.error(request, "That Nuvio connection request expired. Please try connecting again.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")

    if request.method == "POST":
        try:
            chosen_index = int(request.POST.get("profile_index", ""))
        except ValueError:
            chosen_index = None
        chosen = next(
            (p for p in pending["profiles"] if int(p.get("profile_index") or 0) == chosen_index), None
        )
        if chosen is None:
            messages.error(request, "Pick a Nuvio profile to continue.")
            return redirect("nuvio_select_profile")
        del request.session["nuvio_connect_pending"]
        return _finish_nuvio_connect(request, profile, pending["email"], crypto.decrypt(pending["refresh_token"]), chosen)

    context = {
        "email": pending["email"],
        "profiles": [
            {
                "index": int(p.get("profile_index") or 0),
                "name": p.get("name") or f"Profile {int(p.get('profile_index') or 0)}",
            }
            for p in pending["profiles"]
        ],
    }
    return render(request, "tracker/nuvio_select_profile.html", context)


def _get_provider_account(profile, provider):
    """Returns the connection row for `provider` scoped to `profile` - a
    NuvioConnection for "nuvio" (see its duck-typed `provider` constant
    in models.py), an ExternalAccount for trakt/simkl. 404s if there
    isn't one, same as get_object_or_404 would - used by every view
    below that needs to look one up regardless of which kind it is."""
    if provider == "nuvio":
        return get_object_or_404(NuvioConnection, profile=profile)
    return get_object_or_404(ExternalAccount, profile=profile, provider=provider)


@login_required
@require_POST
def disconnect_provider(request, provider):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    account = _get_provider_account(profile, provider)
    scheduling.remove_periodic_task(account)
    account.delete()
    if provider == "nuvio":
        from . import nuvio_push

        nuvio_push.forget_sent(profile)
    DataLog.objects.create(
        profile=profile,
        action=DataLog.Action.DISCONNECT,
        provider=provider,
        status=DataLog.Status.SUCCESS,
        detail="disconnected",
    )
    # Titles/episodes/watch events that sync already created are left in
    # place - disconnecting stops future syncs, it isn't an "undo my import."
    messages.success(request, f"Disconnected {provider.title()}. Your imported history hasn't been removed.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def clear_watch_history(request):
    """Settings → Danger Zone. Deletes every WatchEvent (so every rating
    too, since those live on the event) and WatchProgress row for this
    profile - a full reset back to "never watched anything". Deliberately
    doesn't touch Titles/Episodes themselves (shared library data other
    profiles' own history may still reference) or this profile's own
    lists/watchlist - "history" and "what I've curated" are kept
    conceptually separate everywhere else in this app, and this is no
    exception."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    deleted, _ = WatchEvent.objects.filter(profile=profile).delete()
    WatchProgress.objects.filter(profile=profile).delete()
    messages.success(request, f"Cleared your watch history ({deleted} event{'s' if deleted != 1 else ''} removed).")
    return redirect(f"{reverse('settings')}?tab=account")


@login_required
@require_POST
def disconnect_and_wipe_provider(request, provider):
    """Same as disconnect_provider, plus actually removes this profile's
    own watch history for titles that provider is known to have matched -
    approximated by "has an external id for that provider" (external_ids
    has no per-WatchEvent provenance to key off instead), so a title also
    tracked another way loses its history here too if it happens to
    carry that provider's id. Only ever this profile's own WatchEvents -
    the Title/Episode rows, and any other profile's history against
    them, are untouched."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    account = _get_provider_account(profile, provider)
    scheduling.remove_periodic_task(account)
    account.delete()
    if provider == "nuvio":
        from . import nuvio_push

        nuvio_push.forget_sent(profile)
    deleted, _ = WatchEvent.objects.filter(
        profile=profile, **{f"title__external_ids__{provider}__isnull": False}
    ).delete()
    DataLog.objects.create(
        profile=profile,
        action=DataLog.Action.DISCONNECT,
        provider=provider,
        status=DataLog.Status.SUCCESS,
        detail=f"disconnected and wiped ({deleted} events)",
    )
    messages.success(
        request,
        f"Disconnected {provider.title()} and removed {deleted} watch event{'s' if deleted != 1 else ''} "
        f"for titles matched via {provider.title()}.",
    )
    return redirect(f"{reverse('settings')}?tab=account")


def _dispatch_sync_task_safely(task, args, timeout=2.0):
    def _dispatch():
        try:
            task.apply_async(args=args, retry=False)
        except Exception:
            logging.getLogger(__name__).exception("Background dispatch of %s failed", task.name)

    thread = threading.Thread(target=_dispatch, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        logging.getLogger(__name__).warning(
            "Dispatch of %s did not complete within %ss; abandoning it for this request "
            "(the daily beat sync will still pick it up)",
            task.name,
            timeout,
        )


@login_required
@require_POST
def save_sync_schedule(request, provider):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    account = _get_provider_account(profile, provider)

    try:
        interval_days = max(1, min(30, int(request.POST.get("sync_interval_days", 1))))
    except ValueError:
        interval_days = 1
    try:
        hour_str, minute_str = request.POST.get("sync_time", "04:00").split(":")
        hour, minute = max(0, min(23, int(hour_str))), max(0, min(59, int(minute_str)))
    except (ValueError, AttributeError):
        hour, minute = 4, 0

    account.sync_interval_days = interval_days
    account.sync_hour = hour
    account.sync_minute = minute
    update_fields = ["sync_interval_days", "sync_hour", "sync_minute"]
    if provider == "nuvio":
        # Only Nuvio offers sub-daily: its continue-watching positions move
        # throughout the day.
        every = request.POST.get("sync_every_minutes", "0")
        account.sync_every_minutes = int(every) if every in ("30", "60") else 0
        update_fields.append("sync_every_minutes")
    if provider == "trakt":
        account.import_lists = bool(request.POST.get("import_lists"))
        update_fields.append("import_lists")
    account.save(update_fields=update_fields)
    scheduling.ensure_periodic_task(account)
    if request.headers.get("HX-Request"):
        # The auto-saving schedule row confirms inline; no page reload.
        return HttpResponse(status=204)
    messages.success(request, f"Updated the {provider.title()} sync schedule.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


def _forget_push_confirmation(connection):
    """Sending needs the person's go-ahead, and the go-ahead goes away with
    the setting: turning sending off (or never having it on) leaves the next
    time to be reviewed again."""
    if hasattr(connection, "push_confirmed_at") and not sync_direction.allows_push(connection):
        connection.push_confirmed_at = None
        # The extras were reviewed along with it; they are reviewed again too.
        if hasattr(connection, "push_options_confirmed"):
            connection.push_options_confirmed = []


def _addon_json(data, status=200):
    # Nuvio and Stremio-style clients fetch add-ons across origins; nothing
    # here depends on cookies, so any origin may read it.
    response = JsonResponse(data, status=status)
    response["Access-Control-Allow-Origin"] = "*"
    response["Cache-Control"] = "no-store"
    return response


def nuvio_addon_manifest(request, token):
    """SPL-62: the Spool add-on's manifest at the person's private link."""
    from . import nuvio_addon

    if nuvio_addon.find(token) is None:
        return _addon_json({"error": "unknown link"}, status=404)
    return _addon_json(nuvio_addon.manifest())


def nuvio_addon_player(request, token, media_type, video_id, extra):
    """SPL-62: Nuvio's play/pause/stop for one movie or episode."""
    from . import nuvio_addon

    link = nuvio_addon.find(token)
    if link is None:
        return _addon_json({"error": "unknown link"}, status=404)
    try:
        done = nuvio_addon.handle_player(link, media_type, video_id, extra)
    except Exception:
        # Never in the log: the link (tracker.redact hides it there anyway).
        logging.getLogger(__name__).exception("Nuvio add-on event failed for profile %s", link.profile_id)
        return _addon_json({})
    return _addon_json({"spool": done})


@login_required
def nuvio_addon_activity(request):
    """SPL-77: "See activity" - what the person's own add-on link received,
    newest first. The page polls itself (?part=1 is just the list)."""
    from . import addon_activity
    from .models import NuvioAddonLink

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    rows = addon_activity.latest(profile)
    link = NuvioAddonLink.objects.filter(profile=profile).first()
    context = {"rows": rows, "has_link": link is not None, "last_at": rows[0].at if rows else None,
               "actions": addon_activity.ACTIONS}
    template = "tracker/partials/addon_activity_list.html" if request.GET.get("part") else "tracker/addon_activity.html"
    return render(request, template, context)


@login_required
@require_POST
def nuvio_addon_link(request):
    """SPL-62: "Make a link" / "Make a new link" (the old one stops working)
    and "Turn off" (?off) for the person's Nuvio add-on."""
    from . import nuvio_addon
    from .models import NuvioAddonLink

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    if request.POST.get("off"):
        # Works with or without a Nuvio connection.
        NuvioAddonLink.objects.filter(profile=profile).delete()
        messages.success(request, "The Spool add-on link is turned off. Remove the add-on in Nuvio too.")
    else:
        get_object_or_404(NuvioConnection, profile=profile)
        had_one = NuvioAddonLink.objects.filter(profile=profile).exists()
        nuvio_addon.make_link(profile)
        messages.success(
            request,
            "New link made. The old one no longer works: install the new one in Nuvio." if had_one
            else "Link made. Add it in Nuvio's add-ons.",
        )
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def nuvio_library_toggle(request):
    """The "Get library" switch (SPL-59). On starts a sync, which brings in
    what the Nuvio library has; nothing is ever removed in Spool, so it
    needs no preview. Off stops it."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    connection = get_object_or_404(NuvioConnection, profile=profile)
    connection.get_library = request.POST.get("get_library") == "on"
    connection.save(update_fields=["get_library"])
    if connection.get_library and sync_direction.allows_pull(connection):
        _dispatch_sync_task_safely(SYNC_TASKS["nuvio"], [profile.id])
        messages.success(request, "Getting your Nuvio library. New titles show up when the sync finishes.")
    elif not connection.get_library:
        messages.success(request, "Your Nuvio library is no longer read. Nothing already in Spool was changed.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def nuvio_watchlist_toggle(request):
    """The "Send Watchlist" switch (SPL-58). On opens the preview - nothing
    is sent until it is confirmed there; off stops it and forgets the
    confirmation."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    connection = get_object_or_404(NuvioConnection, profile=profile)
    connection.send_watchlist = request.POST.get("send_watchlist") == "on"
    connection.watchlist_confirmed_at = None
    connection.save(update_fields=["send_watchlist", "watchlist_confirmed_at"])
    if connection.send_watchlist:
        return redirect("nuvio_watchlist_preview")
    messages.success(request, "Your Watchlist is no longer sent to Nuvio. Nothing already in Nuvio was changed.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
def nuvio_watchlist_preview(request):
    """What "Send Watchlist" would add to the Nuvio library, before anything
    is: the POST is the go-ahead, and starts the first send."""
    from . import nuvio_push, nuvio_watchlist

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    connection = get_object_or_404(NuvioConnection, profile=profile)
    back = f"{reverse('settings')}?tab=connected_apps"
    if not connection.send_watchlist:
        messages.error(request, "Turn on Send Watchlist first.")
        return redirect(back)
    if request.method == "POST":
        if request.POST.get("seen") != nuvio_push.identity(connection):
            messages.error(request, "Your Nuvio sign-in changed since that preview. Check what would be added, then confirm again.")
            return redirect("nuvio_watchlist_preview")
        if connection.watchlist_confirmed_at is None:
            connection.watchlist_confirmed_at = timezone.now()
            connection.save(update_fields=["watchlist_confirmed_at"])
        _dispatch_sync_task_safely(tasks.send_nuvio_watchlist, [profile.id, nuvio_push.identity(connection)])
        if not _nuvio_break_message(request, connection):
            messages.success(request, "Sending your Watchlist to Nuvio started. Its result shows in Settings, Logs.")
        return redirect(back)
    preview = _nuvio_preview_or_break(
        request, connection, nuvio_watchlist.preview,
        "Couldn't read your Nuvio library right now. Try again in a minute, or sign in to Nuvio again.",
    )
    if preview is None:
        return redirect(back)
    return render(
        request, "tracker/nuvio_watchlist.html",
        {"preview": preview, "connection": connection, "back": back,
         "needs_confirm": connection.watchlist_confirmed_at is None, "seen": nuvio_push.identity(connection)},
    )


def _nuvio_break_message(request, connection):
    """True (with the message shown) while Nuvio has asked for a break
    (0.220.1): nothing is read from Nuvio until it is over."""
    from . import nuvio_jobs

    if nuvio_jobs.break_until(connection):
        messages.info(request, nuvio.BREAK_MESSAGE)
        return True
    return False


def _nuvio_preview_or_break(request, connection, read, failed_text):
    """A preview read, or None after showing why there is none: Nuvio's
    break (a 429 now or before), or another failure."""
    from . import nuvio_jobs

    if _nuvio_break_message(request, connection):
        return None
    try:
        return read(connection)
    except nuvio_jobs.NuvioBusy:
        messages.info(request, "Nuvio is busy with another Spool job for this account. Try again in a minute.")
    except nuvio.NuvioRateLimited as e:
        nuvio_jobs.start_break(connection, e.retry_after)
        messages.info(request, nuvio.BREAK_MESSAGE)
    except Exception:
        logging.getLogger(__name__).warning("Nuvio preview failed for profile %s", connection.profile_id, exc_info=True)
        messages.error(request, failed_text)
    return None


def _push_review(provider):
    """Where a service's sending is reviewed before anything goes: Nuvio
    has its own page (it sends watch history only), the rest push_preview."""
    if provider == "nuvio":
        return redirect("nuvio_send_preview")
    return redirect("push_preview", provider=provider)


@login_required
def nuvio_send_preview(request):
    """"Send my history to Nuvio" (SPL-56): reads the Nuvio profile and
    shows what is missing there - nothing is sent until the person presses
    Send (the POST), and then only what is still missing."""
    from . import nuvio_push

    profile = Profile.objects.filter(user=request.user).first()
    connection = get_object_or_404(NuvioConnection, profile=profile) if profile else None
    if connection is None:
        raise Http404
    back = f"{reverse('settings')}?tab=connected_apps"
    if request.method == "POST":
        seen = request.POST.get("seen")
        if seen != nuvio_push.identity(connection) and not (seen is None and connection.push_confirmed_at):
            # The preview was for another Nuvio account or profile (signed in
            # again meanwhile), or there was no preview and no go-ahead yet.
            messages.error(request, "Your Nuvio sign-in changed since that preview. Check what would be sent, then confirm again.")
            return redirect("nuvio_send_preview")
        if sync_direction.allows_push(connection) and connection.push_confirmed_at is None:
            # SPL-57: with "Send from Spool"/"Both ways" chosen, this review
            # is the go-ahead for the scheduled sends too.
            connection.push_confirmed_at = timezone.now()
            connection.save(update_fields=["push_confirmed_at"])
        _dispatch_sync_task_safely(tasks.send_nuvio_history, [profile.id, nuvio_push.identity(connection)])
        if not _nuvio_break_message(request, connection):
            messages.success(request, "Sending to Nuvio started. Its result shows in Settings, Logs.")
        return redirect(back)
    preview = _nuvio_preview_or_break(
        request, connection, nuvio_push.preview,
        "Couldn't read your Nuvio profile right now. Try again in a minute, or sign in to Nuvio again.",
    )
    if preview is None:
        return redirect(back)
    return render(
        request, "tracker/nuvio_send.html",
        {
            "preview": preview, "connection": connection, "back": back, "seen": nuvio_push.identity(connection),
            "pushes": sync_direction.allows_push(connection),
            "needs_confirm": sync_direction.allows_push(connection) and connection.push_confirmed_at is None,
        },
    )


PUSH_MODULES = {"wetrakr": wetrakr_push}
PUSH_TASKS = {"wetrakr": tasks.push_wetrakr_history}


def _push_connection(request, provider):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or provider not in PUSH_MODULES:
        raise Http404
    return profile, get_object_or_404(ExternalAccount, profile=profile, provider=provider)


def _push_options_state(provider, account):
    """The switches on a send's preview page: [(key, label, help, on,
    reviewed)]. Only WeTrakr has any."""
    if provider != "wetrakr":
        return []
    wanted = wetrakr_push.wanted_options(account)
    confirmed = set(account.push_options_confirmed or [])
    return [(key, label, help_text, key in wanted, key in confirmed) for key, label, help_text in wetrakr_push.OPTIONS]


@login_required
def push_preview(request, provider):
    """What would be sent to a service, before anything is: counts and a few
    examples, worked out from the database alone. Confirming turns the send
    on (and runs the first one); nothing has left Spool until then. Options
    switched on later are reviewed here the same way: they are used only
    once confirmed."""
    profile, account = _push_connection(request, provider)
    if not sync_direction.allows_push(account):
        messages.error(request, f"{_provider_name(provider)} is not set to send data from Spool.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    module = PUSH_MODULES[provider]
    wanted = module.wanted_options(account)
    if request.method == "POST":
        account.push_confirmed_at = timezone.now()
        account.push_options_confirmed = sorted(wanted)
        account.save(update_fields=["push_confirmed_at", "push_options_confirmed"])
        scheduling.ensure_periodic_task(account)
        _dispatch_sync_task_safely(PUSH_TASKS[provider], [profile.id])
        messages.success(
            request, f"Sending to {_provider_name(provider)} started. New watches follow on the daily schedule."
        )
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    reviewed = set(account.push_options_confirmed or [])
    return render(
        request,
        "tracker/push_preview.html",
        {
            "provider": provider,
            "provider_name": _provider_name(provider),
            "preview": module.preview(profile, wanted),
            "status": module.status(profile),
            "options": _push_options_state(provider, account),
            "confirmed": account.push_confirmed_at is not None,
            "needs_review": account.push_confirmed_at is None or bool(wanted - reviewed),
            "direction": account.sync_direction,
        },
    )


@login_required
@require_POST
def push_options(request, provider):
    """Switches the extras a send can include on or off. Switching one on
    clears its review, so the preview page (where this returns) has to be
    confirmed before it is used; switching one off stops it at once. Nothing
    already sent is touched."""
    profile, account = _push_connection(request, provider)
    if provider != "wetrakr" or not sync_direction.allows_push(account):
        raise Http404
    chosen = {key for key in request.POST.getlist("option") if key in wetrakr_push.OPTION_KEYS}
    account.push_options = sorted(chosen)
    account.push_options_confirmed = sorted(set(account.push_options_confirmed or []) & chosen)
    account.save(update_fields=["push_options", "push_options_confirmed"])
    return redirect("push_preview", provider=provider)


def _wetrakr_pull_connection(request):
    """(profile, WeTrakr account) for the Get-from-WeTrakr page, or a
    redirect when it can't be used: not connected, or not set to import
    (reading from WeTrakr is what Import into Spool / Both ways allow)."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    account = ExternalAccount.objects.filter(profile=profile, provider=ExternalAccount.Provider.WETRAKR).first()
    if account is None:
        raise Http404
    if not sync_direction.allows_pull(account):
        messages.error(request, "Set WeTrakr to Import into Spool or Both ways to get things from it.")
        return profile, account, redirect(f"{reverse('settings')}?tab=connected_apps")
    return profile, account, None


# A check or an add still running after this long stopped somewhere (the
# worker restarted, the task never ran): the page stops waiting for it.
_WETRAKR_PULL_STALE = timedelta(minutes=10)


def _wetrakr_pull_context(account):
    preview = account.wetrakr_pull_preview or {}
    if preview.get("status") in ("checking", "applying"):
        started = parse_datetime(preview.get("started") or "")
        if started is None or timezone.now() - started > _WETRAKR_PULL_STALE:
            preview = {**preview, "status": "error"}
    wanted = wetrakr_pull.wanted(account)
    confirmed = set(account.wetrakr_pull_confirmed or [])
    ready = preview.get("status") == "ready" and preview.get("options") == wanted
    return {
        "options": [(key, label, help_text, key in wanted, key in confirmed) for key, label, help_text in wetrakr_pull.OPTIONS],
        "wanted": wanted,
        "keep": account.wetrakr_pull_keep,
        "check": preview,
        "checking": preview.get("status") in ("checking", "applying"),
        "applying": preview.get("status") == "applying",
        "ready": ready,
        "preview": (preview.get("preview") or {}) if ready else {},
        "anything": ready and wetrakr_pull.has_anything(preview.get("preview") or {}),
        "needs_review": bool(set(wanted) - confirmed),
        "result": account.wetrakr_pull_result or {},
    }


@login_required
def wetrakr_removed_page(request):
    """SPL-68: the watches removed on WeTrakr, each waiting for Remove here
    too or Keep in Spool. Nothing is removed without that click."""
    profile, account, refusal = _wetrakr_pull_connection(request)
    if refusal:
        return refusal
    from . import wetrakr_removed

    rows = wetrakr_removed.pending(profile) if account.wetrakr_ask_removed else []
    return render(request, "tracker/wetrakr_removed.html", {"rows": rows, "account": account})


@login_required
@require_POST
def wetrakr_removed_option(request):
    """Turns "Ask about watches removed on WeTrakr" on or off. On starts the
    one-time match of WeTrakr's play ids to the watches synced before."""
    profile, account, refusal = _wetrakr_pull_connection(request)
    if refusal:
        return refusal
    on = request.POST.get("on") == "1"
    account.wetrakr_ask_removed = on
    account.save(update_fields=["wetrakr_ask_removed"])
    if on:
        _dispatch_sync_task_safely(tasks.wetrakr_map_play_ids, [profile.id])
        messages.success(request, "Spool now asks when a watch is removed on WeTrakr. Nothing is removed by itself.")
    else:
        messages.success(request, "Spool no longer asks about watches removed on WeTrakr.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def wetrakr_score_option(request):
    """Turns "Show WeTrakr's community rating" (SPL-69) on or off. Any
    direction; it only reads public scores."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    account = ExternalAccount.objects.filter(profile=profile, provider=ExternalAccount.Provider.WETRAKR).first()
    if account is None:
        raise Http404
    on = request.POST.get("on") == "1"
    account.wetrakr_show_score = on
    account.save(update_fields=["wetrakr_show_score"])
    if on:
        messages.success(request, "Title pages now show WeTrakr's community rating.")
    else:
        messages.success(request, "Title pages no longer show WeTrakr's community rating.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def wetrakr_live_option(request):
    """Turns "Show what I'm playing on WeTrakr" (SPL-67) on or off. Only while
    the card sends to WeTrakr; off drops anything still waiting to go."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    account = ExternalAccount.objects.filter(profile=profile, provider=ExternalAccount.Provider.WETRAKR).first()
    if account is None:
        raise Http404
    on = request.POST.get("on") == "1"
    if on and not sync_direction.allows_push(account):
        messages.error(request, "Set WeTrakr to Send from Spool or Both ways to show what you're playing there.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    account.wetrakr_live = on
    account.wetrakr_live_state = {}
    account.save(update_fields=["wetrakr_live", "wetrakr_live_state"])
    if on:
        messages.success(request, "WeTrakr now shows what you play through the Nuvio add-on or the scrobble link.")
    else:
        messages.success(request, "WeTrakr no longer shows what you're playing.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def wetrakr_removed_decide(request):
    """Remove here too / Keep in Spool, for one watch (event=<id>) or for
    every one asked about (all=1)."""
    profile, account, refusal = _wetrakr_pull_connection(request)
    if refusal:
        return refusal
    from . import wetrakr_removed

    if request.POST.get("all") == "1":
        ids = [event.id for _row, event in wetrakr_removed.pending(profile)]
    else:
        ids = [int(v) for v in request.POST.getlist("event") if v.isdigit()]
    if request.POST.get("action") == "remove":
        n = wetrakr_removed.remove(profile, ids)
        messages.success(request, f"Removed {n} watch{'' if n == 1 else 'es'} from Spool.")
    elif request.POST.get("action") == "keep":
        n = wetrakr_removed.keep(profile, ids)
        messages.success(request, f"Kept {n} watch{'' if n == 1 else 'es'} in Spool. You won't be asked about {'it' if n == 1 else 'them'} again.")
    if wetrakr_removed.pending_count(profile):
        return redirect("wetrakr_removed")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
def wetrakr_pull_page(request):
    """Get from WeTrakr (SPL-65): the switches, Once or Keep in sync, and the
    preview of what would come in. Nothing is added until it is confirmed."""
    _profile, account, refusal = _wetrakr_pull_connection(request)
    if refusal:
        return refusal
    template = "tracker/partials/wetrakr_pull_check.html" if request.headers.get("HX-Request") else "tracker/wetrakr_pull.html"
    return render(request, template, _wetrakr_pull_context(account))


@login_required
@require_POST
def wetrakr_pull_options(request):
    """Saves the switches and Once / Keep in sync. Switching one on clears its
    review; switching one off stops it at once. An old preview no longer
    matches, so it is dropped."""
    _profile, account, refusal = _wetrakr_pull_connection(request)
    if refusal:
        return refusal
    chosen = [key for key in wetrakr_pull.OPTION_KEYS if key in request.POST.getlist("option")]
    account.wetrakr_pull_options = chosen
    account.wetrakr_pull_confirmed = [key for key in (account.wetrakr_pull_confirmed or []) if key in chosen]
    account.wetrakr_pull_keep = request.POST.get("mode") == "keep"
    if (account.wetrakr_pull_preview or {}).get("options") != chosen:
        account.wetrakr_pull_preview = {}
    account.save(update_fields=["wetrakr_pull_options", "wetrakr_pull_confirmed", "wetrakr_pull_keep", "wetrakr_pull_preview"])
    return redirect("wetrakr_pull")


@login_required
@require_POST
def wetrakr_pull_check(request):
    """Reads WeTrakr in the background and builds the preview."""
    profile, account, refusal = _wetrakr_pull_connection(request)
    if refusal:
        return refusal
    if not wetrakr_pull.wanted(account):
        messages.error(request, "Switch on at least one thing to get first.")
        return redirect("wetrakr_pull")
    account.wetrakr_pull_preview = {
        "status": "checking", "options": wetrakr_pull.wanted(account), "started": timezone.now().isoformat(),
    }
    account.save(update_fields=["wetrakr_pull_preview"])
    _dispatch_sync_task_safely(tasks.wetrakr_pull_check, [profile.id])
    return redirect("wetrakr_pull")


@login_required
@require_POST
def wetrakr_pull_confirm(request):
    """Confirms the preview on screen: its options are used from now on, and
    what it showed is added in the background."""
    profile, account, refusal = _wetrakr_pull_connection(request)
    if refusal:
        return refusal
    context = _wetrakr_pull_context(account)
    if not context["ready"]:
        messages.error(request, "Check WeTrakr again first: the preview does not match the switches.")
        return redirect("wetrakr_pull")
    account.wetrakr_pull_confirmed = context["wanted"]
    # The page polls while this is "applying", so a second click can't happen.
    account.wetrakr_pull_preview = {
        **(account.wetrakr_pull_preview or {}), "status": "applying", "started": timezone.now().isoformat(),
    }
    account.save(update_fields=["wetrakr_pull_confirmed", "wetrakr_pull_preview"])
    _dispatch_sync_task_safely(tasks.wetrakr_pull_apply, [profile.id])
    if account.wetrakr_pull_keep:
        messages.success(request, "Getting it from WeTrakr now. New ratings, Watchlist titles and list items follow on every sync.")
    else:
        messages.success(request, "Getting it from WeTrakr now, once.")
    return redirect("wetrakr_pull")


@login_required
@require_POST
def push_check_uncertain(request, provider):
    """"Check again" (0.220.1, in place of "Retry anyway"): looks the
    unconfirmed rewatches up in WeTrakr's own history, then shows the review
    page. Found there (same time, within the hour or the same day): already
    there. Missing: listed, and sent only after the go-ahead on the review
    page. Nothing is sent from here."""
    profile, account = _push_connection(request, provider)
    if provider != "wetrakr":
        raise Http404
    _dispatch_sync_task_safely(tasks.check_wetrakr_rewatches, [profile.id])
    messages.success(
        request,
        "Checking WeTrakr's history for the rewatches that were not confirmed. Reload this page in a moment for the result; nothing is sent.",
    )
    return redirect("push_rewatch_review", provider=provider)


@login_required
def push_rewatch_review(request, provider):
    """What the last check found: how many rewatches are already on WeTrakr,
    which are missing and which are unclear, with their titles (0.220.1)."""
    profile, account = _push_connection(request, provider)
    if provider != "wetrakr":
        raise Http404
    return render(
        request,
        "tracker/push_rewatch_review.html",
        {"provider": provider, "provider_name": _provider_name(provider), "review": wetrakr_push.rewatch_review(profile)},
    )


@login_required
@require_POST
def push_rewatch_send(request, provider):
    """The go-ahead for the missing rewatches the review page showed: only
    exactly those (the page's key), and only while sending is on. They are
    sent by the send this starts."""
    profile, account = _push_connection(request, provider)
    if provider != "wetrakr":
        raise Http404
    if not sync_direction.allows_push(account) or account.push_confirmed_at is None:
        messages.error(request, "Review what will be sent to WeTrakr first.")
        return redirect("push_preview", provider=provider)
    if "rewatches" not in wetrakr_push.active_options(account):
        messages.error(request, 'Turn on "Include rewatches" and review it first; nothing was sent.')
        return redirect("push_preview", provider=provider)
    released = wetrakr_push.release_missing(profile, request.POST.get("key", ""))
    if released is None:
        messages.error(request, "The missing rewatches changed since this page was opened. Look them over again.")
        return redirect("push_rewatch_review", provider=provider)
    if released:
        _dispatch_sync_task_safely(PUSH_TASKS[provider], [profile.id])
        messages.success(request, f"Sending the {released} missing rewatch{'' if released == 1 else 'es'} to WeTrakr.")
    return redirect("push_rewatch_review", provider=provider)


@login_required
@require_POST
def push_now(request, provider):
    profile, account = _push_connection(request, provider)
    if not sync_direction.allows_push(account) or account.push_confirmed_at is None:
        messages.error(request, f"Review what will be sent to {_provider_name(provider)} first.")
        return redirect("push_preview", provider=provider)
    _dispatch_sync_task_safely(PUSH_TASKS[provider], [profile.id])
    messages.success(request, f"Sending to {_provider_name(provider)} started - check back in a moment.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
def sync_direction_setup(request, provider):
    """The first thing a new connection asks: what may it do? Importing
    goes through Import Review (nothing is written until it is confirmed);
    "connected, not syncing" leaves Spool untouched. Reachable only for a
    service that is connected."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    connection = _get_provider_account(profile, provider)
    if request.method == "POST":
        chosen = request.POST.get("sync_direction", "")
        if not sync_direction.is_valid_for(provider, chosen):
            messages.error(request, "Choose one of the options.")
            return redirect("sync_direction_setup", provider=provider)
        connection.sync_direction = chosen
        _forget_push_confirmation(connection)
        connection.save(update_fields=["sync_direction", "push_confirmed_at"] if hasattr(connection, "push_confirmed_at") else ["sync_direction"])
        scheduling.ensure_periodic_task(connection)
        if sync_direction.allows_pull(connection) and provider in IMPORT_REVIEW_PROVIDERS:
            session = _start_import_review(profile, provider)
            messages.success(request, f"Connected to {_provider_name(provider)} - review what to import.")
            return redirect("import_review", session_id=session.id)
        if sync_direction.allows_push(connection):
            messages.success(request, f"{_provider_name(provider)} is connected - review what Spool will send before anything goes.")
            return _push_review(provider)
        messages.success(request, f"{_provider_name(provider)} is connected and set to \"{connection.get_sync_direction_display()}\".")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    return render(
        request,
        "tracker/sync_direction_setup.html",
        {
            "provider": provider,
            "provider_name": _provider_name(provider),
            "choices": sync_direction.choices_for(provider),
            "current": connection.sync_direction,
            "can_push": sync_direction.supports_push(provider),
        },
    )


@login_required
@require_POST
def save_sync_direction(request, provider):
    """The direction control on a connected service's card. Switching to
    anything that does not read from the service stops its scheduled sync
    and abandons a review that has not been imported yet."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    connection = _get_provider_account(profile, provider)
    chosen = request.POST.get("sync_direction", "")
    if not sync_direction.is_valid_for(provider, chosen):
        messages.error(request, "Choose one of the options.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    connection.sync_direction = chosen
    _forget_push_confirmation(connection)
    connection.save(update_fields=["sync_direction", "push_confirmed_at"] if hasattr(connection, "push_confirmed_at") else ["sync_direction"])
    scheduling.ensure_periodic_task(connection)
    if not sync_direction.allows_pull(connection):
        for session in ImportSession.objects.filter(
            profile=profile, source=provider,
            status__in=(ImportSession.Status.SCANNING, ImportSession.Status.READY, ImportSession.Status.PAUSED),
        ):
            session.status = ImportSession.Status.CANCELLED
            session.completed_at = timezone.now()
            session.save(update_fields=["status", "completed_at"])
            import_pipeline.discard_session(session)
    messages.success(request, f"{_provider_name(provider)} is now set to \"{connection.get_sync_direction_display()}\".")
    if sync_direction.allows_push(connection) and connection.push_confirmed_at is None:
        return _push_review(provider)
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def trigger_manual_sync(request, provider):
    """Settings & Import's "Sync now" button - dispatches the same Celery
    task the account's own scheduled PeriodicTask uses (see
    scheduling.ensure_periodic_task), just for this one profile's account,
    right away instead of waiting for its next scheduled run. Doesn't
    touch sync_interval_days/hour/minute at all - the schedule keeps
    running independently of this. Uses the same broker-hiccup-safe
    dispatch as oauth_callback's own first-sync-on-connect, for the same
    reason (see its comment)."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    account = _get_provider_account(profile, provider)
    if not sync_direction.allows_pull(account):
        messages.error(request, f"Importing from {_provider_name(provider)} is turned off for this connection.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    if not instance_config.account_can_sync(account):
        # The task would skip quietly; say why instead of "sync started".
        messages.error(request, f"{_provider_name(provider)} has no key set on this server, so it can't sync yet.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    _dispatch_sync_task_safely(SYNC_TASKS[provider], [profile.id])
    messages.success(request, f"{provider.title()} sync started - check back in a moment.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")


@login_required
@require_POST
def trigger_import_review(request, provider):
    """Settings & Import's "Review full import" button - lets an already-
    connected account (past its own first-connect review) run another
    full reviewed import on demand, same as spec section 6's "cancel
    keeps the provider connected... allows Review full import later."
    Unlike Sync now, this never writes anything until the resulting
    session is reviewed and confirmed - same scan/review/commit path a
    first connection goes through, just triggered explicitly instead of
    automatically on connect. Doesn't touch the account's own scheduled
    routine sync at all."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    if provider not in IMPORT_REVIEW_PROVIDERS:
        raise Http404
    account = _get_provider_account(profile, provider)
    if not sync_direction.allows_pull(account):
        messages.error(request, f"Importing from {_provider_name(provider)} is turned off for this connection.")
        return redirect(f"{reverse('settings')}?tab=connected_apps")
    # A real scan finishes in seconds for Trakt/Simkl/Nuvio, so a second
    # click landing before the first one's done was never a practical
    # concern for them - but a WeTrakr pull can sit PAUSED for up to a
    # day (see ImportSession.Status.PAUSED), making "clicked this again
    # the next day, forgetting one's already pending" a real scenario.
    # Reuse whatever's already active for this (profile, provider) rather
    # than starting a second one, which would otherwise double-spend the
    # same account's WeTrakr quota against itself.
    existing = ImportSession.objects.filter(
        profile=profile, source=provider, status__in=(
            ImportSession.Status.SCANNING, ImportSession.Status.READY,
            ImportSession.Status.IMPORTING, ImportSession.Status.PAUSED,
        ),
    ).order_by("-created_at").first()
    if existing is not None:
        return redirect("import_review", session_id=existing.id)
    session = ImportSession.objects.create(
        profile=profile, source=provider, status=ImportSession.Status.SCANNING,
        expires_at=timezone.now() + IMPORT_SESSION_EXPIRY,
    )
    _dispatch_sync_task_safely(tasks.scan_import_session, [session.id])
    return redirect("import_review", session_id=session.id)


CSV_IMPORT_DIR = os.path.join(django_settings.MEDIA_ROOT, "csv_imports")
# A real Trakt "Export now" zip for a large, long-tracked library is
# still just plain-text JSON under the hood - a few MB at most (see
# _parse_pending_import's own note: ~0.1s to parse a 10k-row export).
# 50MB is generous headroom over that while still bounding how much an
# authenticated user can force the server to buffer to disk in one
# upload - request.FILES has no size cap of its own for multipart file
# uploads (DATA_UPLOAD_MAX_MEMORY_SIZE only governs non-file POST data).
MAX_CSV_IMPORT_SIZE = 50 * 1024 * 1024


def _discard_pending_csv_import(request):
    """Removes the temp file backing request.session['csv_import'], if any."""
    pending = request.session.pop("csv_import", None)
    if pending:
        try:
            os.remove(pending["path"])
        except OSError:
            pass


def _parse_pending_import(pending, limit=None):
    """Thin wrapper over csv_import.parse_file() using the session-stored
    path/kind/mapping - parsed fresh each call rather than cached (cheap:
    confirmed ~0.1s even for a 10k-row real Trakt export), the only real
    cost (TMDB lookups, DB writes) happens later in commit_rows()."""
    return csv_import.parse_file(pending["path"], pending["kind"], pending.get("mapping"), limit=limit)


@login_required
@require_POST
def import_csv_upload(request):
    upload = request.FILES.get("csv_file")
    if not upload:
        messages.error(request, "Choose a file first.")
        return redirect(f"{reverse('settings')}?tab=data")
    if upload.size > MAX_CSV_IMPORT_SIZE:
        messages.error(request, f'"{upload.name}" is too large. Please upload a file under 50MB.')
        return redirect(f"{reverse('settings')}?tab=data")

    kind = csv_import.detect_kind(upload.name)
    if kind is None:
        messages.error(request, f'"{upload.name}" isn\'t a .csv, .json, or .zip file.')
        return redirect(f"{reverse('settings')}?tab=data")

    os.makedirs(CSV_IMPORT_DIR, exist_ok=True)
    path = os.path.join(CSV_IMPORT_DIR, f"{uuid.uuid4().hex}.{kind}")
    with open(path, "wb") as f:
        for chunk in upload.chunks():
            f.write(chunk)

    pending = {"path": path, "filename": upload.name, "kind": kind}

    if kind == "csv":
        try:
            with open(path, "rb") as f:
                headers = csv_import.open_csv_reader(f).fieldnames or []
        except (OSError, UnicodeDecodeError):
            headers = []
        if not headers:
            os.remove(path)
            messages.error(request, f'"{upload.name}" doesn\'t look like a CSV file (no header row found).')
            return redirect(f"{reverse('settings')}?tab=data")
        pending["headers"] = headers
        pending["mapping"] = csv_import.detect_mapping(headers)
    elif kind == "json":
        try:
            with open(path, "rb") as f:
                data = json.loads(f.read().decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            os.remove(path)
            messages.error(request, f'"{upload.name}" doesn\'t look like a valid JSON file.')
            return redirect(f"{reverse('settings')}?tab=data")
        from tracker import backup

        rows, errors = csv_import.parse_json_rows(data, limit=1)
        has_lists = backup.is_spool_backup(data) and backup.list_summary(data)["lists"]
        if not rows and not errors and not has_lists:
            os.remove(path)
            messages.error(request, f'"{upload.name}" doesn\'t contain any recognizable watch history.')
            return redirect(f"{reverse('settings')}?tab=data")
    else:  # zip
        try:
            with zipfile.ZipFile(path):
                pass
        except zipfile.BadZipFile:
            os.remove(path)
            messages.error(request, f'"{upload.name}" doesn\'t look like a valid zip file.')
            return redirect(f"{reverse('settings')}?tab=data")
        rows, errors = csv_import.parse_zip_file(path, limit=1)
        if not rows and not errors:
            os.remove(path)
            messages.error(request, f'"{upload.name}" doesn\'t contain any recognizable watch history in its .csv/.json entries.')
            return redirect(f"{reverse('settings')}?tab=data")

    _discard_pending_csv_import(request)
    request.session["csv_import"] = pending
    return redirect("import_csv_preview")


@login_required
def import_csv_preview(request):
    pending = request.session.get("csv_import")
    if not pending:
        messages.error(request, "No import in progress. Upload a file to start.")
        return redirect(f"{reverse('settings')}?tab=data")

    sample_rows, sample_errors = _parse_pending_import(pending, limit=10)
    kind = pending["kind"]

    context = {
        "filename": pending["filename"],
        "kind": kind,
        "headers": pending.get("headers", []),
        "mapping": pending.get("mapping", {}),
        "fields": csv_import.FIELDS,
        "required_fields": csv_import.REQUIRED_FIELDS,
        "sample_rows": sample_rows,
        "sample_errors": sample_errors,
        "missing_required": (
            [f for f in csv_import.REQUIRED_FIELDS if f not in pending["mapping"]] if kind == "csv" else []
        ),
    }
    return render(request, "tracker/import_csv_preview.html", context)


@login_required
@require_POST
def import_csv_remap(request):
    pending = request.session.get("csv_import")
    if not pending:
        return redirect(f"{reverse('settings')}?tab=data")
    mapping = {}
    for field in csv_import.FIELDS:
        header = request.POST.get(f"map_{field}", "")
        if header:
            mapping[field] = header
    pending["mapping"] = mapping
    request.session["csv_import"] = pending
    return redirect("import_csv_preview")


@login_required
@require_POST
def import_csv_cancel(request):
    _discard_pending_csv_import(request)
    messages.info(request, "CSV import cancelled.")
    return redirect(f"{reverse('settings')}?tab=data")



# A real Trakt "Export now" zip can carry 10k+ watch events - scanning
# it, or a user reviewing it over several sittings, must never be cut
# off mid-way, so this is deliberately generous. Stale scanning/ready
# sessions past this point are fair game for the nightly cleanup sweep
# (tasks.expire_import_sessions); an explicit cancel (import_review_cancel)
# doesn't wait for it.
IMPORT_SESSION_EXPIRY = timedelta(days=7)
# Server-side pagination for the review page's own candidate table -
# "don't render thousands of candidates into DOM" (import_pipeline.py's
# own module docstring covers the read-only/write split this page sits
# in front of).
IMPORT_REVIEW_PAGE_SIZE = 50
# The review page's own bulk-selection toolbar - (scope, label) pairs,
# each posted to import_review_select_bulk as-is. "all" (Select all
# importable) is always offered; the rest mirror the status/content-type
# filter options so a category visible in the filter dropdown can also
# be bulk-selected in one click.
IMPORT_REVIEW_BULK_SELECT_SCOPES = [
    ("all", "all importable"),
    ("movie", "Movies"),
    ("tv", "TV"),
    ("anime", "Anime"),
    ("new", "New"),
    ("existing", "Existing"),
]


@login_required
@require_POST
def import_csv_commit(request):
    """Stages the already-parsed file as an ImportSession + a scan task
    instead of writing anything to Spool directly - the core Import
    Review rule (see import_pipeline.py's own docstring): nothing an
    initial import would write lands until the user has reviewed and
    confirmed it. The upload/preview/remap steps above are unchanged;
    this used to be the one step that wrote directly (csv_import.
    commit_rows) and now only ever creates staging rows."""
    profile = Profile.objects.filter(user=request.user).first()
    pending = request.session.get("csv_import")
    if profile is None or not pending:
        return redirect(f"{reverse('settings')}?tab=data")

    if pending["kind"] == "csv":
        missing_required = [f for f in csv_import.REQUIRED_FIELDS if f not in pending["mapping"]]
        if missing_required:
            messages.error(request, f"Map the required column(s) first: {', '.join(missing_required)}.")
            return redirect("import_csv_preview")

    request.session.pop("csv_import", None)  # ownership of the temp file passes to the scan task below
    session = ImportSession.objects.create(
        profile=profile, source=pending["kind"], status=ImportSession.Status.SCANNING,
        source_filename=pending["filename"],
        source_metadata={"path": pending["path"]},
        import_options={"mapping": pending.get("mapping")} if pending["kind"] == "csv" else {},
        expires_at=timezone.now() + IMPORT_SESSION_EXPIRY,
    )
    # _dispatch_sync_task_safely is a generic bounded-wait dispatch
    # helper (not "sync" as in provider sync - see its own docstring),
    # reused as-is rather than duplicating the same thread/timeout logic
    # for scan/commit dispatch too.
    _dispatch_sync_task_safely(tasks.scan_import_session, [session.id])
    return redirect("import_review", session_id=session.id)


@login_required
@require_POST
def import_imdb_upload(request):
    """IMDb's export format is fixed (unlike the generic CSV path, there's
    no ambiguous column to map), so this skips straight from upload to a
    staged ImportSession + scan task - no preview/remap step at all, the
    same one-step shape Trakt/Simkl's own OAuth-connect import uses."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        return redirect(f"{reverse('settings')}?tab=data")
    upload = request.FILES.get("csv_file")
    if not upload:
        messages.error(request, "Choose a file first.")
        return redirect(f"{reverse('settings')}?tab=data")
    if upload.size > MAX_CSV_IMPORT_SIZE:
        messages.error(request, f'"{upload.name}" is too large. Please upload a file under 50MB.')
        return redirect(f"{reverse('settings')}?tab=data")
    if not upload.name.lower().endswith(".csv"):
        messages.error(request, f'"{upload.name}" isn\'t a .csv file.')
        return redirect(f"{reverse('settings')}?tab=data")

    os.makedirs(CSV_IMPORT_DIR, exist_ok=True)
    path = os.path.join(CSV_IMPORT_DIR, f"{uuid.uuid4().hex}.csv")
    with open(path, "wb") as f:
        for chunk in upload.chunks():
            f.write(chunk)

    with open(path, "rb") as f:
        headers = csv_import.open_csv_reader(f).fieldnames or []
    kind = imdb_import.detect_file_kind(headers)
    if kind is None:
        os.remove(path)
        messages.error(request, f'"{upload.name}" doesn\'t look like an IMDb ratings or watchlist export.')
        return redirect(f"{reverse('settings')}?tab=data")

    session = ImportSession.objects.create(
        profile=profile, source=ImportSession.Source.IMDB, status=ImportSession.Status.SCANNING,
        source_filename=upload.name,
        source_metadata={"path": path, "imdb_kind": kind},
        expires_at=timezone.now() + IMPORT_SESSION_EXPIRY,
    )
    _dispatch_sync_task_safely(tasks.scan_import_session, [session.id])
    return redirect("import_review", session_id=session.id)


@login_required
@require_POST
def import_letterboxd_upload(request):
    """Same one-step upload shape as import_imdb_upload above - the zip's
    own contents (which of watched.csv/ratings.csv/watchlist.csv it has)
    decide what gets imported, nothing for the user to configure first."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        return redirect(f"{reverse('settings')}?tab=data")
    upload = request.FILES.get("csv_file")
    if not upload:
        messages.error(request, "Choose a file first.")
        return redirect(f"{reverse('settings')}?tab=data")
    if upload.size > MAX_CSV_IMPORT_SIZE:
        messages.error(request, f'"{upload.name}" is too large. Please upload a file under 50MB.')
        return redirect(f"{reverse('settings')}?tab=data")
    if not upload.name.lower().endswith(".zip"):
        messages.error(request, f'"{upload.name}" isn\'t a .zip file. Export your data from Letterboxd\'s Settings → Import and export first.')
        return redirect(f"{reverse('settings')}?tab=data")

    os.makedirs(CSV_IMPORT_DIR, exist_ok=True)
    path = os.path.join(CSV_IMPORT_DIR, f"{uuid.uuid4().hex}.zip")
    with open(path, "wb") as f:
        for chunk in upload.chunks():
            f.write(chunk)

    try:
        with zipfile.ZipFile(path) as zf:
            names = {n.lower() for n in zf.namelist()}
    except zipfile.BadZipFile:
        os.remove(path)
        messages.error(request, f'"{upload.name}" doesn\'t look like a valid zip file.')
        return redirect(f"{reverse('settings')}?tab=data")
    if not ({"watched.csv", "ratings.csv", "watchlist.csv", "diary.csv"} & names):
        os.remove(path)
        messages.error(request, f'"{upload.name}" doesn\'t look like a Letterboxd export. No watched.csv, ratings.csv, or watchlist.csv found inside.')
        return redirect(f"{reverse('settings')}?tab=data")

    session = ImportSession.objects.create(
        profile=profile, source=ImportSession.Source.LETTERBOXD, status=ImportSession.Status.SCANNING,
        source_filename=upload.name,
        source_metadata={"path": path},
        expires_at=timezone.now() + IMPORT_SESSION_EXPIRY,
    )
    _dispatch_sync_task_safely(tasks.scan_import_session, [session.id])
    return redirect("import_review", session_id=session.id)


@login_required
@require_POST
def import_tvtime_upload(request):
    """Same one-step upload shape as import_imdb_upload/
    import_letterboxd_upload above - a TV Time Liberator export's fixed
    column set (tracker/tvtime_import.py) needs no remap step either."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        return redirect(f"{reverse('settings')}?tab=data")
    upload = request.FILES.get("csv_file")
    if not upload:
        messages.error(request, "Choose a file first.")
        return redirect(f"{reverse('settings')}?tab=data")
    if upload.size > MAX_CSV_IMPORT_SIZE:
        messages.error(request, f'"{upload.name}" is too large. Please upload a file under 50MB.')
        return redirect(f"{reverse('settings')}?tab=data")
    if not upload.name.lower().endswith(".csv"):
        messages.error(request, f'"{upload.name}" isn\'t a .csv file.')
        return redirect(f"{reverse('settings')}?tab=data")

    os.makedirs(CSV_IMPORT_DIR, exist_ok=True)
    path = os.path.join(CSV_IMPORT_DIR, f"{uuid.uuid4().hex}.csv")
    with open(path, "wb") as f:
        for chunk in upload.chunks():
            f.write(chunk)

    with open(path, "rb") as f:
        headers = csv_import.open_csv_reader(f).fieldnames or []
    if not tvtime_import.looks_like_tvtime_export(headers):
        os.remove(path)
        messages.error(request, f'"{upload.name}" doesn\'t look like a TV Time Liberator export.')
        return redirect(f"{reverse('settings')}?tab=data")

    session = ImportSession.objects.create(
        profile=profile, source=ImportSession.Source.TVTIME, status=ImportSession.Status.SCANNING,
        source_filename=upload.name,
        source_metadata={"path": path},
        expires_at=timezone.now() + IMPORT_SESSION_EXPIRY,
    )
    _dispatch_sync_task_safely(tasks.scan_import_session, [session.id])
    return redirect("import_review", session_id=session.id)


def _get_import_session_or_404(request, session_id):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    session = get_object_or_404(ImportSession, pk=session_id, profile=profile)
    return profile, session


def _import_review_filter_candidates(qs, request):
    content_type = request.GET.get("content_type", "")
    if content_type in (MediaType.MOVIE, MediaType.TV, MediaType.ANIME):
        qs = qs.filter(media_type=content_type)

    status = request.GET.get("status", "")
    if status == "new":
        qs = qs.filter(matched_title__isnull=True, conflict_type="").exclude(
            action=ImportCandidate.Action.NOOP_DUPLICATE
        )
    elif status == "existing":
        qs = qs.filter(matched_title__isnull=False, conflict_type="").exclude(
            action=ImportCandidate.Action.NOOP_DUPLICATE
        )
    elif status == "duplicate":
        qs = qs.filter(action=ImportCandidate.Action.NOOP_DUPLICATE)
    elif status == "conflict":
        qs = qs.exclude(conflict_type="")
    elif status == "error":
        qs = qs.filter(status=ImportCandidate.Status.FAILED)

    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(title_name__icontains=q)
    return qs


@login_required
def import_review(request, session_id):
    """The one review page every source (currently CSV/JSON/ZIP; Trakt/
    Simkl/Nuvio in a later stage) lands on after a scan - summary,
    server-side filtered+paginated candidate list, selection controls,
    and the commit trigger, all gated on session.status. See
    partials/import_review_status.html for the scanning/importing
    polling fragment this page embeds."""
    profile, session = _get_import_session_or_404(request, session_id)

    context = {"session": session}
    if session.status != ImportSession.Status.SCANNING:
        candidates = _import_review_filter_candidates(
            session.candidates.select_related("matched_title").order_by("id"), request
        )
        paginator = Paginator(candidates, IMPORT_REVIEW_PAGE_SIZE)
        page_obj = paginator.get_page(request.GET.get("page"))
        query_without_page = request.GET.copy()
        query_without_page.pop("page", None)
        context.update(
            {
                "page_obj": page_obj,
                "content_type": request.GET.get("content_type", ""),
                "status_filter": request.GET.get("status", ""),
                "q": request.GET.get("q", ""),
                "base_query": query_without_page.urlencode(),
                "full_query": request.GET.urlencode(),
                "bulk_select_scopes": IMPORT_REVIEW_BULK_SELECT_SCOPES,
            }
        )
    return render(request, "tracker/import_review.html", context)


@login_required
def import_review_status(request, session_id):
    """The review page's own self-polling fragment (same server-decides-
    when-to-stop hx-trigger pattern as settings_logs_table.html/
    logs_table_partial) - once scanning/importing is no longer in
    progress it sends HX-Refresh so htmx does a full reload, landing the
    user on the now-interactive (or completed) page instead of a stale
    fragment that never grows the candidate list/results it's missing."""
    profile, session = _get_import_session_or_404(request, session_id)
    response = render(request, "tracker/partials/import_review_status.html", {"session": session})
    if session.status not in (ImportSession.Status.SCANNING, ImportSession.Status.IMPORTING):
        response["HX-Refresh"] = "true"
    return response


def _import_review_redirect(session_id, next_qs):
    url = reverse("import_review", args=[session_id])
    # Re-encode the user-supplied query string so it can only ever add
    # parameters to the fixed review path, never change the redirect target.
    qs = urlencode(parse_qsl(next_qs or "", keep_blank_values=True)[:50])
    return f"{url}?{qs}" if qs else url


@login_required
@require_POST
def import_review_select_bulk(request, session_id):
    """Category/status-level selection - a scoped queryset .update(),
    never a form carrying individual ids (see import_pipeline.py's own
    docstring on why preview/selection must scale to 10,000+ items).
    FAILED (unresolvable) candidates are always excluded - invalid/
    unresolved candidates must never be silently selected."""
    profile, session = _get_import_session_or_404(request, session_id)
    if session.status != ImportSession.Status.READY:
        return redirect("import_review", session_id=session.id)

    scope = request.POST.get("scope", "all")
    selected = request.POST.get("selected") == "1"
    qs = session.candidates.exclude(status=ImportCandidate.Status.FAILED)
    if scope in (MediaType.MOVIE, MediaType.TV, MediaType.ANIME):
        qs = qs.filter(media_type=scope)
    elif scope == "new":
        qs = qs.filter(matched_title__isnull=True, conflict_type="").exclude(
            action=ImportCandidate.Action.NOOP_DUPLICATE
        )
    elif scope == "existing":
        qs = qs.filter(matched_title__isnull=False, conflict_type="").exclude(
            action=ImportCandidate.Action.NOOP_DUPLICATE
        )
    elif scope == "duplicate":
        qs = qs.filter(action=ImportCandidate.Action.NOOP_DUPLICATE)
    elif scope == "conflict":
        qs = qs.exclude(conflict_type="")
    # scope == "all": every non-failed candidate.

    updated = qs.update(selected=selected)
    session.selected_items = session.candidates.filter(selected=True).count()
    session.save(update_fields=["selected_items"])
    messages.success(request, f"{updated} row{'s' if updated != 1 else ''} {'selected' if selected else 'deselected'}.")
    return redirect(_import_review_redirect(session.id, request.POST.get("next_qs", "")))


@login_required
@require_POST
def import_review_select_page(request, session_id):
    """Applies the current page's own checkbox states in one request -
    bounded by IMPORT_REVIEW_PAGE_SIZE candidate ids regardless of how
    large the overall import is, never thousands of ids in one form.
    candidate_id carries every row rendered on the page (checked or
    not); selected_id carries only the ones actually checked - standard
    checkbox POST semantics, so unchecking a row is expressed too."""
    profile, session = _get_import_session_or_404(request, session_id)
    if session.status != ImportSession.Status.READY:
        return redirect("import_review", session_id=session.id)

    candidate_ids = [int(v) for v in request.POST.getlist("candidate_id") if v.isdigit()]
    selected_ids = {int(v) for v in request.POST.getlist("selected_id") if v.isdigit()}
    if candidate_ids:
        # Ownership already scoped by import_session=session (verified
        # against this profile above) - a candidate_id for another
        # profile's session can never be toggled here.
        eligible = session.candidates.filter(id__in=candidate_ids, status=ImportCandidate.Status.PENDING)
        eligible.exclude(id__in=selected_ids).update(selected=False)
        eligible.filter(id__in=selected_ids).update(selected=True)
        session.selected_items = session.candidates.filter(selected=True).count()
        session.save(update_fields=["selected_items"])
    return redirect(_import_review_redirect(session.id, request.POST.get("next_qs", "")))


@login_required
@require_POST
def import_review_commit(request, session_id):
    profile, session = _get_import_session_or_404(request, session_id)
    if session.status != ImportSession.Status.READY:
        return redirect("import_review", session_id=session.id)
    has_backup_lists = bool(session.source_metadata.get("backup_lists"))
    if not has_backup_lists and not session.candidates.filter(selected=True, status=ImportCandidate.Status.PENDING).exists():
        messages.error(request, "Select at least one item to import.")
        return redirect("import_review", session_id=session.id)

    session.status = ImportSession.Status.IMPORTING
    session.save(update_fields=["status"])
    _dispatch_sync_task_safely(tasks.commit_import_session, [session.id])
    return redirect("import_review", session_id=session.id)


@login_required
@require_POST
def import_review_cancel(request, session_id):
    profile, session = _get_import_session_or_404(request, session_id)
    # PAUSED included so a user isn't stuck unable to abort a WeTrakr
    # pull that's checkpointed mid-way waiting for tomorrow's quota - see
    # ImportSession.Status.PAUSED.
    if session.status not in (
        ImportSession.Status.SCANNING, ImportSession.Status.READY, ImportSession.Status.PAUSED,
    ):
        return redirect("import_review", session_id=session.id)
    session.status = ImportSession.Status.CANCELLED
    session.completed_at = timezone.now()
    session.save(update_fields=["status", "completed_at"])
    import_pipeline.discard_session(session)
    messages.info(request, "Import cancelled. Nothing was imported.")
    return redirect(f"{reverse('settings')}?tab=connected_apps")



# --------------------------------------------------------------------
# Scheduled backups (Settings -> Import & Export) - see
# tracker/backup_destinations.py. Each profile sets up its own.
# --------------------------------------------------------------------

BACKUP_OAUTH_KINDS = ("gdrive", "dropbox")


def _backup_card_context(request, profile):
    from . import backup_destinations

    destinations = {d.kind: d for d in BackupDestination.objects.filter(profile=profile)}
    rows = []
    # Mockup 36: the server folder (always available) first, then WebDAV,
    # then the two that need the owner's app keys.
    order = {"folder": 0, "webdav": 1, "gdrive": 2, "dropbox": 3}
    for kind, label in sorted(BackupDestination.Kind.choices, key=lambda c: order.get(c[0], 9)):
        destination = destinations.get(kind)
        rows.append({
            "kind": kind,
            "label": label,
            "destination": destination,
            "next_run_at": backup_destinations.next_run_at(destination) if destination else None,
            "available": kind not in BACKUP_OAUTH_KINDS or bool(all(instance_config.get_backup_credentials(kind))),
        })
    return {
        "backup_rows": rows,
        "backup_frequencies": BackupDestination.Frequency.choices,
        "any_backup_enabled": any(d.enabled for d in destinations.values()),
    }


def _redirect_to_backups():
    return redirect(f"{reverse('settings')}?tab=data#backups")


def _apply_backup_schedule(destination, post):
    frequency = post.get("frequency")
    if frequency in BackupDestination.Frequency.values:
        destination.frequency = frequency
    try:
        destination.keep_last = max(0, min(int(post.get("keep_last", destination.keep_last)), 365))
    except (TypeError, ValueError):
        pass


@login_required
def backup_connect(request, kind):
    """Starts Google Drive/Dropbox OAuth for this profile's backups."""
    from . import backup_destinations

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or kind not in BACKUP_OAUTH_KINDS:
        raise Http404
    client_id, client_secret = instance_config.get_backup_credentials(kind)
    label = BackupDestination.Kind(kind).label
    if not client_id or not client_secret:
        messages.error(request, f"{label} backups aren't set up on this server yet - ask the server owner to add its app credentials under Server Integrations.")
        return _redirect_to_backups()
    state = secrets.token_urlsafe(24)
    request.session[f"backup_{kind}_oauth_state"] = state
    request.session[f"backup_{kind}_schedule"] = {
        "frequency": request.GET.get("frequency", ""), "keep_last": request.GET.get("keep_last", ""),
    }
    redirect_uri = request.build_absolute_uri(reverse("backup_callback", args=[kind]))
    return redirect(backup_destinations.authorize_url(kind, client_id, redirect_uri, state))


@login_required
def backup_callback(request, kind):
    from . import backup_destinations

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or kind not in BACKUP_OAUTH_KINDS:
        raise Http404
    label = BackupDestination.Kind(kind).label
    expected_state = request.session.pop(f"backup_{kind}_oauth_state", None)
    schedule = request.session.pop(f"backup_{kind}_schedule", None) or {}
    if not expected_state or request.GET.get("state") != expected_state:
        messages.error(request, f"That {label} connection request expired - please try again.")
        return _redirect_to_backups()
    code = request.GET.get("code")
    if not code:
        messages.error(request, f"{label} didn't grant access{': ' + request.GET['error'] if request.GET.get('error') else ''}.")
        return _redirect_to_backups()
    client_id, client_secret = instance_config.get_backup_credentials(kind)
    redirect_uri = request.build_absolute_uri(reverse("backup_callback", args=[kind]))
    try:
        refresh_token, account_label = backup_destinations.exchange_code(kind, client_id, client_secret, code, redirect_uri)
    except (backup_destinations.BackupError, requests.RequestException, ValueError, KeyError) as exc:
        messages.error(request, redact_secrets(f"Couldn't connect {label}: {exc}"))
        return _redirect_to_backups()
    destination, created = BackupDestination.objects.get_or_create(profile=profile, kind=kind)
    destination.set_secret(refresh_token)
    destination.account_label = account_label
    destination.enabled = True
    destination.last_error = ""
    if created:
        _apply_backup_schedule(destination, schedule)
    destination.save()
    _dispatch_sync_task_safely(tasks.run_scheduled_backup, [destination.id, True])
    messages.success(request, f"{label} connected - your first backup is on its way.")
    return _redirect_to_backups()


@login_required
@require_POST
def backup_destination_save(request, kind):
    """Creates/updates a WebDAV or server-folder destination, or just the
    schedule (frequency/keep/enabled) of any existing one."""
    from . import backup_destinations

    profile = Profile.objects.filter(user=request.user).first()
    if profile is None or kind not in BackupDestination.Kind.values:
        raise Http404
    label = BackupDestination.Kind(kind).label
    destination = BackupDestination.objects.filter(profile=profile, kind=kind).first()
    if destination is None:
        if kind in BACKUP_OAUTH_KINDS:
            raise Http404
        destination = BackupDestination(profile=profile, kind=kind)

    if kind == "webdav" and "url" in request.POST:
        url = request.POST.get("url", "").strip()
        if not url.lower().startswith(("http://", "https://")):
            messages.error(request, "Enter the WebDAV folder's full address, starting with https:// (or http://).")
            return _redirect_to_backups()
        destination.url = url[:500]
        destination.username = request.POST.get("username", "").strip()[:255]
        password = request.POST.get("password", "")
        if password:
            destination.set_secret(password)
        try:
            backup_destinations.WebDAV(destination).check()
        except backup_destinations.BackupError as exc:
            messages.error(request, redact_secrets(f"Couldn't use that WebDAV folder: {exc}"))
            return _redirect_to_backups()
    elif kind == "folder" and "folder" in request.POST:
        destination.folder = backup_destinations.safe_subfolder(request.POST.get("folder", ""))[:255]

    _apply_backup_schedule(destination, request.POST)
    if "enabled" in request.POST or destination.pk is None:
        destination.enabled = request.POST.get("enabled", "1") == "1"
    is_new = destination.pk is None
    destination.save()
    if is_new:
        _dispatch_sync_task_safely(tasks.run_scheduled_backup, [destination.id, True])
        messages.success(request, f"{label} backups turned on - your first backup is on its way.")
    else:
        messages.success(request, f"{label} backup settings saved.")
    return _redirect_to_backups()


@login_required
@require_POST
def backup_run_now(request, kind):
    profile = Profile.objects.filter(user=request.user).first()
    destination = BackupDestination.objects.filter(profile=profile, kind=kind).first() if profile else None
    if destination is None:
        raise Http404
    _dispatch_sync_task_safely(tasks.run_scheduled_backup, [destination.id, True])
    messages.success(request, f"Backing up to {destination.get_kind_display()} now - refresh in a moment to see the result.")
    return _redirect_to_backups()


@login_required
@require_POST
def backup_destination_delete(request, kind):
    """Stops backups to this destination and forgets its credentials.
    Backups already uploaded there are left alone."""
    profile = Profile.objects.filter(user=request.user).first()
    destination = BackupDestination.objects.filter(profile=profile, kind=kind).first() if profile else None
    if destination is None:
        raise Http404
    destination.delete()
    messages.success(request, f"Removed {destination.get_kind_display()} backups. Files already there were kept.")
    return _redirect_to_backups()



# --------------------------------------------------------------------
# Import & Export activity - what's running or recently finished, so a
# user who left the page mid-import can see where it got to. Polls
# itself (every 3s) only while something is actually working.
# --------------------------------------------------------------------

TRANSFER_ACTIVITY_RECENT_DAYS = 3


def _session_progress(session):
    """(percent or None, short status text) for one Import Review session."""
    Status = ImportSession.Status
    if session.status == Status.SCANNING:
        if session.total_items:
            return int(100 * session.processed_items / session.total_items), f"Scanning - {session.processed_items:,} of {session.total_items:,} checked"
        return None, "Scanning - reading the file"
    if session.status == Status.IMPORTING:
        finishing = session.source_metadata.get("finishing")
        if finishing and finishing.get("total"):
            return int(100 * finishing.get("done", 0) / finishing["total"]), "Finishing up"
        if session.selected_items:
            return int(100 * session.processed_items / session.selected_items), f"Importing - {session.processed_items:,} of {session.selected_items:,}"
        return None, "Importing"
    if session.status == Status.READY:
        return None, f"Ready to review - {session.total_items:,} items"
    if session.status == Status.COMPLETED:
        restored = session.source_metadata.get("backup_lists_restored")
        if not session.imported_items and restored:
            # A list-only session (an IMDb/Letterboxd watchlist, a Spool
            # backup with no new history) has nothing to say "Imported 0"
            # about - that reads as if the import did nothing, when it
            # added real list items. See _import_log_detail's own
            # identical check for the Logs page's fuller version of this.
            return None, f"{restored['lists']:,} list{'s' if restored['lists'] != 1 else ''} restored ({restored['items']:,} titles added)"
        return None, f"Imported {session.imported_items:,}" + (f", {session.skipped_items + session.failed_items:,} skipped" if session.skipped_items + session.failed_items else "")
    if session.status == Status.FAILED:
        return None, f"Failed - {session.error_message[:120] or 'unknown error'}"
    return None, session.get_status_display()


def _transfer_activity_context(profile):
    since = timezone.now() - timedelta(days=TRANSFER_ACTIVITY_RECENT_DAYS)
    sessions = list(
        ImportSession.objects.filter(profile=profile)
        .filter(
            Q(status__in=(ImportSession.Status.SCANNING, ImportSession.Status.READY, ImportSession.Status.IMPORTING))
            | Q(updated_at__gte=since)
        )
        .order_by("-created_at")[:5]
    )
    for session in sessions:
        session.progress_pct, session.progress_text = _session_progress(session)
        session.label = session.source_filename or f"{session.get_source_display()} import"
    running_backups = list(BackupDestination.objects.filter(profile=profile, in_progress=True))
    from tracker import exports

    exports.prune_expired()
    export_jobs = list(
        ExportJob.objects.filter(profile=profile)
        .filter(Q(status__in=(ExportJob.Status.QUEUED, ExportJob.Status.RUNNING)) | Q(created_at__gte=since))
        .exclude(status=ExportJob.Status.FAILED, error="Expired")[:5]
    )
    for job in export_jobs:
        job.label = f"{exports.FORMAT_LABELS.get(job.fmt, job.fmt)} export"
    working = running_backups or any(
        s.status in (ImportSession.Status.SCANNING, ImportSession.Status.IMPORTING) for s in sessions
    ) or any(j.status in (ExportJob.Status.QUEUED, ExportJob.Status.RUNNING) for j in export_jobs)
    return {
        "transfer_sessions": sessions, "running_backups": running_backups, "export_jobs": export_jobs,
        "transfer_polling": bool(working),
    }


@login_required
@require_POST
def cancel_export_job(request, pk):
    """Settings > Import and backups' Cancel on an export that is still being
    built (mockup 36). Only the person's own job, only while queued or
    running; the worker skips a job that is no longer queued and throws away
    a file that finishes after this. Uses the existing statuses: the job
    fails with "Cancelled", its Logs row is marked cancelled."""
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    job = get_object_or_404(ExportJob, pk=pk, profile=profile)
    if job.status in (ExportJob.Status.QUEUED, ExportJob.Status.RUNNING):
        now = timezone.now()
        ExportJob.objects.filter(pk=job.pk).update(status=ExportJob.Status.FAILED, error="Cancelled", finished_at=now)
        DataLog.objects.filter(id=job.data_log_id).update(status=DataLog.Status.CANCELLED, finished_at=now)
        if job.notification_id:
            Notification.objects.filter(id=job.notification_id).update(message="Export cancelled.")
        messages.success(request, "Export cancelled.")
    if request.headers.get("HX-Request"):
        return render(request, "tracker/partials/transfer_activity.html", _transfer_activity_context(profile))
    return redirect(f"{reverse('settings')}?tab=data")


@login_required
def transfer_activity_partial(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    return render(request, "tracker/partials/transfer_activity.html", _transfer_activity_context(profile))


def _wrapped_preview(profile):
    from .wrapped import service as wrapped_service

    try:
        return wrapped_service.latest_preview(profile)
    except Exception:
        logging.getLogger(__name__).exception("Settings: couldn't look up the latest Wrapped recap")
        return None


def _wrapped_hidden(profile):
    from .wrapped import picture

    return picture.hidden_from_profile(profile)


def _wrapped_card_stats():
    """What the share picture can show (0.219.3: the same six choices as
    the Share popup's "Show on it")."""
    from .wrapped import picture

    return picture.SHOW


# --- Content warnings (DoesTheDogDie) -------------------------------------
# Every view here only reads the saved copy, except the two POSTs (Show
# warnings, Try again) and opening the topic picker - the only things that
# may lead to a request (tracker/content_warnings.py). Polling never starts
# a lookup. Without a key they all 404 and the page shows nothing new.

CW_POLL_EVERY_SECONDS = 2
CW_POLL_LIMIT = 15  # 15 polls x 2 s = 30 s


def _content_warnings_context(profile, kind, tmdb_id):
    """The closed tile: reads the saved copy only (0 requests)."""
    from . import content_warnings

    if not tmdb_id or kind not in ("movie", "tv") or not content_warnings.enabled():
        return {"cw": None}
    row = content_warnings.saved_copy(kind, int(tmdb_id))
    return {
        "cw": {
            "kind": kind,
            "tmdb_id": int(tmdb_id),
            "is_show": kind == "tv",
            "flagged": content_warnings.flagged_for(row, profile) if profile else 0,
        }
    }


def _cw_target(kind, tmdb_id):
    from . import content_warnings

    if kind not in ("movie", "tv") or not content_warnings.enabled():
        raise Http404
    return kind, int(tmdb_id)


def _cw_render(request, kind, tmdb_id, state, row=None, poll=0, slow=False):
    from . import content_warnings
    from .integrations import doesthedogdie

    profile = Profile.objects.filter(user=request.user).first()
    context = {
        "cw": {
            "kind": kind,
            "tmdb_id": tmdb_id,
            "is_show": kind == "tv",
            "flagged": content_warnings.flagged_for(row, profile) if profile else 0,
        },
        "state": state,
        "row": row,
        "poll_next": poll + 1,
        "polling": state == "waiting" and not slow and poll < CW_POLL_LIMIT,
        "slow": slow or (state == "waiting" and poll >= CW_POLL_LIMIT),
        "poll_every": CW_POLL_EVERY_SECONDS,
        "site_url": doesthedogdie.SITE_URL,
        "attribution": doesthedogdie.ATTRIBUTION,
    }
    if state == "ok" and row is not None:
        tiles = content_warnings.tiles(row, profile)
        context["tiles"] = tiles
        context["folds"] = [
            {"key": key, "label": label, "tiles": tiles[field]}
            for key, label, field in (
                ("mixed", "Viewers disagree", "mixed"),
                ("no", "Viewers said no", "said_no"),
                ("too_few", "Too few answers", "too_few"),
            )
            if tiles[field]
        ]
        context["saved_label"] = content_warnings.saved_label(row)
    elif state == "not_found" and row is not None:
        context["look_again_on"] = content_warnings.look_again_on(row)
    return render(request, "tracker/partials/content_warnings_tile.html", context)


@login_required
@require_POST
def content_warnings_show(request, kind, tmdb_id):
    """Show warnings: 0 requests for a saved copy, else queues one lookup."""
    from . import content_warnings

    kind, tmdb_id = _cw_target(kind, tmdb_id)
    row, state = content_warnings.click(kind, tmdb_id)
    return _cw_render(request, kind, tmdb_id, state, row)


@login_required
@require_POST
def content_warnings_retry(request, kind, tmdb_id):
    from . import content_warnings

    kind, tmdb_id = _cw_target(kind, tmdb_id)
    row, state = content_warnings.try_again(kind, tmdb_id)
    return _cw_render(request, kind, tmdb_id, state, row)


@login_required
def content_warnings_view(request, kind, tmdb_id):
    """Reads only: polling (?poll=n), Hide (?view=closed) and going back from
    the topic picker. Never starts a lookup."""
    from . import content_warnings

    kind, tmdb_id = _cw_target(kind, tmdb_id)
    if request.GET.get("view") == "closed":
        return _cw_render(request, kind, tmdb_id, "closed", content_warnings.saved_copy(kind, tmdb_id))
    row = ContentWarnings.objects.filter(tmdb_kind=kind, tmdb_id=tmdb_id).first()
    state = content_warnings.state_of(row)
    if state == "gone":
        return _cw_render(request, kind, tmdb_id, "closed", None)
    try:
        poll = max(0, int(request.GET.get("poll") or 0))
    except ValueError:
        poll = 0
    return _cw_render(request, kind, tmdb_id, state, row, poll=poll)


def _cw_topics_render(request, kind, tmdb_id, state, row=None, poll=0):
    from . import content_warnings

    profile = Profile.objects.filter(user=request.user).first()
    chosen = content_warnings.profile_topics(profile) if profile else set()
    groups = []
    if state == "ok" and row is not None:
        by_group = {}
        for topic in row.topics:
            by_group.setdefault(topic.get("group") or "Other", []).append(
                {**topic, "chosen": topic.get("id") in chosen}
            )
        groups = [{"name": name, "topics": by_group[name]} for name in row.groups if name in by_group]
    return render(request, "tracker/partials/content_warnings_topics.html", {
        "cw": {"kind": kind, "tmdb_id": tmdb_id, "is_show": kind == "tv"},
        "state": state,
        "groups": groups,
        "chosen_count": len(chosen),
        "poll_next": poll + 1,
        "polling": state == "waiting" and poll < CW_POLL_LIMIT,
        "slow": state == "waiting" and poll >= CW_POLL_LIMIT,
        "poll_every": CW_POLL_EVERY_SECONDS,
    })


@login_required
def content_warnings_topics(request, kind, tmdb_id):
    """Opening the topic picker (?open=1) may fetch or renew the server's
    topic list; polling (?poll=n) only reads it."""
    from . import content_warnings

    kind, tmdb_id = _cw_target(kind, tmdb_id)
    if request.GET.get("open"):
        row, state = content_warnings.open_topics()
        return _cw_topics_render(request, kind, tmdb_id, state, row)
    row = ContentWarningTopicList.objects.filter(pk=content_warnings.TOPIC_LIST_PK).first()
    state = content_warnings.state_of(row)
    try:
        poll = max(0, int(request.GET.get("poll") or 0))
    except ValueError:
        poll = 0
    return _cw_topics_render(request, kind, tmdb_id, "waiting" if state == "gone" else state, row, poll=poll)


@login_required
@require_POST
def content_warnings_topics_save(request, kind, tmdb_id):
    """Saves this person's topics (private to them) and goes back to the
    warnings, read from the saved copy (0 requests)."""
    from . import content_warnings

    kind, tmdb_id = _cw_target(kind, tmdb_id)
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    known = {t.get("id") for t in (getattr(content_warnings.topic_list(), "topics", None) or [])}
    ids = []
    for value in request.POST.getlist("topic"):
        if value.isdigit() and int(value) not in ids and (not known or int(value) in known):
            ids.append(int(value))
    profile.content_warning_topics = ids[:100]
    profile.save(update_fields=["content_warning_topics"])
    row = content_warnings.saved_copy(kind, tmdb_id)
    return _cw_render(request, kind, tmdb_id, row.status if row else "closed", row)
