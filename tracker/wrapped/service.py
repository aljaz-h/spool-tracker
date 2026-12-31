"""Builds a profile's Wrapped recap for a period: the stats, the card HTML,
the PNG, and the delivery (a bell/push notification and, when set, a Discord
post). One code path shared by the scheduled Celery tasks and the page's
"Create image" button."""

import calendar
import logging
import re
from datetime import date, datetime, timedelta

import requests
from django.urls import reverse
from django.utils import timezone

from tracker import notifications
from tracker.models import Notification, WrappedReport

from . import artwork, extras, render, trends
from .entries import history_entries, profile_tz
from .stats import compute_stats
from .year_stats import compute_all_time, compute_year_in_review

logger = logging.getLogger(__name__)

# What a profile can leave off the share image (Profile.wrapped_hidden_stats
# holds the keys that are off). "name" is the owner's name in the corner.
CARD_STATS = (
    ("first_last", "First and last play"),
    ("top_titles", "Top 3 shows and movies"),
    ("split", "Movies, TV and anime split"),
    ("top_genre", "Top genre"),
    ("streak", "Longest streak"),
    ("rewatches", "Rewatches"),
    ("binge", "Biggest binge"),
    ("compare", "Compared to the last period"),
    ("badges", "Badges earned"),
    ("personality", "Watch personality"),
    ("name", "Show my name"),
)
CARD_KEYS = tuple(key for key, _label in CARD_STATS)


def month_range(year, month):
    since = date(year, month, 1)
    until = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return since, until


def year_range(year):
    return date(year, 1, 1), date(year + 1, 1, 1)


def period_label(kind, year, month=None):
    if kind == WrappedReport.Kind.ALL_TIME:
        return "All Time"
    if kind == WrappedReport.Kind.MONTHLY and month:
        return f"{calendar.month_name[month]} {year}"
    return str(year)


def period_bounds(kind, year, month=None):
    if kind == WrappedReport.Kind.ALL_TIME:
        return date(1970, 1, 1), date.today() + timedelta(days=1)
    if kind == WrappedReport.Kind.MONTHLY:
        return month_range(year, month)
    return year_range(year)


# Artwork is fetched here, on the server, and inlined into the card so the
# screenshot never waits on (or is blocked from) a browser loading images.
# Only the image hosts Spool itself stores URLs for.
_IMAGE_HOSTS = ("image.tmdb.org", "assets.fanart.tv")
_IMAGE_MAX_BYTES = 4 * 1024 * 1024
_image_cache = {}


def inline_image(url):
    """A data: URI for a poster/backdrop URL, or "" when it isn't one of the
    known image hosts or can't be fetched (the card falls back to its
    gradient)."""
    import base64
    from urllib.parse import urlparse

    if not url:
        return ""
    if url in _image_cache:
        return _image_cache[url]
    parts = urlparse(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in _IMAGE_HOSTS:
        return ""
    try:
        resp = requests.get(url, timeout=8, allow_redirects=False, stream=True)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "")
        body = resp.raw.read(_IMAGE_MAX_BYTES + 1, decode_content=True)
        if not content_type.startswith("image/") or len(body) > _IMAGE_MAX_BYTES:
            return ""
    except Exception:
        return ""
    data = f"data:{content_type};base64,{base64.b64encode(body).decode()}"
    if len(_image_cache) > 64:
        _image_cache.clear()
    _image_cache[url] = data
    return data


def previous_range(kind, year, month, since, until, today=None):
    """(since, until, label) of the period to compare with: the month before
    for a monthly recap, the year before otherwise. A period still in
    progress is compared with the same stretch of the previous one, so half a
    year isn't set against a whole one."""
    today = today or date.today()
    if kind == WrappedReport.Kind.MONTHLY:
        prev_since, prev_until = month_range(year - 1, 12) if month == 1 else month_range(year, month - 1)
        label = "last month"
    else:
        prev_since, prev_until = year_range(year - 1)
        label = "last year"
    elapsed_until = min(until, today + timedelta(days=1))
    if elapsed_until < until:
        if kind == WrappedReport.Kind.MONTHLY:
            prev_until = min(prev_until, prev_since + (elapsed_until - since))
        else:  # the same calendar dates a year earlier (Feb 29 has no twin)
            try:
                same_day = elapsed_until.replace(year=elapsed_until.year - 1)
            except ValueError:
                same_day = date(elapsed_until.year - 1, 3, 1)
            prev_until = min(prev_until, same_day)
    return prev_since, prev_until, label


def period_insights(profile, kind, year, month, entries):
    """The extra stats (extras.compute_insights) for a monthly/yearly recap
    or the Year in Review."""
    since, until = period_bounds(kind, year, month)
    prev_since, prev_until, label = previous_range(kind, year, month, since, until)
    surface = {
        WrappedReport.Kind.MONTHLY: "monthly",
        WrappedReport.Kind.YEARLY: "yearly",
        WrappedReport.Kind.YEAR_IN_REVIEW: "year_in_review",
    }[kind]
    return extras.compute_insights(
        profile, surface, entries, since, until,
        previous_range=(prev_since, prev_until), compare_label=label,
        discovery_word="this year" if kind != WrappedReport.Kind.MONTHLY else "this month",
    )


def hidden_from_profile(profile):
    return {key for key in (profile.wrapped_hidden_stats or []) if key in CARD_KEYS}


def card_context(profile, kind, year, month=None, fmt=render.DEFAULT_FORMAT, hidden=None, with_images=True):
    """(context for the card template, number of watches in the period).
    `hidden` overrides the profile's saved choices of what to leave off."""
    since, until = period_bounds(kind, year, month)
    entries = history_entries(profile, since, until)
    stats = compute_stats(entries, profile_tz(profile).key)
    hidden = hidden_from_profile(profile) if hidden is None else set(hidden)
    extra = period_insights(profile, kind, year, month, entries)
    chips = extra.chips(hidden)
    monthly = kind == WrappedReport.Kind.MONTHLY
    today = date.today()
    partial = (year == today.year and (not monthly or month == today.month))
    word = calendar.month_name[month].upper() if monthly else str(year)
    hours = str(round(stats.total_watch_minutes / 60))
    if monthly:
        # The streak pill is the "Longest streak" row; plays stand in when it is off.
        last = (str(stats.total_plays), "plays") if "streak" in hidden else (str(stats.longest_streak_days), "day streak")
        pills = [(hours, "hours"), (str(stats.total_titles), "titles"), last]
    else:
        pills = [(hours, "hours"), (str(stats.total_plays), "plays"), (str(stats.total_titles), "titles")]

    def banner(moment):
        if not moment or not with_images:
            return ""
        return inline_image(moment.backdrop_url) or inline_image(moment.poster_url)

    context = {
        "profile_display_name": profile.display_name,
        "period_label": period_label(kind, year, month),
        "period_type": "monthly" if monthly else "yearly",
        "period_title": word,
        "period_sub": f"{year} in review" if monthly else "Year in review",
        "period_word": word,
        "last_word": f"{word} so far" if partial and not monthly else word,
        "pills": pills,
        "stats": stats,
        "fmt": fmt if fmt in render.FORMATS else render.DEFAULT_FORMAT,
        "show_counts": not monthly,
        "first_image": banner(stats.first_play),
        "last_image": banner(stats.last_play),
        "hidden": sorted(hidden),
        "insights": extra,
        "chips": chips,
        "dense": bool(chips),
    }
    for key in CARD_KEYS:
        context[f"show_{key}"] = key not in hidden
    return context, len(entries)


def year_in_review_context(profile, year):
    since, until = year_range(year)
    entries = history_entries(profile, since, until)
    stats = compute_year_in_review(entries, year, profile_tz(profile).key)
    return {"profile_display_name": profile.display_name, "stats": stats, "entries": entries}, len(entries)


def year_in_review_page_context(profile, year):
    """Everything the Year in Review page (and its image export) needs."""
    context, count = year_in_review_context(profile, year)
    stats = context["stats"]
    if count:
        artwork.decorate_review(stats)
    extra = period_insights(profile, WrappedReport.Kind.YEAR_IN_REVIEW, year, None, context["entries"])
    sections = [
        (key, section) for key, section in (("shows", stats.shows), ("movies", stats.movies)) if section.total_plays
    ]
    return {
        "profile": profile,
        "year": year,
        "year_str": str(year),
        "next_year": year + 1,
        "stats": stats,
        "sections": sections,
        "chart_data": {**{key: chart_payload(section) for key, section in sections}, **heatmap_payload(extra)},
        "insights": extra,
        "insight_cards": extra.cards(INSIGHT_ORDER),
        "cover_tiles": [
            ("Plays", f"{stats.total_plays:,}"), ("Hours", stats.total_hours_display), ("Titles", f"{stats.total_titles:,}"),
            ("Movies", f"{stats.movies.total_titles:,}"), ("Shows", f"{stats.shows.total_titles:,}"),
        ],
        "has_history": bool(count),
        "trends": trends.trends_for(profile, year) if count else {},
    }


def days_on_spool(profile):
    """Days since the profile was made (0.219.0: from created_at, not from the
    first play, which can be years older after an import)."""
    tz = profile_tz(profile)
    made = getattr(profile, "created_at", None)
    if made is None:
        return 0
    return max((datetime.now(tz).date() - made.astimezone(tz).date()).days, 0) + 1


def all_time_context(profile):
    """Everything the All Time page needs: the whole watch history, not one period."""
    since, until = date(1900, 1, 1), date.today() + timedelta(days=1)
    entries = history_entries(profile, since, until)
    stats = compute_all_time(entries, profile_tz(profile).key)
    stats.days_on_spool = days_on_spool(profile)
    extra = extras.compute_insights(profile, "all_time", entries, since, until)
    if stats.has_data:
        artwork.decorate_all_time(stats)
    sections = [(key, s) for key, s in (("shows", stats.shows), ("movies", stats.movies)) if s.total_plays]
    chart = {key: {"genres": [{"name": g.name, "count": g.count} for g in s.genres]} for key, s in sections}
    chart["all"] = {"countries": [{"name": c.name, "count": c.count} for c in stats.countries]}
    chart.update(heatmap_payload(extra))
    return {
        "stats": stats,
        "insights": extra,
        "insight_cards": extra.cards(INSIGHT_ORDER),
        "sections": sections,
        "chart_data": chart,
        "since_line": f"Watching since {stats.first_year}" if stats.has_data else "",
        "cover_tiles": [
            ("Movies", f"{stats.movie_titles:,}"), ("Shows", f"{stats.show_titles:,}"),
            ("Episodes", f"{stats.episodes:,}"), ("Time watched", stats.time_display),
        ],
    }


# The order the highlight cards run in on the pages.
INSIGHT_ORDER = (
    "personality", "rewatches", "streak", "top_genre", "binge", "compare", "badges", "discoveries", "watchlist",
)


def heatmap_payload(extra):
    """The 7x24 watching grid as chart data (the "extras" block of the page's
    JSON), or nothing when there is no heatmap."""
    if extra.heatmap is None:
        return {}
    return {"extras": {"heatmap": extra.heatmap.grid, "peak": extra.heatmap.peak}}


def chart_payload(section):
    """A section's numbers as plain data for the page's charts."""

    def points(items):
        return [{"label": p.label, "plays": p.plays, "minutes": p.minutes} for p in items]

    def named(items):
        return [{"name": n.name, "count": n.count} for n in items]

    return {
        "weekly": points(section.weekly_activity),
        "monthly": points(section.monthly_activity),
        "secondary": named(section.secondary),
        "genres": named(section.genres),
        "countries": named(section.countries),
    }


def parse_options(query):
    """(format, hidden keys or None) from a request's query/form:
    ?fmt=square&hide=name,split. An unknown format falls back to the default;
    no `hide` at all means "use the profile's saved choices" (None)."""
    fmt = query.get("fmt", "")
    hide = None
    if "hide" in query:  # absent = the profile's saved choices
        hide = {k for k in (query.get("hide", "") or "").split(",") if k in CARD_KEYS}
    return (fmt if fmt in render.FORMATS else render.DEFAULT_FORMAT), hide


def image_filename(report):
    """What a downloaded recap is called: the kind, the period and when it
    was made, e.g. spool-wrapped-monthly-2026-10-20261101-1325.png."""
    Kind = WrappedReport.Kind
    slug = {
        Kind.MONTHLY: "monthly", Kind.YEARLY: "yearly", Kind.YEAR_IN_REVIEW: "year-in-review", Kind.ALL_TIME: "all-time",
    }.get(report.kind, str(report.kind))
    period = ""
    if report.kind == Kind.MONTHLY:
        period = f"{report.since:%Y-%m}"
    elif report.kind in (Kind.YEARLY, Kind.YEAR_IN_REVIEW):
        period = str(report.since.year)
    stamp = timezone.localtime(report.created_at).strftime("%Y%m%d-%H%M")
    return "-".join(["spool-wrapped", slug] + ([period] if period else []) + [stamp]) + ".png"


def page_url(kind, year, month=None):
    if kind == WrappedReport.Kind.ALL_TIME:
        return reverse("wrapped_all_time")
    if kind == WrappedReport.Kind.MONTHLY:
        return reverse("wrapped_month", args=[year, month])
    return reverse("wrapped_year", args=[year])


DISCORD_HOSTS = frozenset({"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"})


def is_discord_webhook(url):
    """True only for a real Discord webhook address (https, one of Discord's
    own hosts, /api/webhooks/...). The URL is typed in by the profile and the
    server posts to it, so anything else - an internal address, another
    host - must never be contacted."""
    from urllib.parse import urlparse

    try:
        parts = urlparse(url or "")
        host = (parts.hostname or "").rstrip(".").lower()
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and host in DISCORD_HOSTS
        and port in (None, 443)
        and not parts.username
        and parts.path.startswith("/api/webhooks/")
    )


_DISCORD_WEBHOOK_PATH = re.compile(r"/api/webhooks/(\d+)/([A-Za-z0-9_-]+)/?")
# Looked up by the validated host name, so the host that is posted to is one of
# these constants, never the typed-in text.
_DISCORD_BASE = {host: f"https://{host}" for host in DISCORD_HOSTS}


def discord_webhook_endpoint(url):
    """The address a recap is posted to, rebuilt from parts that are known to be
    safe: one of Discord's own hosts (from a fixed table), a numeric webhook id
    and a token of URL-safe characters. Anything else, including a query string
    or extra path segments, gives None, so the typed-in address is never what
    the server connects to."""
    from urllib.parse import urlparse

    if not is_discord_webhook(url):
        return None
    parts = urlparse(url)
    base = _DISCORD_BASE.get((parts.hostname or "").rstrip(".").lower())
    match = _DISCORD_WEBHOOK_PATH.fullmatch(parts.path)
    if base is None or match is None:
        return None
    return f"{base}/api/webhooks/{match.group(1)}/{match.group(2)}"


def safe_error(exc):
    """What's logged and stored about a failed delivery: the HTTP status or
    the exception type, never the message - a requests error message
    contains the full webhook URL, and the token in it is a secret."""
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None):
        return f"HTTP {response.status_code}"
    return type(exc).__name__


def _post_to_discord(webhook_url, path, profile, label):
    """Uploads the PNG itself, so nothing needs a public URL for Spool."""
    endpoint = discord_webhook_endpoint(webhook_url)
    if endpoint is None:
        raise ValueError("not a Discord webhook address")
    payload = {
        "embeds": [
            {
                "title": f"{profile.display_name}'s Spool Wrapped",
                "description": label,
                "color": 0xE8A63C,
                "image": {"url": "attachment://wrapped.png"},
            }
        ]
    }
    import json

    with open(path, "rb") as f:
        resp = requests.post(
            endpoint,
            data={"payload_json": json.dumps(payload)},
            files={"file": ("wrapped.png", f, "image/png")},
            timeout=20,
            allow_redirects=False,
        )
    resp.raise_for_status()


# Monthly recaps are kept for a year after they were made; yearly recaps and
# Year in Review reports are kept for good. A recap that found nothing, or
# failed, is only a note that it was tried, so it goes after 90 days.
MONTHLY_KEEP = timedelta(days=365)
NOTE_KEEP = timedelta(days=90)


def remove_reports(queryset):
    """Deletes reports and their image files. Returns how many rows went."""
    from pathlib import Path

    count = 0
    for report in list(queryset):
        if report.token:
            try:
                (render.generated_dir() / f"{report.token}.png").unlink(missing_ok=True)
            except OSError:
                logger.warning("Couldn't remove Wrapped image %s", Path(report.token).name)
        report.delete()
        count += 1
    return count


def prune_expired(now=None):
    """Applies the retention above. Run daily by tasks.generate_wrapped_recaps."""
    now = now or timezone.now()
    gone = remove_reports(
        WrappedReport.objects.filter(kind=WrappedReport.Kind.MONTHLY, created_at__lt=now - MONTHLY_KEEP)
    )
    gone += remove_reports(
        WrappedReport.objects.exclude(status=WrappedReport.Status.SUCCESS).filter(created_at__lt=now - NOTE_KEEP)
    )
    return gone


def saved_reports(profile):
    """The profile's kept recaps, newest period first, for the page's list."""
    reports = WrappedReport.objects.filter(profile=profile, status=WrappedReport.Status.SUCCESS).order_by(
        "-since", "-created_at"
    )
    return [
        {
            "report": r,
            "url": page_url(r.kind, r.since.year, r.since.month),
            "filename": image_filename(r) if r.token else "",
            "expires": r.created_at + MONTHLY_KEEP if r.kind == WrappedReport.Kind.MONTHLY else None,
        }
        for r in reports
    ]


def latest_preview(profile):
    """The newest saved monthly or yearly recap image, for the Preview card in
    Settings > Wrapped (mockup 34). None when the profile has no recap whose
    image is still on disk, and the card is then left out."""
    reports = WrappedReport.objects.filter(
        profile=profile,
        status=WrappedReport.Status.SUCCESS,
        kind__in=[WrappedReport.Kind.MONTHLY, WrappedReport.Kind.YEARLY],
        token__isnull=False,
    ).exclude(token="").order_by("-since", "-created_at")[:5]
    for report in reports:
        if (render.generated_dir() / f"{report.token}.png").is_file():
            return {
                "report": report,
                "label": report.period_label,
                "image_url": reverse("wrapped_image", args=[report.token]),
                "url": page_url(report.kind, report.since.year, report.since.month),
            }
    return None


def generate(profile, kind, year, month=None, deliver=True, fmt=render.DEFAULT_FORMAT, hidden=None):
    """Renders and stores one recap. Always returns a WrappedReport row
    (status "skipped_no_history" when nothing was watched, "failed" when
    rendering blew up) instead of raising, so a scheduled run over many
    profiles doesn't die on one bad one."""
    since, until = period_bounds(kind, year, month)
    label = period_label(kind, year, month)
    review = kind == WrappedReport.Kind.YEAR_IN_REVIEW
    all_time = kind == WrappedReport.Kind.ALL_TIME
    template_name = "" if (review or all_time) else (fmt if fmt in render.FORMATS else render.DEFAULT_FORMAT)
    base = dict(profile=profile, kind=kind, period_label=label, since=since, until=until, template_name=template_name)

    if all_time:
        # One long page, like the Year in Review, drawn by the browser; the
        # image is a screenshot of it. Only the latest copy is kept.
        context = all_time_context(profile)
        if not context["stats"].has_data:
            return WrappedReport.objects.create(**base, status=WrappedReport.Status.SKIPPED)
        try:
            from . import export

            token, _path = export.render_review_png(context, export.ALL_TIME_BODY)
        except Exception as exc:
            logger.exception("All Time image failed for profile %s", profile.id)
            return WrappedReport.objects.create(
                **base, status=WrappedReport.Status.FAILED, error_message=str(exc)[:500]
            )
        remove_reports(
            WrappedReport.objects.filter(profile=profile, kind=kind, status=WrappedReport.Status.SUCCESS)
        )
        return WrappedReport.objects.create(**base, token=token, status=WrappedReport.Status.SUCCESS)

    if review:
        context, count = year_in_review_context(profile, year)
    else:
        context, count = card_context(profile, kind, year, month, fmt=template_name, hidden=hidden)
    if not count:
        return WrappedReport.objects.create(**base, status=WrappedReport.Status.SKIPPED)

    if review:
        # The Year in Review is a page first (it's always there to read at
        # its own URL); the record marks it as made so the daily job doesn't
        # repeat it, and the image is made the same way as the cards.
        try:
            from . import export

            token, _path = export.render_review_png(year_in_review_page_context(profile, year))
        except Exception as exc:
            logger.exception("Year in Review image failed for profile %s (%s)", profile.id, label)
            token = None
            error = str(exc)[:500]
        else:
            error = ""
        remove_reports(
            WrappedReport.objects.filter(profile=profile, kind=kind, since=since, status=WrappedReport.Status.SUCCESS)
        )
        report = WrappedReport.objects.create(
            **base, token=token, status=WrappedReport.Status.SUCCESS, error_message=error
        )
        if deliver:
            notifications.notify(
                profile,
                Notification.Kind.WRAPPED_READY,
                lookup={"link": page_url(kind, year, month)},
                message=f"Your {label} Year in Review is ready.",
            )
        return report

    try:
        token, path = render.render_png("card", context, fmt=template_name)
    except Exception as exc:
        logger.exception("Wrapped render failed for profile %s (%s)", profile.id, label)
        return WrappedReport.objects.create(**base, status=WrappedReport.Status.FAILED, error_message=str(exc)[:500])

    # One kept copy per period: a re-created image replaces the old one.
    remove_reports(
        WrappedReport.objects.filter(profile=profile, kind=kind, since=since, status=WrappedReport.Status.SUCCESS)
    )
    report = WrappedReport.objects.create(**base, token=token, status=WrappedReport.Status.SUCCESS)
    if deliver:
        _deliver(profile, report, path, kind, year, month)
    return report


def _deliver(profile, report, path, kind, year, month):
    errors = []
    # Only someone who turned "Post my recaps to Discord" on (0.219.1).
    if profile.wrapped_discord_enabled and profile.wrapped_webhook_url:
        try:
            _post_to_discord(profile.wrapped_webhook_url, path, profile, report.period_label)
            report.delivered_discord = True
        except Exception as exc:
            reason = safe_error(exc)
            logger.warning("Wrapped Discord delivery failed for profile %s: %s", profile.id, reason)
            errors.append(f"Discord: {reason}")
    # 0.219.0: the "ready" notification is sent by announce() below, also
    # when the picture failed (the page has the numbers either way).
    if errors:
        report.error_message = "; ".join(errors)[:500]
    report.save(update_fields=["delivered_discord", "error_message"])


# ---- 0.219.0 (wrapped-prompt.md Part 5): when recaps come and what they say --

UPDATE_YEAR = 2026  # 0.219.0 came out in it: December 2026 and 2026 are made again, once
UPDATE_MIGRATION = "0108_wrapped_recaps_on"
READY_HOUR = 9  # on the 1st, in the profile's own time zone
MAX_FAILED = 3  # a picture that keeps failing isn't retried every hour forever


def update_time():
    """When 0.219.0 was installed (its migration's time): a period that came
    due before it gets no recap and no notification, except December 2026
    and 2026."""
    from django.db.migrations.recorder import MigrationRecorder

    row = MigrationRecorder.Migration.objects.filter(app="tracker", name=UPDATE_MIGRATION).first()
    return row.applied if row else None


def due_periods(profile, now):
    """The latest closed month and (in January) year at `now`, with the
    moment they became due: 09:00 on the 1st after them, local time."""
    from datetime import datetime as dt

    tz = profile_tz(profile)
    local = now.astimezone(tz)
    anchor = dt(local.year, local.month, 1, READY_HOUR, tzinfo=tz)
    if local < anchor:  # before 09:00 on the 1st: last month's turn is still to come
        prev = (anchor.date() - timedelta(days=1)).replace(day=1)
        anchor = dt(prev.year, prev.month, 1, READY_HOUR, tzinfo=tz)
    month_end = anchor.date() - timedelta(days=1)
    due = [(WrappedReport.Kind.MONTHLY, month_end.year, month_end.month, anchor)]
    if anchor.month == 1:
        due.append((WrappedReport.Kind.YEARLY, anchor.year - 1, None, anchor))
    return due


def short_label(kind, year, month):
    """"December", "2026" - the notification's own words."""
    if kind == WrappedReport.Kind.MONTHLY:
        return calendar.month_name[month]
    return str(year)


def announce(profile, kind, year, month, top_title_id=None):
    """The one notification per period: "Your December is ready", "Your 2026
    is ready", with the number one title (its poster) and a link to the
    page. The first one ever also says where recaps are turned off. Safe to
    call twice: it's looked up on its link and period."""
    first = not Notification.objects.filter(profile=profile, kind=Notification.Kind.WRAPPED_READY).exists()
    message = f"Your {short_label(kind, year, month)} is ready."
    if first:
        message += " Recaps can be turned off in Settings, Wrapped."
    link = page_url(kind, year, month)
    note, _created = notifications.notify(
        profile, Notification.Kind.WRAPPED_READY,
        # The period in data: a 0.218.0 note with the same link isn't this one.
        lookup={"link": link, "data": {"wrapped": f"{kind}:{year}:{month or 0}"}},
        message=message, title_id=top_title_id,
    )
    return note


def make_due_recaps(profile, now, since_update=None):
    """Makes the recaps that are due for one profile and announces them.
    Returns how many were made. Idempotent: a period with a recap (one that
    found nothing included) isn't made again; catches up after downtime,
    since the latest closed month and year are looked at every run."""
    from . import page as wrapped_page

    Kind = WrappedReport.Kind
    made = 0
    pending_notes = []
    for kind, year, month, ready_at in due_periods(profile, now):
        if not getattr(profile, "wrapped_monthly" if kind == Kind.MONTHLY else "wrapped_yearly"):
            continue
        redo = since_update is not None and (
            (kind == Kind.YEARLY and year == UPDATE_YEAR) or (kind == Kind.MONTHLY and (year, month) == (UPDATE_YEAR, 12))
        )
        if since_update is not None and ready_at < since_update and not redo:
            continue  # came due before the update: no old-period recaps or notifications
        since = period_bounds(kind, year, month)[0]
        rows = WrappedReport.objects.filter(profile=profile, kind=kind, since=since)
        # Done = made once the period was over (a picture made earlier from
        # the page, or by 0.218.0 with the old numbers, doesn't count).
        made_after = max(ready_at, since_update) if since_update is not None else ready_at
        done = rows.exclude(status=WrappedReport.Status.FAILED).filter(created_at__gte=made_after)
        if done.exists():
            continue
        failed = rows.filter(status=WrappedReport.Status.FAILED, created_at__gte=made_after)
        if failed.count() >= MAX_FAILED:
            continue
        report = generate(profile, kind, year, month)
        made += 1
        if report.status == WrappedReport.Status.SKIPPED:
            continue  # nothing watched: no notification
        period = (
            wrapped_page.Period(wrapped_page.MONTH, year, month) if kind == Kind.MONTHLY
            else wrapped_page.Period(wrapped_page.YEAR, year)
        )
        data = wrapped_page.page_data(profile, period)  # also warms the page for the click
        pending_notes.append((kind, year, month, (data.get("hero") or {}).get("top_title_id"), redo))
    # December 2026 and 2026 after the update: one notification, the year's.
    if any(k == Kind.YEARLY and r for k, _y, _m, _t, r in pending_notes):
        pending_notes = [n for n in pending_notes if not (n[0] == Kind.MONTHLY and n[4])]
    for kind, year, month, top, _redo in pending_notes:
        announce(profile, kind, year, month, top)
    return made
