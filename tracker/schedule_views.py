"""Calendar -> My schedule: the pane, its settings form, the Tonight card
and the slot buttons. The logic lives in tracker/planner.py; these views
only parse requests and hand it the profile."""

import copy
import datetime
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.timesince import timesince
from django.views.decorators.http import require_POST

from . import planner, selectors, watch_together
from .models import ApiToken, ExternalAccount, NuvioConnection, Profile, ScheduledSlot, SchedulePlan

DAY_CHOICES = {"1": 1, "3": 3, "7": 7}


def _profile(request):
    profile = Profile.objects.filter(user=request.user).first()
    if profile is None:
        raise Http404
    return profile


def _time_format_str(profile):
    return "H:i" if profile.time_format == Profile.TimeFormat.H24 else "g:i A"


def _sync_sources(profile):
    """The "Watch sync" card: where watches arrive from and how recently."""
    rows = []
    now = timezone.now()
    for account in ExternalAccount.objects.filter(profile=profile, provider__in=planner.SYNC_PROVIDERS, sync_direction__in=("pull", "both")):
        rows.append(
            {
                "name": account.get_provider_display(),
                "detail": f"synced {timesince(account.last_synced_at, now)} ago" if account.last_synced_at else "not synced yet",
                "live": account.last_synced_at is not None,
            }
        )
    nuvio = NuvioConnection.objects.filter(profile=profile, sync_direction__in=("pull", "both")).first()
    if nuvio:
        rows.append(
            {
                "name": "Nuvio",
                "detail": f"{timesince(nuvio.last_synced_at, now)} ago" if nuvio.last_synced_at else "not synced yet",
                "live": nuvio.last_synced_at is not None,
            }
        )
    if ApiToken.objects.filter(profile=profile).exists():
        rows.append({"name": "Scrobble API", "detail": "live", "live": True})
    return rows


SAME_TIME_ERROR = "Start and end can't be the same time. For time past midnight, end earlier, like 22:00 to 01:00."
FORM_SESSION_KEY = "spool_schedule_form"


def _window_errors(post):
    """{"window" or "day_<n>": message} for each window posted with the same
    start and end. Such a form is not saved; it comes back with the message
    next to the field and what was typed still in it."""
    errors = {}
    pairs = [("window", "window_start", "window_end")] + [(f"day_{i}", f"day_start_{i}", f"day_end_{i}") for i in range(7)]
    for key, a, b in pairs:
        start, end = planner.parse_time(post.get(a)), planner.parse_time(post.get(b))
        if start and end and start == end:
            errors[key] = SAME_TIME_ERROR
    return errors


def typed_plan(profile, post):
    """An unsaved copy of the plan with the posted settings on it, to show a
    refused form again as it was typed."""
    plan = copy.copy(planner.get_plan(profile))
    _parse_settings(plan, post, profile, save=False)
    if post.get("from") == "settings":
        plan.enabled = post.get("enabled") == "1"
    return plan


def _weekday_row(plan, index, name, day_windows, errors=None):
    """One day of Settings > My schedule (mockup 33): whether it's planned and
    its times. A day without its own times shows the usual window."""
    own = day_windows.get(str(index)) or ["", ""]
    usual = (plan.window_start.strftime("%H:%M"), plan.window_end.strftime("%H:%M"))
    eff = (own[0] or usual[0], own[1] or usual[1])
    return {
        "index": index,
        "name": name,
        "free": index in (plan.free_days or []),
        "start": own[0],
        "end": own[1],
        "eff_start": eff[0],
        "eff_end": eff[1],
        "own_time": eff != usual,
        "error": (errors or {}).get(f"day_{index}", ""),
    }


def _settings_context(profile, plan, errors=None):
    day_windows = plan.day_windows or {}
    return {
        "plan": plan,
        "errors": errors or {},
        "mode_choices": SchedulePlan.Mode.choices,
        "list_choices": planner.list_choices(profile, plan),
        "media_choices": SchedulePlan.Media.choices,
        "order_choices": SchedulePlan.Order.choices,
        "focus_choices": planner.focus_choices(profile, plan),
        "weekday_rows": [_weekday_row(plan, index, name, day_windows, errors) for index, name in enumerate(planner.WEEKDAYS)],
    }


def _parse_start(raw, days, today):
    try:
        start = date.fromisoformat(raw)
    except (TypeError, ValueError):
        start = None
    if start is None:
        return today - timedelta(days=today.weekday()) if days == 7 else today
    return start


def _add_form_context(profile, plan, tz, now):
    """The manual plan's "Add to schedule" card."""
    titles = [
        {"id": item.title_id, "name": item.title.name, "kind": item.title.media_type}
        for item in planner.candidates(profile, plan, now)
    ]
    return {
        "titles": titles,
        "date": now.astimezone(tz).date(),
        "time": plan.window_start.strftime("%H:%M"),
    }


def _decorate_tonight(tonight):
    """What the Tonight block draws on top of the planner's own output: how many
    different titles are in it, and the thin bar of media-coloured segments
    (each planned slot's share of the free window, or of the planned time when
    there is no window)."""
    if not tonight:
        return tonight
    live = [s for s in tonight["slots"] if s["status"] != ScheduledSlot.Status.MOVED]
    minutes = [(s["kind"], int((s["end"] - s["start"]).total_seconds() // 60)) for s in live]
    window = tonight.get("window")
    span = planner.window_minutes(window) if window else 0
    total = max(span, sum(m for _kind, m in minutes), 1)
    tonight["titles"] = len({s["title"].pk for s in live})
    tonight["bar"] = [{"kind": kind, "pct": round(m / total * 100, 1)} for kind, m in minutes if m > 0]
    return tonight


def _summary(week, tonight, days, now_day):
    """The strip above the week grid: planned tonight, and this week's slots.
    (The finish line loads after the page, from the estimate view.)"""
    slots = [s for col in week["columns"] for s in col["slots"]]
    moved = sum(1 for s in slots if s["status"] == ScheduledSlot.Status.MOVED)
    if tonight and tonight["is_today"]:
        label = "Planned tonight"
    elif tonight and tonight["is_tomorrow"]:
        label = "Planned tomorrow"
    elif tonight:
        label = f"Planned {tonight['day']:%A}"
    else:
        label = "Planned tonight"
    return {
        "tonight": {
            "label": label,
            "planned": tonight["planned_label"] if tonight else "",
            "titles": tonight["titles"] if tonight else 0,
            "window": tonight["window"] if tonight else None,
        },
        "week": {
            "label": "This week" if days == 7 else "In view",
            "slots": len(slots),
            "on_track": len(slots) - moved,
            "moved": moved,
        },
    }


def _pane_context(request, profile, error="", form_plan=None, form_errors=None):
    days = DAY_CHOICES.get(request.GET.get("days") or request.POST.get("days") or "7", 7)
    now = timezone.now()
    tz = selectors.profile_zoneinfo(profile)
    today = now.astimezone(tz).date()
    plan = planner.ensure_plan(profile, now)
    start = _parse_start(request.GET.get("start") or request.POST.get("start"), days, today)
    step = timedelta(days=7 if days == 7 else 1)
    home = today - timedelta(days=today.weekday()) if days == 7 else today
    context = {
        "profile": profile,
        # A refused form shows what was typed (form_plan, unsaved) and why.
        "settings": _settings_context(profile, form_plan or plan, form_errors),
        "form_errors": form_errors or {},
        "plan": plan,
        "days": days,
        "day_options": [("7", "Week"), ("3", "3 days"), ("1", "Day")],
        "start": start,
        "prev_start": start - step,
        "next_start": start + step,
        "home_start": home,
        # The Week / 3 days / Day switch: a week opens on its Monday, the others on today (Q5).
        "week_start": today - timedelta(days=today.weekday()),
        "today": today,
        "is_home": start == home,
        "time_format_str": _time_format_str(profile),
        "sync_sources": _sync_sources(profile),
    }
    if plan.enabled:
        context["week"] = planner.week_context(profile, plan, start, days, now)
        context["tonight"] = _decorate_tonight(planner.tonight_context(profile, plan, now))
        context["summary"] = _summary(context["week"], context["tonight"], days, today)
        context["together_possible"] = Profile.objects.count() > 1
        # Tonight at home (mockup 08): the household's real schedule windows side by
        # side, only when someone besides the viewer shares a turned-on schedule.
        guide = planner.household_guide(profile, list(Profile.objects.order_by("pk"))) if context["together_possible"] else None
        context["guide"] = guide if guide and len(guide["rows"]) > 1 else None
        if plan.mode == SchedulePlan.Mode.MANUAL:
            context["add_form"] = _add_form_context(profile, plan, tz, now)
            context["add_error"] = error
    return context


@login_required
def schedule_pane(request):
    profile = _profile(request)
    return render(request, "tracker/partials/schedule_pane.html", _pane_context(request, profile))


def _parse_settings(plan, post, profile, save=True):
    """Writes the posted settings onto plan; unknown or malformed values
    keep what was there. With save=False nothing is written to the database
    and a window with the same start and end is kept as typed (to show the
    form again next to its message)."""
    if save:
        visible = {str(wl.id): wl for wl, _selected, _count in planner.list_choices(profile, plan)}
        chosen = [visible[i] for i in post.getlist("lists") if i in visible]
        plan.source_lists.set(chosen)
    if post.get("mode") in SchedulePlan.Mode.values:
        plan.mode = post["mode"]
    if post.get("media") in SchedulePlan.Media.values:
        plan.media = post["media"]
    if post.get("order") in SchedulePlan.Order.values:
        plan.order = post["order"]
    if "focus_title" in post:
        allowed = {str(t.pk): t for t in planner.focus_choices(profile, plan)}
        plan.focus_title = allowed.get(post.get("focus_title"))  # blank or unknown clears it
    plan.free_days = sorted({int(d) for d in post.getlist("free_days") if d in {str(i) for i in range(7)}})
    start, end = planner.parse_time(post.get("window_start")), planner.parse_time(post.get("window_end"))
    # An end before the start runs past midnight (22:00 to 01:00); the same
    # time twice is no window and keeps the old one.
    if planner.valid_window(start, end) or (not save and start and end):
        plan.window_start, plan.window_end = start, end
    overrides = {}
    for index in range(7):
        a, b = planner.parse_time(post.get(f"day_start_{index}")), planner.parse_time(post.get(f"day_end_{index}"))
        if (planner.valid_window(a, b) or (not save and a and b)) and (a, b) != (plan.window_start, plan.window_end):
            # A day on the usual window needs no times of its own.
            overrides[str(index)] = [a.strftime("%H:%M"), b.strftime("%H:%M")]
    plan.day_windows = overrides
    if save:
        plan.dirty = True
        plan.save()


@login_required
@require_POST
def schedule_save(request):
    """The settings form. From the sidebar it re-renders the pane with the
    replanned week; from the Settings tab it saves (including the on/off
    switch) and goes back there with a message."""
    profile = _profile(request)
    plan = planner.get_plan(profile)
    errors = _window_errors(request.POST)
    if errors:
        # Nothing is saved: the form comes back as typed, with the message.
        if request.POST.get("from") == "settings":
            request.session[FORM_SESSION_KEY] = {"post": {k: request.POST.getlist(k) for k in request.POST if k != "csrfmiddlewaretoken"}, "errors": errors}
            messages.error(request, "Not saved. Start and end can't be the same time.")
            return redirect(f"{reverse('settings')}?tab=schedule")
        return render(
            request, "tracker/partials/schedule_pane.html",
            _pane_context(request, profile, form_plan=typed_plan(profile, request.POST), form_errors=errors),
        )
    _parse_settings(plan, request.POST, profile)
    if request.POST.get("from") == "settings":
        plan.enabled = request.POST.get("enabled") == "1"
        plan.save(update_fields=["enabled"])
        planner.invalidate(profile)
        messages.success(request, "Schedule settings saved.")
        return redirect(f"{reverse('settings')}?tab=schedule")
    planner.invalidate(profile)
    return render(request, "tracker/partials/schedule_pane.html", _pane_context(request, profile))


@login_required
@require_POST
def schedule_toggle(request):
    """Turns My schedule on or off. The first-time setup form posts its
    lists, mode and free time along with it (setup=1)."""
    profile = _profile(request)
    plan = planner.get_plan(profile)
    if request.POST.get("setup"):
        errors = _window_errors(request.POST)
        if errors:
            # Not turned on: the setup form comes back as typed, with the message.
            return render(
                request, "tracker/partials/schedule_pane.html",
                _pane_context(request, profile, form_plan=typed_plan(profile, request.POST), form_errors=errors),
            )
        _parse_settings(plan, request.POST, profile)
    plan.enabled = request.POST.get("enabled") == "1"
    plan.dirty = True
    plan.save()
    planner.invalidate(profile)
    return render(request, "tracker/partials/schedule_pane.html", _pane_context(request, profile))


@login_required
@require_POST
def schedule_rebuild(request):
    profile = _profile(request)
    plan = planner.get_plan(profile)
    if plan.enabled:
        plan.dirty = True
        plan.save(update_fields=["dirty"])
    return render(request, "tracker/partials/schedule_pane.html", _pane_context(request, profile))


@login_required
@require_POST
def schedule_slot_action(request, pk, action):
    profile = _profile(request)
    if action not in ("watched", "skip"):
        raise Http404
    slot = get_object_or_404(
        ScheduledSlot.objects.select_related("title").prefetch_related("episodes"), pk=pk, profile=profile
    )
    if slot.status == ScheduledSlot.Status.PLANNED:
        if action == "watched":
            planner.mark_slot_watched(profile, slot)
        else:
            planner.skip_slot(profile, slot)
    if request.POST.get("target") == "tonight":
        return _tonight_response(request, profile)
    return render(request, "tracker/partials/schedule_pane.html", _pane_context(request, profile))


@login_required
@require_POST
def schedule_add(request):
    """Manual plans: one block added at a chosen day and time."""
    profile = _profile(request)
    plan = planner.get_plan(profile)
    error = ""
    if not plan.enabled or plan.mode != SchedulePlan.Mode.MANUAL:
        raise Http404
    tz = selectors.profile_zoneinfo(profile)
    try:
        title_id = int(request.POST.get("title", ""))
        day = date.fromisoformat(request.POST.get("date", ""))
        at = planner.parse_time(request.POST.get("time"))
        count = int(request.POST.get("count") or 1)
    except (TypeError, ValueError):
        title_id = day = at = count = None
    if not (title_id and day and at):
        error = "Choose a title, a day and a time."
    else:
        _slot, error = planner.add_manual_slot(
            profile, plan, title_id, datetime.datetime.combine(day, at, tzinfo=tz), count
        )
        error = error or ""
    return render(request, "tracker/partials/schedule_pane.html", _pane_context(request, profile, error))


def _tonight_response(request, profile):
    now = timezone.now()
    plan = planner.ensure_plan(profile, now)
    context = {
        "plan": plan,
        "tonight": _decorate_tonight(planner.tonight_context(profile, plan, now)) if plan.enabled else None,
        "together_possible": Profile.objects.count() > 1,
        "time_format_str": _time_format_str(profile),
        "target": "tonight",
    }
    return render(request, "tracker/partials/schedule_tonight.html", context)


@login_required
def schedule_together(request):
    """"Who's watching tonight?": titles that suit the people picked (?with=<id>,
    repeated), against the viewer's free evening. Nothing is saved."""
    profile = _profile(request)
    plan = planner.get_plan(profile)
    now = timezone.now()
    chosen = watch_together.parse_selection(profile, request.GET.getlist("with"))
    evening = watch_together.free_evening(profile, plan, now)
    free = evening["minutes"] if evening else None
    return render(
        request,
        "tracker/partials/schedule_together.html",
        {
            "viewer": profile,
            "profiles": watch_together.household(),
            "chosen_ids": {p.pk for p in chosen},
            "suggestions": watch_together.suggest(profile, chosen, now, free),
            "evening": evening,
            "free_label": planner._duration_label(free) if free is not None else "",
        },
    )


@login_required
def schedule_tonight(request):
    """The Dashboard's Tonight card."""
    return _tonight_response(request, _profile(request))


@login_required
def schedule_estimate(request):
    profile = _profile(request)
    plan = planner.get_plan(profile)
    context = {"plan": plan}
    if plan.enabled:
        context["estimate"] = planner.estimate(profile, plan)
        context["evening_hours"] = planner.evening_hours(plan)
    return render(request, "tracker/partials/schedule_estimate.html", context)
