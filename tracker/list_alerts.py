"""Shared lists: "Maja added 5 titles to Movie night".

Called only from the views where a person adds a title by hand (add to list,
the Discover/preview list picker, a person's "Add unwatched to a list") - never
from imports, syncs, automatic additions, removals or an Undo, which is why
this is an explicit call and not a WatchListItem signal.

Who hears about it: the list's creator and its editors, never the person who
added it, and only while the list is shared. Several titles from the same
person on the same list within GROUP_WINDOW become one notification, rewritten
in place. Only its creation pushes (push.PUSH_ELIGIBLE_KINDS, created=True), so
one group gives at most one push.

Privacy: this is sent even when the adder keeps their activity private
(Profile.share_activity) - the list page itself already shows "Added by" next
to every title on a list with editors.
"""

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from .models import Notification, Profile
from .notifications import notify

GROUP_WINDOW = timedelta(minutes=30)
TITLE_IDS_KEPT = 200  # enough to count a big batch, small enough for one row


def _message(adder, watchlist, titles_count, first_name):
    if titles_count == 1:
        text = f'{adder.display_name} added "{first_name}" to {watchlist.name}'
        if len(text) <= 255:
            return text
        return f"{adder.display_name} added a title to {watchlist.name}"[:255]
    return f"{adder.display_name} added {titles_count} titles to {watchlist.name}"[:255]


def note_added(watchlist, adder, titles, now=None):
    """titles: the Title rows this person just put on watchlist (only the ones
    actually added, not ones already there). Returns how many notifications
    were created or updated."""
    titles = [t for t in titles if t is not None]
    if not titles or adder is None or not watchlist.is_shared:
        return 0
    now = now or timezone.now()
    recipient_ids = {watchlist.profile_id, *watchlist.editors.values_list("id", flat=True)}
    recipient_ids.discard(adder.id)
    if not recipient_ids:
        return 0
    link = reverse("list_detail", args=[watchlist.pk])
    touched = 0
    for profile in Profile.objects.filter(id__in=recipient_ids).select_related("user"):
        recent = (
            Notification.objects.filter(
                profile=profile,
                kind=Notification.Kind.LIST_ADDITIONS,
                data__list=watchlist.pk,
                data__by=adder.pk,
                created_at__gte=now - GROUP_WINDOW,
            )
            .order_by("-created_at")
            .first()
        )
        if recent is not None:
            ids = list(recent.data.get("titles") or [])
            count = int(recent.data.get("count") or len(ids))
            for title in titles:
                if title.pk not in ids:
                    ids.append(title.pk)
                    count += 1
            recent.data = {**recent.data, "titles": ids[-TITLE_IDS_KEPT:], "count": count}
            recent.message = _message(adder, watchlist, count, titles[0].name)
            if count > 1:
                recent.title = None
            if recent.in_app:
                recent.read = False
            recent.save(update_fields=["data", "message", "title", "read"])
            touched += 1
            continue
        ids = []
        for title in titles:
            if title.pk not in ids:
                ids.append(title.pk)
        _note, made = notify(
            profile,
            Notification.Kind.LIST_ADDITIONS,
            title=titles[0] if len(ids) == 1 else None,
            message=_message(adder, watchlist, len(ids), titles[0].name),
            link=link,
            data={"list": watchlist.pk, "by": adder.pk, "titles": ids[-TITLE_IDS_KEPT:], "count": len(ids)},
        )
        touched += bool(made)
    return touched
