"""Sending watch history from Spool to Nuvio (SPL-56).

Nuvio keeps one "watched" item per movie and per episode. Spool compares
its own history with the Nuvio profile's items and sends only the movies
and episodes Nuvio doesn't have yet, each with its real (latest) watch
date. Nothing in Nuvio is ever deleted or changed: Spool only adds, and
only what is missing (integrations/nuvio.py refuses any other write).

- A watch that came from Nuvio is never sent back (it was there, and
  sending it again would undo a removal made in Nuvio).
- Every sent watch gets a PushRecord, and every send compares with Nuvio
  again first, so sending twice adds nothing twice.
- A title Spool can't name to Nuvio (no IMDb or TMDB id) is listed, not
  guessed.
- Nothing is sent until the person confirms the preview.
"""

import hashlib
import hmac
import logging
import time
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db import transaction

from .integrations import nuvio

logger = logging.getLogger(__name__)

PROVIDER = "nuvio"
BATCH = 200  # items per sync_push_watched_items call
SAMPLE = 8
# A preview keeps what it read from Nuvio this long (0.220.1), so opening it
# twice in a row doesn't read everything again. A send always reads afresh.
READ_KEPT_SECONDS = 5 * 60


def _read_key(connection, kind):
    return f"nuvio:read:{kind}:{connection.pk}:{identity(connection)}"


def cached_read(connection, kind, fetch):
    """What a preview read from Nuvio (kind "watched" or "library"), kept
    for READ_KEPT_SECONDS per connection and sign-in. fetch(token) reads it;
    a kept read needs no sign-in refresh either."""
    from django.core.cache import cache

    key = _read_key(connection, kind)
    try:
        kept = cache.get(key)
    except Exception:  # no cache: just read
        kept = None
    if kept is not None:
        return kept
    from . import nuvio_jobs

    # A preview read takes its turn like any Nuvio job (0.220.1).
    with nuvio_jobs.job(connection) as free:
        if not free:
            raise nuvio_jobs.NuvioBusy()
        items = fetch(open_session(connection))
    try:
        cache.set(key, items, READ_KEPT_SECONDS)
    except Exception:
        pass
    return items


def forget_reads(connection):
    """After a send, what a preview kept no longer matches Nuvio."""
    from django.core.cache import cache

    try:
        cache.delete_many([_read_key(connection, "watched"), _read_key(connection, "library")])
    except Exception:
        pass


def client_id(connection):
    """Nuvio's apps name themselves on every write (p_origin_client_id). Spool
    sends a stable id of its own per connection, so its writes are told apart
    from the apps'. Derived, not stored: no migration, nothing secret in it."""
    digest = hmac.new(settings.SECRET_KEY.encode(), f"nuvio-client:{connection.pk}".encode(), hashlib.sha256).hexdigest()
    return f"spool-{digest[:32]}"


class NuvioConnectionChanged(Exception):
    """The Nuvio sign-in, profile or go-ahead changed while a run was on its
    way: nothing is read or sent with the old go-ahead."""

    def __init__(self):
        super().__init__(
            "The Nuvio sign-in or its send settings changed during this run, so nothing was sent. "
            "Review the send again if it asks you to; otherwise the next run carries on."
        )


def identity(connection):
    """Which Nuvio account and profile a connection points at, as a short
    fingerprint: a preview carries it, and its confirmation (and the send it
    starts) only goes ahead for the same one."""
    import hashlib

    raw = f"{(connection.email or '').strip().lower()}|{connection.nuvio_profile_id}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# 0.221.0: one sign-in per run. The parts of one scheduled run (read, send
# history, send Watchlist) share the connection object, and with it the
# access token the first part got, while it is this young. Nuvio's tokens
# last an hour (expires_in); a run that takes longer signs in again.
SESSION_REUSE_SECONDS = 20 * 60


def open_session(connection, sending=None):
    """An access token. Nuvio replaces the refresh token on every use, so
    the new one is saved at once - under a row lock, so a send and a sync
    running together can't both spend the same token and strand the
    connection.

    Under that same lock it checks that the connection still points at the
    Nuvio account and profile the caller loaded (a new sign-in meanwhile
    would otherwise lend its token to the old run), and for a send
    (sending="history" or "watchlist") that its go-ahead is unchanged.
    Raises NuvioConnectionChanged otherwise, before anything is sent.

    Those checks run every time; only the refresh itself is skipped when
    this same connection object (one run, never shared between jobs or
    requests) got a token for the same sign-in less than
    SESSION_REUSE_SECONDS ago (0.221.0: fewer requests to Nuvio)."""
    from .models import NuvioConnection

    with transaction.atomic():
        locked = NuvioConnection.objects.select_for_update().get(pk=connection.pk)
        changed = identity(locked) != identity(connection)
        if sending == "history":
            changed = changed or locked.push_confirmed_at != connection.push_confirmed_at
        elif sending == "watchlist":
            changed = changed or not locked.send_watchlist or locked.watchlist_confirmed_at != connection.watchlist_confirmed_at
        if changed:
            raise NuvioConnectionChanged()
        kept = getattr(connection, "_nuvio_session", None)
        if (kept and kept["identity"] == identity(locked)
                and kept["refresh"] == locked.encrypted_refresh_token
                and time.monotonic() < kept["until"]):
            return kept["access_token"]
        session = nuvio.refresh_access_token(locked.get_refresh_token())
        locked.set_refresh_token(session["refresh_token"])
        locked.save(update_fields=["encrypted_refresh_token"])
    connection.encrypted_refresh_token = locked.encrypted_refresh_token
    lasts = session.get("expires_in") if isinstance(session.get("expires_in"), (int, float)) else 0
    connection._nuvio_session = {
        "access_token": session["access_token"],
        "identity": identity(locked),
        # Another job that refreshed meanwhile rotated the token: sign in
        # again rather than trust one that may be revoked.
        "refresh": locked.encrypted_refresh_token,
        "until": time.monotonic() + min(SESSION_REUSE_SECONDS, max(0, lasts - 10 * 60)),
    }
    return session["access_token"]


def forget_sent(profile):
    """What Spool sent to Nuvio is remembered per Spool profile, not per Nuvio
    account: when the connection goes away or points at another Nuvio
    account or profile, that memory no longer describes where sends go, so
    it is cleared (Spool's own bookkeeping only - no watch or list is
    touched). The live watching add-on link (SPL-62) goes too, so an old
    link can't start working again with the next connection."""
    from .models import NuvioAddonLink, PushedItem, PushRecord

    PushRecord.objects.filter(profile=profile, provider=PROVIDER).delete()
    PushedItem.objects.filter(profile=profile, provider=PROVIDER).delete()
    NuvioAddonLink.objects.filter(profile=profile).delete()


def nuvio_ids(title):
    """The ids Nuvio may know a title by, best first: its IMDb id (what
    Nuvio's catalogs mostly use), then "tmdb:<id>"."""
    external = title.external_ids or {}
    ids = []
    imdb = str(external.get("imdb") or "")
    if imdb.startswith("tt"):
        ids.append(imdb)
    tmdb_id = str(external.get("tmdb") or "")
    if tmdb_id.isdigit():
        ids.append(f"tmdb:{tmdb_id}")
    return ids


def remote_keys(items):
    """{(id, season, episode)} for a Nuvio profile's watched items; a movie
    is (id, None, None). An episode id written as "tt..:1:2" counts as its
    show's id with that season and episode."""
    keys = set()
    for item in items:
        content_id = str(item.get("content_id") or "").strip()
        if not content_id:
            continue
        parts = content_id.split(":")
        season, episode = item.get("season"), item.get("episode")
        if content_id.startswith("tt") and len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            content_id = parts[0]
            season = int(parts[1]) if season is None else season
            episode = int(parts[2]) if episode is None else episode
        if item.get("content_type") == "movie" or (season is None and episode is None):
            keys.add((content_id, None, None))
        if season is not None and episode is not None:
            keys.add((content_id, int(season), int(episode)))
    return keys


def _ms(moment):
    return int(moment.astimezone(dt_timezone.utc).timestamp() * 1000)


class Plan:
    def __init__(self):
        self.items = []  # what would be sent: (payload, watch event)
        self.already = 0  # movies/episodes Nuvio has already
        self.already_events = []  # those: remembered on a send (0.220.1)
        self.from_nuvio = 0  # came from Nuvio: never sent back
        self.sent_before = 0  # sent by Spool before
        self.unmatched = {}  # title id -> name: no id Nuvio could know
        self.unfinished = set()  # shows with episodes to send that aren't finished in Spool

    @property
    def movies(self):
        return sum(1 for payload, _event in self.items if payload["content_type"] == "movie")

    @property
    def episodes(self):
        return len(self.items) - self.movies

    @property
    def shows(self):
        return len({event.title_id for payload, event in self.items if payload["content_type"] == "series"})

    def preview(self):
        return {
            "movies": self.movies, "episodes": self.episodes, "shows": self.shows, "to_send": len(self.items),
            "already": self.already, "from_nuvio": self.from_nuvio, "sent_before": self.sent_before,
            "unmatched": sorted(self.unmatched.items(), key=lambda kv: kv[1].lower()),
            "unfinished": len(self.unfinished),
            "samples": [_label(event) for _payload, event in self.items[:SAMPLE]],
        }


def _label(event):
    if event.episode_id:
        return f"{event.title.name} S{event.episode.season}E{event.episode.episode}"
    return event.title.name


def build_plan(profile, remote_items):
    """What a send would do, given the Nuvio profile's watched items."""
    from .models import PushRecord, WatchEvent, WatchProgress

    plan = Plan()
    remote = remote_keys(remote_items)
    sent = set(
        PushRecord.objects.filter(profile=profile, provider=PROVIDER, status=PushRecord.Status.SENT)
        .values_list("watch_event__title_id", "watch_event__episode_id")
    )
    # One item per movie or episode: the latest watch. A key with any watch
    # that came from Nuvio is Nuvio's own and is left alone.
    latest, from_nuvio = {}, set()
    events = (
        WatchEvent.objects.filter(profile=profile)
        .select_related("title", "episode")
        .order_by("title_id", "episode_id", "-watched_at", "-id")
    )
    for event in events.iterator(chunk_size=2000):
        key = (event.title_id, event.episode_id)
        if event.source == WatchEvent.Source.NUVIO:
            from_nuvio.add(key)
        latest.setdefault(key, event)
    finished = set(
        WatchProgress.objects.filter(profile=profile, status=WatchProgress.Status.COMPLETED).values_list("title_id", flat=True)
    )
    for key, event in latest.items():
        if key in from_nuvio:
            plan.from_nuvio += 1
            continue
        if key in sent:
            plan.sent_before += 1
            continue
        ids = nuvio_ids(event.title)
        if not ids:
            plan.unmatched[event.title_id] = event.title.name
            continue
        episode = event.episode
        season_episode = (episode.season, episode.episode) if episode else (None, None)
        if any((i, *season_episode) in remote for i in ids):
            plan.already += 1
            plan.already_events.append(event)
            continue
        payload = {
            "content_id": ids[0],
            "content_type": "series" if episode else "movie",
            "title": event.title.name,
            "season": season_episode[0],
            "episode": season_episode[1],
            "watched_at": _ms(event.watched_at),
        }
        plan.items.append((payload, event))
        if episode and event.title_id not in finished:
            plan.unfinished.add(event.title_id)
    plan.items.sort(key=lambda pe: pe[0]["watched_at"])
    return plan


def preview(connection):
    """The preview: reads Nuvio (or uses what the last preview read, for a
    few minutes), sends nothing."""
    # No pause between pages here: a preview runs while someone waits, and
    # is read once for a few minutes.
    remote = cached_read(
        connection, "watched", lambda token: nuvio.fetch_watched_items(token, connection.nuvio_profile_id, gentle=False)
    )
    return build_plan(connection.profile, remote).preview()


def send(connection):
    """Sends what is missing. Compares with Nuvio again first, so a second
    send (or one after a partial failure) only carries what is still
    missing. Returns (sent count, labels)."""
    from .models import PushRecord

    token = open_session(connection, sending="history")
    remote = nuvio.fetch_watched_items(token, connection.nuvio_profile_id)
    plan = build_plan(connection.profile, remote)
    origin = client_id(connection)
    forget_reads(connection)
    # What Nuvio has already (also what an earlier send delivered even though
    # its answer couldn't be read) is remembered as sent first, so a break or
    # a failure later in this send doesn't lose it; nothing goes twice.
    for event in plan.already_events:
        PushRecord.objects.update_or_create(
            provider=PROVIDER, watch_event=event,
            defaults={"profile": connection.profile, "status": PushRecord.Status.SENT, "detail": "already in Nuvio"},
        )
    sent, labels = 0, []
    for start in range(0, len(plan.items), BATCH):
        batch = plan.items[start:start + BATCH]
        if start:
            nuvio.pause()
        nuvio.push_watched_items(token, connection.nuvio_profile_id, [payload for payload, _e in batch], origin)
        # Recorded only once Nuvio took the batch: a failed batch stays
        # unsent and goes out next time.
        for _payload, event in batch:
            PushRecord.objects.update_or_create(
                provider=PROVIDER, watch_event=event,
                defaults={"profile": connection.profile, "status": PushRecord.Status.SENT, "detail": ""},
            )
            labels.append(_label(event))
        sent += len(batch)
    return sent, labels
