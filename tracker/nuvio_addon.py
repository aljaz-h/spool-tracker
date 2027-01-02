"""The optional Spool add-on for Nuvio (SPL-62): live watching.

Nuvio (1.2.0 and later) tells every installed, enabled add-on that declares
the "player" resource when playback starts, pauses and stops:

    GET {base}/player/{type}/{videoId}/action=start&currentTime={ms}&duration={ms}.json

where {base} is the add-on's manifest URL without "/manifest.json" - here
/nuvio-addon/<secret>. Nuvio ignores the answer. Written from that request
shape only; nothing of Nuvio's own code is in here.

- Each person has their own link (NuvioAddonLink). Only the secret's
  SHA-256 is looked up; a wrong or replaced link is refused (404).
- start/pause put the title on Continue watching at that point; a stop at
  STOP_WATCHED (90%) or later logs the watch, once: a watch of the same
  movie or episode within nuvio.ADDON_SAME_WATCH is the same one, whether
  it came from the add-on, the sync or Spool itself. Added watches are
  Nuvio's (source "nuvio"), so they are never sent back to Nuvio.
- Only while the person's Nuvio card reads from Nuvio (Import into Spool
  or Both ways); set to send only or to nothing, events are accepted and
  ignored. It only adds; nothing is ever removed.
- The link is a password: it is never logged (tracker.redact hides the
  part after /nuvio-addon/).
"""

import hashlib
import logging
import secrets
from urllib.parse import parse_qs

from django.utils import timezone

logger = logging.getLogger(__name__)

STOP_WATCHED = 0.9
ADDON_ID = "app.spool.nuvio-live"


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def make_link(profile):
    """A new secret for this person; the old one (if any) stops working."""
    from . import crypto
    from .models import NuvioAddonLink

    token = secrets.token_urlsafe(32)
    NuvioAddonLink.objects.update_or_create(
        profile=profile,
        defaults={"token_hash": _hash(token), "encrypted_token": crypto.encrypt(token), "last_used_at": None},
    )
    return token


def token_for(profile):
    """The person's current secret, or None."""
    from . import crypto, secret_keys
    from .models import NuvioAddonLink

    link = NuvioAddonLink.objects.filter(profile=profile).first()
    if link is None:
        return None
    return crypto.read(link.encrypted_token, lambda: secret_keys.label(link, "encrypted_token"))


def find(token):
    """The NuvioAddonLink for a secret from a URL, or None."""
    from .models import NuvioAddonLink

    if not token or len(token) > 100:
        return None
    return NuvioAddonLink.objects.select_related("profile").filter(token_hash=_hash(token)).first()


def manifest():
    return {
        "id": ADDON_ID,
        "version": "1.0.0",
        "name": "Spool",
        "description": "Tells your Spool what you play in Nuvio, as you play it.",
        "resources": ["player"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt", "tmdb:"],
        "catalogs": [],
    }


def parse_extra(extra):
    """'action=start&currentTime=1000&duration=2000' -> (action, position ms,
    duration ms), or None when it isn't one."""
    values = {k: v[-1] for k, v in parse_qs(extra or "", keep_blank_values=True).items()}
    action = values.get("action", "")
    if action not in ("start", "pause", "stop"):
        return None
    try:
        position = max(0, int(float(values.get("currentTime") or 0)))
        duration = max(0, int(float(values.get("duration") or 0)))
    except ValueError:
        return None
    return action, position, duration


def parse_video_id(media_type, video_id):
    """(content id of the movie or show, season, episode) for "tt1", "tmdb:5",
    "tt1:2:3" or "tmdb:5:2:3"; None when it isn't one of those."""
    parts = (video_id or "").strip().split(":")
    if parts[0] == "tmdb" and len(parts) >= 2 and parts[1].isdigit():
        content_id, rest = f"tmdb:{parts[1]}", parts[2:]
    elif parts[0].startswith("tt") and parts[0][2:].isdigit():
        content_id, rest = parts[0], parts[1:]
    else:
        return None
    if media_type == "movie":
        return (content_id, None, None) if not rest else None
    if len(rest) == 2 and rest[0].isdigit() and rest[1].isdigit():
        return content_id, int(rest[0]), int(rest[1])
    return None


def handle_player(link, media_type, video_id, extra):
    """One player event. Returns what was done: "ignored", "progress" or
    "watched" (or "already" when that watch was counted before)."""
    from . import sync_direction
    from .models import NuvioConnection

    from . import addon_activity

    profile = link.profile
    link.last_used_at = timezone.now()
    link.save(update_fields=["last_used_at"])
    event = parse_extra(extra)
    action = event[0] if event else (parse_qs(extra or "").get("action") or [""])[-1][:8]
    # SPL-77: what shows under "See activity" when Spool can't place it.
    fallback = f"{media_type}: {(video_id or '')[:60]}"
    connection = NuvioConnection.objects.filter(profile=profile).first()
    if connection is None or not sync_direction.allows_pull(connection):
        addon_activity.record(profile, action, result="ignored", fallback_label=fallback,
                              reason="The Nuvio card doesn't get watches from Nuvio")
        return "ignored"
    ids = parse_video_id(media_type, video_id) if media_type in ("movie", "series") else None
    if event is None or ids is None:
        reason = "Not a play, pause or stop message" if event is None else "Not a movie or episode id Spool can read"
        addon_activity.record(profile, action, result="ignored", reason=reason, fallback_label=fallback)
        return "ignored"
    action, position_ms, duration_ms = event
    percent = position_ms * 100 / duration_ms if duration_ms > 0 else None
    try:
        placed = _place(media_type, ids)
        if action == "stop" and duration_ms > 0 and position_ms >= duration_ms * STOP_WATCHED:
            result = _watched(profile, media_type, ids, placed)
        else:
            result = _progress(profile, media_type, ids, position_ms, duration_ms, placed)
    except Exception:
        addon_activity.record(profile, action, percent=percent, result="ignored", fallback_label=fallback,
                              reason="Spool couldn't recognise this title")
        raise
    passed_on = _tell_wetrakr(profile, media_type, ids, action, position_ms, duration_ms, result, placed)
    title, episode = placed
    addon_activity.record(profile, action, title, episode, percent, result, wetrakr=passed_on, fallback_label=fallback,
                          reason="" if title is None or title.external_ids.get("tmdb") else "Not matched to a known title yet")
    return result


def _tell_wetrakr(profile, media_type, ids, action, position_ms, duration_ms, result, placed=None):
    """SPL-67: the same event passed on to WeTrakr when the person switched
    that on (tracker/wetrakr_live.py). Needs the length to give a percent.
    Never fails the add-on's own answer. True when it was passed on."""
    from . import wetrakr_live

    try:
        if duration_ms <= 0 or wetrakr_live.account_for(profile) is None:
            return False
        from .models import WatchEvent

        title, episode = placed or _place(media_type, ids)
        watch = None
        if result == "watched":
            watch = WatchEvent.objects.filter(profile=profile, title=title, episode=episode).order_by("-id").first()
        wetrakr_live.note(profile, action, title, episode, position_ms * 100 / duration_ms, watch)
        return True
    except Exception:
        logger.exception("nuvio add-on: passing it on to WeTrakr failed")
        return False


def _place(media_type, ids):
    """(title, episode) in Spool for the ids, matched the way the Nuvio sync
    matches them."""
    from .integrations import nuvio
    from .models import Episode, MediaType

    content_id, season, number = ids
    title = nuvio._get_or_create_title(MediaType.MOVIE if media_type == "movie" else MediaType.TV, content_id)
    if media_type == "movie":
        return title, None
    from . import episode_matching

    season, number = episode_matching.resolve_episode_season(title, title.external_ids.get("tmdb"), season, number)
    episode, _ = Episode.objects.get_or_create(title=title, season=season, episode=number)
    return title, episode


def _progress(profile, media_type, ids, position_ms, duration_ms, placed=None):
    from .models import WatchProgress

    title, episode = placed or _place(media_type, ids)
    now = timezone.now()
    row, created = WatchProgress.objects.get_or_create(
        profile=profile, title=title,
        defaults={"current_episode": episode, "position_seconds": position_ms // 1000,
                  "duration_seconds": duration_ms // 1000 or None, "status": WatchProgress.Status.WATCHING,
                  "last_activity_at": now},
    )
    if not created:
        # A play happening now: also picks a show up from On hold or Dropped,
        # as playing it in Spool does.
        row.current_episode = episode
        row.position_seconds = position_ms // 1000
        row.duration_seconds = duration_ms // 1000 or row.duration_seconds
        row.status = WatchProgress.Status.WATCHING
        row.last_activity_at = now
        row.save()
    return "progress"


def _watched(profile, media_type, ids, placed=None):
    from . import completion
    from .integrations import nuvio
    from .models import WatchEvent, WatchProgress

    title, episode = placed or _place(media_type, ids)
    now = timezone.now()
    if WatchEvent.objects.filter(
        profile=profile, title=title, episode=episode,
        watched_at__gt=now - nuvio.ADDON_SAME_WATCH, watched_at__lt=now + nuvio.ADDON_SAME_WATCH,
    ).exists():
        return "already"
    content_id = ids[0]
    item = {"content_id": content_id, "content_type": media_type, "title": title.name,
            "season": episode.season if episode else None, "episode": episode.episode if episode else None,
            "watched_at": int(now.timestamp() * 1000)}
    # Through the same path as the sync (it finds this title again by its
    # Nuvio id), so everything that follows a Nuvio watch - rewatch flags,
    # completion, the Watchlist - follows this one too.
    nuvio.upsert_history_items(profile, [item])
    if episode is None:
        WatchProgress.objects.filter(profile=profile, title=title, status=WatchProgress.Status.WATCHING).update(
            status=WatchProgress.Status.COMPLETED, status_changed_at=timezone.now()
        )
    else:
        completion.sync_show_completion(profile, title, ensure_watching=True)
    return "watched"
