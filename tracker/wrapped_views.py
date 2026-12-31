"""Wrapped: the recap page, the card/report HTML it embeds, the on-demand PNG
and the public image URL. See tracker/wrapped/ for the stats and rendering."""

import os
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from .models import Profile, WrappedReport
from .wrapped import render as wrapped_render
from .wrapped import page as wrapped_page
from .wrapped import picture, story
from .wrapped import service

Kind = WrappedReport.Kind
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")


def _profile_or_404(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    return profile


def _latest_with_plays(profile, today):
    """(year, month) of the newest month with a play, else today's."""
    months = wrapped_page.months_with_plays(profile)
    return months[0] if months else (today.year, today.month)


@login_required
def wrapped_home(request):
    """/wrapped/ - the newest year with a play (in the profile's own today:
    on January 1 an empty new year isn't the place to land)."""
    profile = _profile_or_404(request)
    year, _month = _latest_with_plays(profile, wrapped_page.local_today(profile))
    return redirect("wrapped_year", year=year)


MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]


def _report_kind(period):
    return {wrapped_page.MONTH: Kind.MONTHLY, wrapped_page.YEAR: Kind.YEARLY}.get(period.kind, Kind.ALL_TIME)


def _frame_url(period):
    if period.kind == wrapped_page.MONTH:
        return reverse("wrapped_month_frame", args=[period.year, period.month])
    if period.kind == wrapped_page.YEAR:
        return reverse("wrapped_year_frame", args=[period.year])
    return reverse("wrapped_all_time_frame")


def _share_context(request, profile, period, today):
    """The Share popup (0.219.3, mockup 64): size, what to show, a live
    preview, Copy, Download and (on phones) the phone's own share menu."""
    kind = _report_kind(period)
    month = period.month if period.kind == wrapped_page.MONTH else None
    year = period.year if period.kind != wrapped_page.ALL else 0
    fmt, hidden = picture.parse_options(request.GET)
    hidden = sorted(picture.hidden_from_profile(profile) if hidden is None else hidden)
    hide = ",".join(hidden)
    since = service.period_bounds(kind, year, month)[0]
    report = (
        WrappedReport.objects.filter(profile=profile, kind=kind, since=since, status=WrappedReport.Status.SUCCESS,
                                     template_name=picture.saved_as(fmt, hidden))
        .order_by("-created_at").first()
    )
    width, height = wrapped_render.format_size(fmt)
    return {
        "title": {wrapped_page.MONTH: "Share your month", wrapped_page.YEAR: "Share your year"}.get(period.kind, "Share your recap"),
        "report": report,
        "filename": service.image_filename(report) if report else "",
        "create_fields": {"kind": kind, "year": year or "", "month": month or "", "fmt": fmt, "hide": hide},
        "frame_url": _frame_url(period), "fmt": fmt, "hide": hide,
        "card_height": height, "preview_scale": round(300 / width, 5),
        "sizes": [(key, label.split()[0], h) for key, (label, _w, h) in wrapped_render.FORMATS.items()],
        "options": [(key, label, key not in hidden) for key, label in picture.SHOW],
    }


def _wrapped_page(request, period):
    """0.219.0: Month, Year and All time on one page (mockup 63)."""
    profile = _profile_or_404(request)
    today = wrapped_page.local_today(profile)
    data = wrapped_page.page_data(profile, period, today)
    months = wrapped_page.months_with_plays(profile)
    latest_year, latest_month = months[0] if months else (today.year, today.month)
    if period.kind == wrapped_page.MONTH:
        choices = [(f"{y}-{m}", f"{MONTH_NAMES[m - 1]} {y}") for y, m in months]
        current = f"{period.year}-{period.month}"
        month_url = period.url
        year_url = reverse("wrapped_year", args=[period.year])
    else:
        choices = [(str(y), str(y)) for y in sorted({y for y, _m in months}, reverse=True)]
        current = str(period.year)
        year_url = reverse("wrapped_year", args=[period.year if period.kind == wrapped_page.YEAR else latest_year])
        if period.kind == wrapped_page.YEAR and (period.year, latest_month) in months and period.year == latest_year:
            month_url = reverse("wrapped_month", args=[latest_year, latest_month])
        elif period.kind == wrapped_page.YEAR:
            in_year = [m for y, m in months if y == period.year]
            month_url = reverse("wrapped_month", args=[period.year, in_year[0] if in_year else 12])
        else:
            month_url = reverse("wrapped_month", args=[latest_year, latest_month])
    household = wrapped_page.household(profile, period, today) if data["has_plays"] else None
    if current not in {value for value, _label in choices} and period.kind != wrapped_page.ALL:
        choices = sorted(choices + [(current, period.label)], reverse=True, key=lambda c: tuple(int(x) for x in c[0].split("-")))
    return render(
        request,
        "tracker/wrapped_page.html",
        {
            "profile": profile,
            "period": period,
            "closed": period.closed(today),
            "data": data,
            "household": household,
            "story": story.cards(profile, period, data, household),
            "choices": choices,
            "current": current,
            "tab_urls": {"month": month_url, "year": year_url, "all": reverse("wrapped_all_time")},
            "share": _share_context(request, profile, period, today) if data["has_plays"] else {},
            "open_share": "fmt" in request.GET,
            "saved": service.saved_reports(profile),
        },
    )


@login_required
def wrapped_all_time(request):
    """Everything you've ever watched, on one page - not tied to a period."""
    return _wrapped_page(request, wrapped_page.Period(wrapped_page.ALL))


@login_required
def wrapped_year(request, year):
    if not 1900 <= year <= 9999:
        raise Http404
    return _wrapped_page(request, wrapped_page.Period(wrapped_page.YEAR, year))


@login_required
def wrapped_month(request, year, month):
    if not 1 <= month <= 12 or not 1900 <= year <= 9999:
        raise Http404
    return _wrapped_page(request, wrapped_page.Period(wrapped_page.MONTH, year, month))


@login_required
def wrapped_review(request, year):
    """Year in Review is part of the year's page since 0.219.0; old links
    and saved recaps land there."""
    _profile_or_404(request)
    return redirect("wrapped_year", year=year)


def _frame(request, period):
    """The share picture's HTML on its own, for the Share popup's live
    preview - the same template the PNG is a screenshot of, with the images
    loading from their own addresses instead of being inlined."""
    profile = _profile_or_404(request)
    fmt, hidden = picture.parse_options(request.GET)
    response = HttpResponse(picture.render_preview(profile, period, fmt, hidden))
    response["X-Frame-Options"] = "SAMEORIGIN"
    return response


@login_required
def wrapped_year_frame(request, year):
    if not 1900 <= year <= 9999:
        raise Http404
    return _frame(request, wrapped_page.Period(wrapped_page.YEAR, year))


@login_required
def wrapped_month_frame(request, year, month):
    if not 1 <= month <= 12 or not 1900 <= year <= 9999:
        raise Http404
    return _frame(request, wrapped_page.Period(wrapped_page.MONTH, year, month))


@login_required
def wrapped_all_time_frame(request):
    return _frame(request, wrapped_page.Period(wrapped_page.ALL))


@login_required
@require_POST
def wrapped_create(request):
    """"Create image": renders the PNG for the period on the page. Not sent
    anywhere - delivery (Discord, notification) is for the scheduled runs."""
    profile = _profile_or_404(request)
    kind = request.POST.get("kind")
    if kind not in Kind.values:
        raise Http404
    try:
        year = 0 if kind == Kind.ALL_TIME else int(request.POST.get("year", ""))
        month = int(request.POST["month"]) if kind == Kind.MONTHLY else None
    except (ValueError, KeyError):
        raise Http404
    if month is not None and not 1 <= month <= 12:
        raise Http404
    if kind == Kind.YEAR_IN_REVIEW:
        fmt, hidden = service.parse_options(request.POST)
    else:
        fmt, hidden = picture.parse_options(request.POST)
    report = service.generate(profile, kind, year, month, deliver=False, fmt=fmt, hidden=hidden)
    if "application/json" in request.headers.get("Accept", ""):
        # The page's Download / Copy buttons make the image in the background.
        if report.status == WrappedReport.Status.SUCCESS and report.token:
            return JsonResponse(
                {
                    "ok": True,
                    "url": reverse("wrapped_image", args=[report.token]),
                    "name": service.image_filename(report),
                }
            )
        message = (
            "Nothing watched in that period yet."
            if report.status == WrappedReport.Status.SKIPPED
            else "Couldn't create the image. Try again in a moment."
        )
        return JsonResponse({"ok": False, "message": message}, status=400)
    if report.status == WrappedReport.Status.FAILED or (
        report.status == WrappedReport.Status.SUCCESS and not report.token
    ):
        messages.error(request, "Couldn't create the image. Try again in a moment.")
    elif report.status == WrappedReport.Status.SKIPPED:
        messages.info(request, "Nothing watched in that period yet.")
    url = service.page_url(kind, year, month)
    if kind in (Kind.MONTHLY, Kind.YEARLY):
        # Back to the same format and options the image was made with.
        hide = ",".join(sorted(hidden if hidden is not None else picture.hidden_from_profile(profile)))
        url += f"?fmt={fmt}&hide={hide}"
    return redirect(url)


def wrapped_image(request, token):
    """The PNG at an unguessable URL - no login, so it can be posted to
    Discord or shared; the token is the access control."""
    if not _TOKEN_RE.match(token):
        raise Http404
    report = WrappedReport.objects.filter(token=token).first()
    if report is None:
        raise Http404
    # The token is already limited to URL-safe characters above; resolving the
    # real path and checking it stays inside the recaps folder is the second,
    # independent guard.
    base = os.path.realpath(str(wrapped_render.generated_dir()))
    path = os.path.realpath(os.path.join(base, f"{token}.png"))
    if not path.startswith(base + os.sep) or not os.path.isfile(path):
        raise Http404
    response = FileResponse(open(path, "rb"), content_type="image/png")
    response["Cache-Control"] = "private, max-age=31536000, immutable"
    response["Content-Disposition"] = f'inline; filename="{service.image_filename(report)}"'
    return response
