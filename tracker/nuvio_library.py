"""Getting the Nuvio library into Spool (SPL-59, "Get library").

Each title saved in the Nuvio profile's library comes into Spool once:

- Plan to Watch (or no status, which Nuvio's apps treat as Plan to Watch)
  puts the title on the Spool Watchlist - unless Spool already has it
  started or watched, since Spool's own data wins.
- Watching, Completed, Dropped and On Hold (Nuvio's "hold") set the show's
  status in Spool, only where Spool has no status for it yet. A status set
  in Spool is never overwritten, and a status alone never creates watch
  history (Completed adds no plays).
- Movies only come in as Plan to Watch; a movie's other statuses say no
  more than its watch history, which comes from Nuvio's watched items.

A show whose Continue Watching entry came in during the same sync (so it
had no status in Spool before) takes the library's status, keeping its
episode and position; an older Watching row in Spool is left as it is.

NuvioConnection.library_seen remembers which (item, status) Spool has
already handled, so a title removed from the Watchlist in Spool isn't put
back by the next sync; a status changed later in Nuvio is looked at again
(and still never overwrites Spool's). Nothing is ever removed in Spool.
"""

import datetime
import re

from django.utils import timezone

PLAN_TO_WATCH = "plantowatch"
# Nuvio's status wire values -> Spool's WatchProgress statuses.
STATUSES = {"watching": "watching", "completed": "completed", "dropped": "dropped", "hold": "on_hold"}


def _year(item):
    match = re.match(r"\s*(\d{4})", str(item.get("release_info") or ""))
    return int(match.group(1)) if match else None


def _moment(item):
    for key in ("status_updated_at", "added_at"):
        value = item.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return datetime.datetime.fromtimestamp(value / 1000, tz=datetime.timezone.utc)
    return timezone.now()


def import_library(connection, items, labels_out=None, new_progress=frozenset()):
    """Adds what the library has that Spool doesn't. Returns how many
    titles were added to the Watchlist or given a status. new_progress: the
    titles whose WatchProgress row this same sync just made from Nuvio's
    Continue Watching - the library's status applies to those (their
    episode and position stay), since Spool had no status for them."""
    from .integrations.nuvio import _get_or_create_title
    from .models import MediaType, WatchEvent, WatchListItem, WatchProgress
    from .watchlists import ensure_watchlist

    profile = connection.profile
    seen = dict(connection.library_seen or {})
    added = 0
    watchlist = None
    for item in items:
        content_id = str(item.get("content_id") or "").strip()
        content_type = item.get("content_type")
        status = (item.get("status") or PLAN_TO_WATCH).strip().lower()
        # Keyed with the type: a TMDB id like tmdb:550 can be a movie and a show.
        seen_key = f"{'movie' if content_type == 'movie' else 'series'}:{content_id}"
        if not content_id or seen.get(seen_key) == status:
            continue
        if content_type == "movie":
            media_type = MediaType.MOVIE
        elif content_type in ("series", "tv", "show", "tvshow", "anime"):
            media_type = MediaType.TV
        else:
            continue
        if status != PLAN_TO_WATCH and status not in STATUSES:
            continue  # not one Spool knows; left for a later version to handle
        if media_type == MediaType.MOVIE and status != PLAN_TO_WATCH:
            seen[seen_key] = status
            continue
        title = _get_or_create_title(media_type, content_id, item.get("name") or "", _year(item))
        has_status = WatchProgress.objects.filter(profile=profile, title=title).exists()
        if status == PLAN_TO_WATCH:
            started = has_status or WatchEvent.objects.filter(profile=profile, title=title).exists()
            if not started:
                watchlist = watchlist or ensure_watchlist(profile)
                _item, created = WatchListItem.objects.get_or_create(watchlist=watchlist, title=title)
                if created:
                    added += 1
                    if labels_out is not None:
                        labels_out.append(f"{title.name} (Watchlist)")
        elif has_status and title.id in new_progress:
            if WatchProgress.objects.filter(profile=profile, title=title).exclude(status=STATUSES[status]).update(
                status=STATUSES[status], status_changed_at=timezone.now()
            ):
                added += 1
                if labels_out is not None:
                    labels_out.append(f"{title.name} ({WatchProgress.Status(STATUSES[status]).label})")
        elif not has_status:
            WatchProgress.objects.create(
                profile=profile, title=title, status=STATUSES[status], last_activity_at=_moment(item)
            )
            added += 1
            if labels_out is not None:
                labels_out.append(f"{title.name} ({WatchProgress.Status(STATUSES[status]).label})")
        seen[seen_key] = status
    connection.library_seen = seen
    connection.save(update_fields=["library_seen"])
    return added
