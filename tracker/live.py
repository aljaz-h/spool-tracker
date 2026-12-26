"""0.211.0: one way for every action to tell the page that something changed.

An action answers with its own element as before, plus the event

    HX-Trigger: {"spool:changed": {"title": <pk or null>, "kinds": ["watch", ...]}}

and the cookie spool_rev (milliseconds, the time of the change). static/js/live.js
listens for the event: every block on the page marked data-live="<kinds>" (and,
if it says so, data-live-title="<pk>") refreshes itself, from data-live-url or
from a fresh copy of the page. The cookie lets a page that comes back from the
browser's memory (Back) see that something changed while it was away.

Kinds: "watch" (plays, progress, drop/resume), "rating", "list", "notif".

Saved once: a click sends X-Spool-Key (static/js/actions.js), and "Try again" sends the same
key. A key already used by a successful answer is not run again: the answer then only says
that something changed, so the page shows what was saved the first time.
"""

import functools
import json
import time

from django.core.cache import cache
from django.http import HttpResponse

REV_COOKIE = "spool_rev"
EVENT = "spool:changed"
KEY_HEADER = "X-Spool-Key"
KEY_SECONDS = 10 * 60


def add_trigger(response, name, detail):
    """Adds one HX-Trigger event, keeping any the response already carries."""
    events = {}
    raw = response.get("HX-Trigger")
    if raw:
        try:
            parsed = json.loads(raw)
            events = parsed if isinstance(parsed, dict) else {str(parsed): None}
        except ValueError:
            events = {name_: None for name_ in raw.split(",") if name_.strip()}
    if name == EVENT and isinstance(events.get(EVENT), dict):
        # Two changes in one answer: one event naming both kinds.
        old = events[EVENT]
        kinds = list(dict.fromkeys([*old.get("kinds", []), *detail.get("kinds", [])]))
        title = old.get("title") if old.get("title") == detail.get("title") else None
        detail = {"title": title, "kinds": kinds}
    events[name] = detail
    response["HX-Trigger"] = json.dumps(events)
    return response


def changed(response, *, title=None, kinds=("watch",)):
    """Marks response as the answer to a change. title: a Title, its pk, or None (anything may have changed)."""
    if response is None or getattr(response, "status_code", 500) >= 400:
        return response
    pk = getattr(title, "pk", title)
    add_trigger(response, EVENT, {"title": int(pk) if pk is not None else None, "kinds": list(kinds)})
    response.set_cookie(REV_COOKIE, str(int(time.time() * 1000)), samesite="Lax", path="/")
    return response


def changes(*kinds, title_from="pk"):
    """View decorator: a successful answer becomes changed(response, title=..., kinds=kinds).

    title_from: the URL keyword holding the title's pk ("pk" for the title views), a callable
    (request, kwargs) -> pk, or None when the change isn't about one title."""

    def wrap(view):
        @functools.wraps(view)
        def inner(request, *args, **kwargs):
            if callable(title_from):
                title = title_from(request, kwargs)
            elif title_from:
                title = kwargs.get(title_from)
            else:
                title = None
            once = _once_key(request)
            if once and not _first_time(once):
                # The same click again (a double send, or Try again after an answer that got lost).
                return changed(HttpResponse(status=200, headers={"HX-Reswap": "none"}), title=title, kinds=kinds)
            try:
                response = view(request, *args, **kwargs)
            except Exception:
                if once:
                    _forget(once)
                raise
            if once and (response is None or response.status_code >= 400):
                _forget(once)  # nothing was saved: Try again must run it
            return changed(response, title=title, kinds=kinds)

        return inner

    return wrap


def _forget(once):
    try:
        cache.delete(once)
    except Exception:  # noqa: BLE001
        pass


def _first_time(once):
    try:
        return cache.add(once, 1, KEY_SECONDS)
    except Exception:  # noqa: BLE001 - no cache (Redis down): save as before, without the check
        return True


def _once_key(request):
    key = request.headers.get(KEY_HEADER, "")
    user = getattr(request, "user", None)
    if not key or request.method != "POST" or not getattr(user, "is_authenticated", False):
        return None
    if len(key) > 64 or not all(c.isalnum() or c == "-" for c in key):
        return None
    return f"spool:once:{user.pk}:{key}"


def title_from_post(request, kwargs):
    """For the list views: the title is a POST field there."""
    value = request.POST.get("title_id")
    return int(value) if value and value.isdigit() else None
