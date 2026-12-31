"""SPL-69: WeTrakr's community rating on title pages.

Off by default, per person ("Show WeTrakr's community rating" on the WeTrakr
card). For someone who turned it on, opening a title shows the score kept in
WeTrakrScore and, when there is none yet or it is a day old, starts one
background fetch (tasks.fetch_wetrakr_score). The page never waits for
WeTrakr: the score slot asks again for a short while and then gives up, so a
slow or down WeTrakr only means no score. Only titles someone opens are ever
fetched, never the whole library.

The score is ratings.wetrakr, the community score (0-10, with its votes), not
the plain rating field, which averages several sources. These are public
reads: they carry only the app key, so they spend the app's daily requests
and never a person's own. They stop a reserve below the app's pause point so
the syncs keep their room.
"""

from datetime import timedelta

import requests
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from . import instance_config
from .integrations import wetrakr
from .models import ExternalAccount, InstanceConfig, WeTrakrScore

# A score is asked for again a day after it came in.
REFRESH = timedelta(hours=24)
# A title WeTrakr does not have: asked again a week later.
NOT_FOUND_AGAIN = timedelta(days=7)
# After a failure (slow, down, out of requests): not before this.
RETRY_AFTER_FAIL = timedelta(minutes=30)
# A fetch that started this long ago and never finished may be started again.
CLAIM = timedelta(minutes=2)
# How long an open page keeps asking for a first score.
WAIT = timedelta(seconds=45)
# Score reads stop this many requests before the app's pause point.
APP_RESERVE = 100

_OFF = {"wetrakr_score": None, "wetrakr_score_pending": False, "wetrakr_score_on": False}


class _Failed(Exception):
    pass


def enabled_for(profile):
    """True when this person turned the score on and WeTrakr is set up: the
    server has an app key and the person is connected."""
    if profile is None or not instance_config.key_is_set("wetrakr"):
        return False
    return (
        ExternalAccount.objects.filter(
            profile=profile, provider=ExternalAccount.Provider.WETRAKR, wetrakr_show_score=True,
        )
        .exclude(encrypted_access_token="")
        .exists()
    )


def _lookup_ids(title):
    ext = title.external_ids or {}
    wid = str(ext.get("wetrakr") or "")
    tmdb_id = str(ext.get("tmdb") or "")
    imdb_id = str(ext.get("imdb") or "")
    return (
        wid if wid.isdigit() else "",
        tmdb_id if tmdb_id.isdigit() else "",
        imdb_id if imdb_id.startswith("tt") else "",
    )


def context(title, profile, start=None):
    """The score slot's context for a title page. start(title_pk) begins the
    background fetch; without it (the slot asking again) nothing is fetched."""
    if title is None or title.pk is None or not enabled_for(profile) or not any(_lookup_ids(title)):
        return dict(_OFF)
    now = timezone.now()
    row, _ = WeTrakrScore.objects.get_or_create(title=title)
    if start is not None and (row.next_try_at is None or row.next_try_at <= now):
        # One fetch at a time, however many people open the page.
        claimed = (
            WeTrakrScore.objects.filter(pk=row.pk)
            .filter(Q(queued_at__isnull=True) | Q(queued_at__lte=now - CLAIM))
            .filter(Q(next_try_at__isnull=True) | Q(next_try_at__lte=now))
            .update(queued_at=now, failed=False)
        )
        if claimed:
            row.queued_at, row.failed = now, False
            start(title.pk)
    return shown(row, now)


def shown(row, now=None):
    now = now or timezone.now()
    score = row if row.rating is not None and row.votes > 0 else None
    pending = (
        score is None and row.checked_at is None and not row.failed
        and row.queued_at is not None and row.queued_at > now - WAIT
    )
    return {"wetrakr_score": score, "wetrakr_score_pending": pending, "wetrakr_score_on": True}


def slot_context(title, profile):
    """For the slot asking again: never starts a fetch."""
    if not enabled_for(profile):
        return dict(_OFF)
    row = WeTrakrScore.objects.filter(title=title).first()
    if row is None:
        return dict(_OFF)
    return shown(row)


def _media_type(title):
    from .wetrakr_push import _title_is_movie

    return "movie" if _title_is_movie(title) else "show"


def _look_up(row, request):
    """(wetrakr id, type, rating, votes), or None when WeTrakr has no such
    title. Raises _Failed on anything else."""
    title = row.title
    kind = _media_type(title)
    wid, tmdb_id, imdb_id = _lookup_ids(title)
    if row.wetrakr_id and row.wetrakr_type == kind:
        wid = row.wetrakr_id
    media = None
    if not wid:
        for source, value in (("tmdb", tmdb_id), ("imdb", imdb_id)):
            if not value:
                continue
            # Only TMDB reuses an id between a movie and a show.
            status, data = request(f"/media/external/{source}/{value}", {"type": kind} if source == "tmdb" else None)
            if status == 404:
                continue
            if status != 200 or not isinstance(data, dict):
                raise _Failed(status)
            if data.get("type") not in (None, kind) or not str(data.get("id") or "").isdigit():
                continue
            media, wid = data, str(data["id"])
            break
        if not wid:
            return None
    score = wetrakr.community_score(media) if media is not None else None
    if score is None:
        status, data = request(f"/{kind}s/{wid}")
        if status == 404:
            return None
        if status != 200 or not isinstance(data, dict):
            raise _Failed(status)
        # /movies/{id} answers with a show for a show id: check the type.
        if data.get("type") not in (None, kind):
            return None
        score = wetrakr.community_score(data) or (None, 0)
    return wid, kind, score[0], score[1]


def fetch(title_id):
    """The background half: asks WeTrakr for one title's community score and
    keeps it. A failure keeps any older score and tries again later."""
    from .tasks import _roll_wetrakr_app_quota

    row = WeTrakrScore.objects.select_related("title").filter(title_id=title_id).first()
    if row is None:
        return
    now = timezone.now()
    client_id, _ = instance_config.get_wetrakr_credentials()
    cfg = InstanceConfig.load()

    def count():
        _roll_wetrakr_app_quota(cfg)
        cfg.wetrakr_app_quota_count += 1
        cfg.save(update_fields=["wetrakr_app_quota_date", "wetrakr_app_quota_count"])

    def request(path, params=None):
        _roll_wetrakr_app_quota(cfg)
        if cfg.wetrakr_app_quota_count >= settings.WETRAKR_APP_QUOTA_PAUSE_AT - APP_RESERVE:
            raise _Failed("app budget")
        status, data = wetrakr.get_catalog(client_id, path, params, on_request=count)
        if status == 429 and isinstance(data, dict) and data.get("error") == "APP_QUOTA_EXCEEDED":
            # The app key's day is spent: every WeTrakr job waits for the next.
            cfg.wetrakr_app_quota_count = max(cfg.wetrakr_app_quota_count, settings.WETRAKR_APP_QUOTA_PAUSE_AT)
            cfg.save(update_fields=["wetrakr_app_quota_date", "wetrakr_app_quota_count"])
        return status, data

    try:
        if not client_id:
            raise _Failed("no app key")
        found = _look_up(row, request)
    except (_Failed, requests.RequestException):
        WeTrakrScore.objects.filter(pk=row.pk).update(failed=True, next_try_at=now + RETRY_AFTER_FAIL, queued_at=None)
        return
    if found is None:
        WeTrakrScore.objects.filter(pk=row.pk).update(
            rating=None, votes=0, checked_at=now, failed=False, next_try_at=now + NOT_FOUND_AGAIN, queued_at=None,
        )
        return
    wid, kind, rating, votes = found
    WeTrakrScore.objects.filter(pk=row.pk).update(
        wetrakr_id=wid, wetrakr_type=kind, rating=rating, votes=votes if rating is not None else 0,
        checked_at=now, failed=False, next_try_at=now + REFRESH, queued_at=None,
    )
