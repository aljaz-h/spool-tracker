"""Now streaming: "Dune: Part Two is now on Netflix".

One nightly job (tasks.check_streaming_availability). It looks at titles on
someone's default Watchlist whose owner picked streaming services in
Settings > Preferences (Profile.preferred_provider_ids, preferred_region) and
asks TMDB for the title's watch providers - one request per title, every
region in one answer. Each title is checked at most once every CHECK_EVERY;
each night takes about a third of them, oldest check first, with a pause
between requests and a cap, so a big watchlist never makes a burst.

Only a subscription offer ("flatrate") counts. Providers are compared by TMDB
id from the raw answer, grouped the way Discover's provider filter groups them
(tmdb.expand_provider_ids over the region's catalog), so a pick of "Paramount
Plus" also matches its Premium plan and its Apple TV channel.

Who hears about it, and when:
- a service they picked, in their region, that did not have the title at the
  last check and has it now;
- not when it had it within the last QUIET_RETURN days (left and came back);
- the title was on their Watchlist at the last check;
- a title or region checked for the first time is only recorded, so nothing
  floods in after the update, or when a title or a service is added later.
A failed request changes nothing (TMDB's failure answer has a list where a
real one has a dict of regions).
"""

import datetime
import logging
import math
import time
from datetime import timedelta

from django.utils import timezone

from .integrations import tmdb
from .models import Notification, Profile, Title, TitleStreamingCheck, WatchListItem
from .notifications import notify

logger = logging.getLogger(__name__)

CHECK_EVERY = timedelta(days=3)
QUIET_RETURN = timedelta(days=30)
SEEN_KEPT = timedelta(days=60)
PAUSE_SECONDS = 0.5
NIGHTLY_CAP = 600


def _watchers():
    """{profile_id: profile} for everyone who picked at least one service."""
    return {p.id: p for p in Profile.objects.all() if p.preferred_provider_ids}


def _watchlist_rows(profile_ids):
    """{title_id: [(profile_id, added_at), ...]} from default Watchlists."""
    rows = {}
    items = WatchListItem.objects.filter(
        watchlist__is_watchlist=True, watchlist__profile_id__in=profile_ids
    ).values_list("title_id", "watchlist__profile_id", "added_at")
    for title_id, profile_id, added_at in items:
        rows.setdefault(title_id, []).append((profile_id, added_at))
    return rows


def due_titles(title_ids, now):
    """The titles to check tonight: not checked in CHECK_EVERY, oldest first,
    about a third of all of them (so each comes round every three nights)."""
    if not title_ids:
        return []
    per_night = min(NIGHTLY_CAP, max(1, math.ceil(len(title_ids) / 3)))
    checked = dict(TitleStreamingCheck.objects.filter(title_id__in=title_ids).values_list("title_id", "checked_at"))
    fresh_after = now - CHECK_EVERY
    due = [tid for tid in title_ids if not checked.get(tid) or checked[tid] <= fresh_after]
    due.sort(key=lambda tid: (checked.get(tid) is not None, checked.get(tid) or now, tid))
    return due[:per_night]


def flatrate_ids(answer, region):
    region_data = (answer.get("results") or {}).get(region) or {}
    ids = []
    for provider in region_data.get("flatrate") or []:
        provider_id = provider.get("provider_id")
        if isinstance(provider_id, int) and provider_id not in ids:
            ids.append(provider_id)
    return ids


def _groups(profile, catalog):
    """[(service name, {ids})] for the profile's picks, grouped like Discover."""
    by_member = {}
    for entry in catalog or []:
        for member in tmdb.provider_ids_of(entry):
            by_member[member] = entry
    groups, seen_names = [], set()
    for picked in profile.preferred_provider_ids or []:
        entry = by_member.get(picked)
        name = entry["name"] if entry else None
        ids = set(tmdb.expand_provider_ids([picked], catalog))
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        groups.append((name, ids))
    return groups


def check_title(title, watchers, rows, now, catalogs, stats):
    """Checks one title. Returns how many notifications were made."""
    tmdb_id = (title.external_ids or {}).get("tmdb")
    if not tmdb_id:
        return 0
    media_type = tmdb.media_type_for(title)
    stats["title_requests"] += 1
    answer = tmdb._list_request(f"{media_type}/{tmdb_id}/watch/providers")
    if not isinstance((answer or {}).get("results"), dict):
        stats["failed"] += 1
        return 0  # a failed request changes nothing

    state, _ = TitleStreamingCheck.objects.get_or_create(title=title)
    previous_check = state.checked_at
    regions = dict(state.regions or {})
    today = timezone.localdate(now)
    made = 0
    needed = {watchers[pid].preferred_region or "US" for pid, _added in rows if pid in watchers}
    for region in sorted(needed):
        now_ids = flatrate_ids(answer, region)
        old = regions.get(region)
        if old is not None and previous_check is not None:
            before = set(old.get("now") or [])
            seen = old.get("seen") or {}
            key = (media_type, region)
            if key not in catalogs:
                stats["catalog_requests"] += 1
                catalogs[key] = tmdb.watch_provider_catalog(media_type, region)
            for profile_id, added_at in rows:
                profile = watchers.get(profile_id)
                if profile is None or (profile.preferred_region or "US") != region:
                    continue
                if added_at > previous_check:
                    continue  # put on the Watchlist after the last check: record only
                for name, ids in _groups(profile, catalogs[key]):
                    if not ids & set(now_ids) or ids & before:
                        continue
                    recently = [seen.get(str(i)) for i in ids if seen.get(str(i))]
                    if any(today - _date(d) <= QUIET_RETURN for d in recently if _date(d)):
                        continue
                    already = Notification.objects.filter(
                        profile=profile, kind=Notification.Kind.NOW_STREAMING, title=title,
                        data__provider=name, created_at__gte=now - QUIET_RETURN,
                    ).exists()
                    if already:
                        continue
                    _note, created = notify(
                        profile, Notification.Kind.NOW_STREAMING, title=title,
                        message=f"{title.name} is now on {name}"[:255], data={"provider": name},
                    )
                    made += bool(created)
        seen = dict((old or {}).get("seen") or {})
        for provider_id in now_ids:
            seen[str(provider_id)] = today.isoformat()
        seen = {k: v for k, v in seen.items() if _date(v) and today - _date(v) <= SEEN_KEPT}
        regions[region] = {"now": now_ids, "seen": seen}
    state.regions = regions
    state.checked_at = now
    state.save(update_fields=["regions", "checked_at"])
    return made


def _date(raw):
    try:
        return datetime.date.fromisoformat(str(raw)[:10])
    except (TypeError, ValueError):
        return None


def run(now=None, sleep=time.sleep, labels_out=None):
    """The nightly job. Returns (notifications made, stats)."""
    now = now or timezone.now()
    stats = {"titles": 0, "title_requests": 0, "catalog_requests": 0, "failed": 0}
    watchers = _watchers()
    if not watchers:
        return 0, stats
    rows = _watchlist_rows(list(watchers))
    due = due_titles(sorted(rows), now)
    titles = Title.objects.in_bulk(due)
    catalogs = {}
    made = 0
    for index, title_id in enumerate(due):
        title = titles.get(title_id)
        if title is None:
            continue
        if index:
            sleep(PAUSE_SECONDS)
        stats["titles"] += 1
        try:
            count = check_title(title, watchers, rows[title_id], now, catalogs, stats)
        except Exception:
            logger.warning("streaming_alerts: check failed for title=%s", title_id, exc_info=True)
            continue
        made += count
        if count and labels_out is not None:
            labels_out.append(title.name)
    return made, stats
