"""The header shown on someone else's Stats, History and Badges (0.208.2,
mockup 45): their avatar and name, what they watched last, when they joined,
a "Viewing" menu of the people whose page the viewer may open there, and a
way back to the viewer's own page. The viewer's own pages never get it.

Only profiles that share their activity are offered (for Badges also only
those that show their badges): the same checks the pages themselves make, so
the menu never names a page that would 404."""

from django.urls import reverse
from django.utils import timezone

from . import badges, sittings
from .models import Profile, WatchEvent

PAGES = {
    "stats": ("stats", "member_stats", "Back to my stats"),
    "history": ("history", "member_history", "Back to my history"),
    "badges": ("badges", None, "Back to my badges"),
}


def possessive(name):
    """ "Maja" -> "Maja’s", "James" -> "James’"."""
    name = name or ""
    return f"{name}’" if name[-1:].lower() == "s" else f"{name}’s"


def _url(page, profile, viewer, query):
    own, member, _ = PAGES[page]
    if page == "badges":
        url = reverse(own) + ("" if profile.pk == viewer.pk else f"?profile={profile.pk}")
        return url
    url = reverse(own) if profile.pk == viewer.pk else reverse(member, args=[profile.pk])
    return f"{url}?{query}" if query else url


def header(request, page, viewer, target):
    """Context for partials/viewing_header.html, or None on the viewer's own page."""
    if viewer is None or target is None or viewer.pk == target.pk:
        return None
    others = Profile.objects.filter(share_activity=True).exclude(pk=viewer.pk).order_by("display_name")
    if page == "badges":
        others = [p for p in others if badges.visible_to(viewer, p)]
    # The period (and the other filters) carry over when switching person;
    # the section is the URL's #hash, kept by the menu's own click handler.
    query = request.GET.copy()
    query.pop("profile", None)
    query.pop("page", None)
    query = query.urlencode()
    # Badges can be opened for someone private ("keeps their badges
    # private"): what they watched stays out of the page then.
    last = target.share_activity and (
        WatchEvent.objects.filter(profile=target)
        .select_related("title")
        .only("watched_at", "title__name", "title__id")
        .order_by("-watched_at")
        .first()
    )
    return {
        "profile": target,
        "page": page,
        "title": f"{possessive(target.display_name)} {page}",
        "last_title": last.title if last else None,
        "last_ago": sittings.ago_text(timezone.now() - last.watched_at) if last else None,
        "options": [
            {"profile": p, "url": _url(page, p, viewer, query), "current": p.pk == target.pk}
            for p in [viewer, *others]
        ],
        "back_url": _url(page, viewer, viewer, query),
        "back_label": PAGES[page][2],
    }
