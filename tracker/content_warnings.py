"""Content warnings from DoesTheDogDie, asked for only when a person clicks.

The free plan gives the whole server 1,000 requests a month and 10 a
minute, so a request only ever happens because someone clicked "Show
warnings" or "Try again", opened the topic picker, or the owner pressed
"Test" on the key - plus renewing a saved copy (day 21 to 30) when a person
opens it again. Never from a page load, a tab, search, Discover, Home,
imports, syncs or a scheduled job, and never in a loop over a library.

- One shared copy per TMDB kind + id (models.ContentWarnings), for tracked
  titles, preview pages and the whole household.
- First click: find the item (by IMDb id, else TMDB id with the same type),
  then its details - 2 requests (3 when the IMDb search finds nothing).
  Later clicks: 0 while the copy is under 21 days old. Day 21 to 30: shown
  at once and renewed in the background with the saved item id (1).
  After 30 days the copy is gone (their terms) - never shown, and deleted by
  the daily cleanup, which itself sends nothing.
- "Not found" is remembered for 30 days too.
- Two clicks at once give one lookup: the pending row is created atomically
  and only its creator queues the task; a claim older than 2 minutes may be
  taken over.
- Every request is counted before it is sent, with an atomic update. New
  lookups stop at DOESTHEDOGDIE_MONTHLY_STOP (950); their own "remaining"
  header wins when it says there is less left. At most
  DOESTHEDOGDIE_PER_MINUTE (8) go out in any 60 seconds across all workers;
  more wait in the queue.
- The lookup runs in Celery (tasks.fetch_content_warnings), never in the web
  request. No automatic retry loops: Try again at most once a minute.
"""
import logging
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Greatest
from django.utils import timezone

from . import instance_config
from .integrations import doesthedogdie as dtdd
from .models import (
    ContentWarningRequest,
    ContentWarnings,
    ContentWarningTopicList,
    InstanceConfig,
    Title,
)

logger = logging.getLogger(__name__)

FRESH = timedelta(days=21)
KEEP = timedelta(days=30)
CLAIM = timedelta(minutes=2)
RETRY_GAP = timedelta(seconds=60)
MIN_ANSWERS = 5
YES_AT = 0.7
NO_AT = 0.3
TOPIC_LIST_PK = 1

Status = ContentWarnings.Status


def enabled():
    return instance_config.key_is_set("doesthedogdie")


# --- the request budget -----------------------------------------------------

def _config_pk():
    return InstanceConfig.load().pk


_BUDGET_FIELDS = ("dtdd_month", "dtdd_month_count", "dtdd_remaining_month", "dtdd_paused_until")


def _budget():
    """The budget straight from the database. InstanceConfig.load() is a
    copy cached for minutes, and these fields change with atomic updates."""
    row = InstanceConfig.objects.filter(pk=_config_pk()).values(*_BUDGET_FIELDS).first()
    return row or dict.fromkeys(_BUDGET_FIELDS) | {"dtdd_month_count": 0}


def _month_start(now):
    now = now.astimezone(dt_timezone.utc)
    return date(now.year, now.month, 1)


def _next_month_start(now):
    first = _month_start(now)
    year, month = (first.year + 1, 1) if first.month == 12 else (first.year, first.month + 1)
    return datetime(year, month, 1, tzinfo=dt_timezone.utc)


def _roll_month(now):
    """A new calendar month starts our count again (their header can still
    raise it, see record_headers). Conditional update: one worker wins."""
    InstanceConfig.objects.filter(pk=_config_pk()).exclude(dtdd_month=_month_start(now)).update(
        dtdd_month=_month_start(now), dtdd_month_count=0, dtdd_remaining_month=None
    )


def usage(now=None):
    """What the Settings card and the pages need: used this month, whether a
    new lookup may start, and until when it is paused."""
    now = now or timezone.now()
    _roll_month(now)
    budget = _budget()
    paused_until = budget["dtdd_paused_until"]
    paused = bool(paused_until and paused_until > now)
    return {
        "used": budget["dtdd_month_count"],
        "limit": settings.DOESTHEDOGDIE_MONTHLY_LIMIT,
        "stop_at": settings.DOESTHEDOGDIE_MONTHLY_STOP,
        "paused_until": paused_until if paused else None,
        "can_lookup": not paused and budget["dtdd_month_count"] < settings.DOESTHEDOGDIE_MONTHLY_STOP,
    }


def can_lookup(now=None):
    return usage(now)["can_lookup"]


class Wait(Exception):
    """No request may go out right now; queue again after `seconds`."""

    def __init__(self, seconds, from_429=False):
        super().__init__(seconds)
        self.seconds = max(1, int(seconds + 0.999))
        self.from_429 = from_429


class MonthUsedUp(Exception):
    pass


class Failed(Exception):
    pass


def reserve_request(now=None):
    """Takes one request from the budget, or raises Wait / MonthUsedUp.

    Minute: a sliding 60-second window over ContentWarningRequest rows. The
    row is written first and then counted, so two workers at once can both
    back off, but never both get through past the limit. Month: one
    conditional F() update (never read, add, save)."""
    now = now or timezone.now()
    _roll_month(now)
    paused_until = _budget()["dtdd_paused_until"]
    if paused_until and paused_until > now:
        raise MonthUsedUp()
    window = now - timedelta(seconds=60)
    ContentWarningRequest.objects.filter(sent_at__lt=now - timedelta(hours=1)).delete()
    mine = ContentWarningRequest.objects.create(sent_at=now)
    in_window = ContentWarningRequest.objects.filter(sent_at__gt=window, pk__lte=mine.pk)
    if in_window.count() > settings.DOESTHEDOGDIE_PER_MINUTE:
        mine.delete()
        oldest = in_window.order_by("sent_at").values_list("sent_at", flat=True).first() or now
        raise Wait((oldest + timedelta(seconds=60) - now).total_seconds() + 1)
    counted = InstanceConfig.objects.filter(
        pk=_config_pk(), dtdd_month_count__lt=settings.DOESTHEDOGDIE_MONTHLY_STOP
    ).update(dtdd_month_count=F("dtdd_month_count") + 1)
    if not counted:
        mine.delete()
        raise MonthUsedUp()


def record_headers(result):
    """Their X-RateLimit-Remaining-Month wins when it says less is left than
    we think. If it went up, their month restarted: our count starts again
    from their number."""
    remaining = result.remaining_month
    if remaining is None:
        return
    limit = result.limit_month or settings.DOESTHEDOGDIE_MONTHLY_LIMIT
    used = max(0, limit - remaining)
    pk = _config_pk()
    previous = _budget()["dtdd_remaining_month"]
    if previous is not None and remaining > previous + settings.DOESTHEDOGDIE_PER_MINUTE:
        InstanceConfig.objects.filter(pk=pk, dtdd_remaining_month=previous).update(
            dtdd_month_count=used, dtdd_remaining_month=remaining, dtdd_paused_until=None
        )
        return
    InstanceConfig.objects.filter(pk=pk).update(
        dtdd_month_count=Greatest(F("dtdd_month_count"), Value(used)), dtdd_remaining_month=remaining
    )


def _pause_for_month(result, now):
    until = now + timedelta(seconds=result.retry_after) if result.retry_after else _next_month_start(now)
    InstanceConfig.objects.filter(pk=_config_pk()).update(dtdd_paused_until=until)


def send(fn, *args, now=None):
    """One counted request. Raises Wait, MonthUsedUp or Failed; a 404 comes
    back as status not_found for the caller to read."""
    now = now or timezone.now()
    reserve_request(now)
    result = fn(*args)
    record_headers(result)
    if result.status == "month_used_up":
        _pause_for_month(result, now)
        raise MonthUsedUp()
    if result.status == "rate_limited":
        raise Wait(result.retry_after or 60, from_429=True)
    if result.status in ("ok", "not_found"):
        return result
    if result.status == "unauthorized":
        # One code for a refused key, whatever their error text says:
        # Settings shows "Key not working" from it.
        raise Failed("unauthorized")
    raise Failed(result.error or result.status)


# --- the saved copies -------------------------------------------------------

def _age(row, now):
    return now - row.fetched_at if row and row.fetched_at else None


def is_usable(row, now=None):
    """A saved answer (ok or not found) that is 30 days old at most."""
    now = now or timezone.now()
    age = _age(row, now)
    return bool(row and row.status in (Status.OK, Status.NOT_FOUND) and age is not None and age <= KEEP)


def saved_copy(kind, tmdb_id, now=None):
    """The copy a page may show without asking anyone, or None."""
    row = ContentWarnings.objects.filter(tmdb_kind=kind, tmdb_id=tmdb_id).first()
    return row if is_usable(row, now) else None


def _queue_lookup(kind, tmdb_id, renew=False):
    from . import tasks

    transaction.on_commit(lambda: tasks.fetch_content_warnings.delay(kind, tmdb_id, renew))


def _claim_renewal(row, now):
    """Only one renewal at a time (or after a 2-minute-old claim)."""
    if not can_lookup(now):
        return False
    claimed = ContentWarnings.objects.filter(pk=row.pk).filter(
        Q(renewing_since__isnull=True) | Q(renewing_since__lt=now - CLAIM)
    ).update(renewing_since=now)
    if claimed:
        _queue_lookup(row.tmdb_kind, row.tmdb_id, renew=True)
    return bool(claimed)


def _take_over(row, now):
    taken = ContentWarnings.objects.filter(pk=row.pk, status=Status.PENDING).filter(
        Q(pending_since__isnull=True) | Q(pending_since__lt=now - CLAIM)
    ).update(pending_since=now, last_attempt_at=now)
    if taken:
        _queue_lookup(row.tmdb_kind, row.tmdb_id)
    return bool(taken)


def click(kind, tmdb_id, now=None):
    """"Show warnings": returns (row or None, state). state is "ok",
    "not_found", "waiting", "error" or "month". Sends nothing itself; at
    most one task is queued, and only when needed."""
    now = now or timezone.now()
    row = ContentWarnings.objects.filter(tmdb_kind=kind, tmdb_id=tmdb_id).first()
    if row and row.fetched_at and _age(row, now) > KEEP:
        ContentWarnings.objects.filter(pk=row.pk, fetched_at=row.fetched_at).delete()
        row = None
    if row and is_usable(row, now):
        if row.status == Status.OK and _age(row, now) > FRESH:
            _claim_renewal(row, now)
        return row, row.status
    if row and row.status == Status.PENDING:
        _take_over(row, now)
        return row, "waiting"
    if row and row.status == Status.ERROR:
        return try_again(kind, tmdb_id, now)
    if not can_lookup(now):
        return None, "month"
    try:
        with transaction.atomic():
            row = ContentWarnings.objects.create(
                tmdb_kind=kind, tmdb_id=tmdb_id, status=Status.PENDING, pending_since=now, last_attempt_at=now
            )
    except IntegrityError:
        # Someone else clicked first: theirs is the one lookup.
        return ContentWarnings.objects.filter(tmdb_kind=kind, tmdb_id=tmdb_id).first(), "waiting"
    _queue_lookup(kind, tmdb_id)
    return row, "waiting"


def try_again(kind, tmdb_id, now=None):
    """"Try again": at most one new try per title per minute; a lookup that
    is still running (claim under 2 minutes) isn't started twice."""
    now = now or timezone.now()
    row = ContentWarnings.objects.filter(tmdb_kind=kind, tmdb_id=tmdb_id).first()
    if row is None or row.status != Status.ERROR:
        if row is not None and row.status == Status.PENDING:
            _take_over(row, now)
            return row, "waiting"
        return click(kind, tmdb_id, now)
    if row.error_code == "monthly" and not can_lookup(now):
        return row, "month"
    if row.last_attempt_at and now - row.last_attempt_at < RETRY_GAP:
        return row, "error"
    if not can_lookup(now):
        return row, "month"
    restarted = ContentWarnings.objects.filter(
        pk=row.pk, status=Status.ERROR, last_attempt_at=row.last_attempt_at
    ).update(status=Status.PENDING, pending_since=now, last_attempt_at=now, error_code="")
    if restarted:
        _queue_lookup(kind, tmdb_id)
    row.refresh_from_db()
    return row, "waiting" if row.status == Status.PENDING else row.status


def state_of(row, now=None):
    """What polling shows: reads the row only, never starts anything."""
    now = now or timezone.now()
    if row is None:
        return "gone"
    if is_usable(row, now):
        return row.status
    if row.status == Status.PENDING:
        return "waiting"
    if row.status == Status.ERROR:
        return "month" if row.error_code == "monthly" else "error"
    return "gone"


# --- the lookup itself (runs in Celery) -------------------------------------

def _imdb_id(kind, tmdb_id):
    """From what Spool already has, else from TMDB (not this quota). Never
    from the request: the copy is shared by the whole server."""
    from .integrations import tmdb

    for title in Title.objects.filter(external_ids__tmdb=str(tmdb_id)).only("external_ids", "media_type"):
        ids = title.external_ids or {}
        if (ids.get("tmdb_kind") or tmdb.media_type_for(title)) == kind and ids.get("imdb"):
            return ids["imdb"]
    found = tmdb.get_external_ids(kind, tmdb_id) or {}
    return found.get("imdb_id") or None


def _finish(row, **fields):
    for name, value in fields.items():
        setattr(row, name, value)
    row.save(update_fields=list(fields))


def run_lookup(kind, tmdb_id, renew=False, now=None):
    """Called by tasks.fetch_content_warnings. Raises Wait for the task to
    queue itself again; everything else ends in a saved state."""
    now = now or timezone.now()
    row = ContentWarnings.objects.filter(tmdb_kind=kind, tmdb_id=tmdb_id).first()
    if row is None or not enabled():
        return
    if renew and (row.status != Status.OK or not row.dtdd_item_id):
        _finish(row, renewing_since=None)
        return
    if not renew and row.status != Status.PENDING:
        return
    try:
        if not row.dtdd_item_id:
            item = None
            imdb_id = _imdb_id(kind, tmdb_id)
            if imdb_id:
                found = send(dtdd.search_by_imdb, imdb_id, now=now)
                item = dtdd.pick_match(found.data, kind, imdb_id=imdb_id) if found.status == "ok" else None
            if item is None:
                found = send(dtdd.search_by_tmdb, tmdb_id, now=now)
                item = dtdd.pick_match(found.data, kind, tmdb_id=tmdb_id) if found.status == "ok" else None
            if item is None:
                _finish(row, status=Status.NOT_FOUND, topics=[], fetched_at=timezone.now(), pending_since=None,
                        error_code="")
                return
            _finish(row, dtdd_item_id=int(item["id"]))
        details = send(dtdd.get_item, row.dtdd_item_id, now=now)
        if details.status == "not_found":
            if renew:
                _finish(row, renewing_since=None)
            else:
                _finish(row, status=Status.NOT_FOUND, topics=[], dtdd_item_id=None, fetched_at=timezone.now(),
                        pending_since=None, error_code="")
            return
        _finish(row, status=Status.OK, topics=dtdd.slim_topics(details.data), fetched_at=timezone.now(),
                pending_since=None, renewing_since=None, error_code="")
        topics_after_lookup(now)
    except MonthUsedUp:
        if renew:
            _finish(row, renewing_since=None)
        else:
            _finish(row, status=Status.ERROR, error_code="monthly", pending_since=None)
    except Failed as exc:
        logger.warning("DoesTheDogDie lookup for %s/%s failed (%s)", kind, tmdb_id, exc)
        if renew:
            _finish(row, renewing_since=None)  # the old copy stays until day 30
        else:
            _finish(row, status=Status.ERROR, error_code=str(exc)[:40], pending_since=None)


def give_up_after_429(kind, tmdb_id, renew):
    """A second minute-limit answer for the same lookup: stop, no loop."""
    row = ContentWarnings.objects.filter(tmdb_kind=kind, tmdb_id=tmdb_id).first()
    if row is None:
        return
    if renew:
        _finish(row, renewing_since=None)
    elif row.status == Status.PENDING:
        _finish(row, status=Status.ERROR, error_code="rate_limit_exceeded", pending_since=None)


# --- the topic list -----------------------------------------------------------

def topic_list(now=None):
    row = ContentWarningTopicList.objects.filter(pk=TOPIC_LIST_PK).first()
    return row if is_usable(row, now) and row.status == Status.OK else None


def _queue_topics(renew=False):
    from . import tasks

    transaction.on_commit(lambda: tasks.fetch_content_warning_topics.delay(renew))


def open_topics(now=None):
    """Opening the topic picker: (row or None, state). Fetches the list the
    first time, renews it when opened after 21 days, at most one try a
    minute after an error."""
    now = now or timezone.now()
    row = ContentWarningTopicList.objects.filter(pk=TOPIC_LIST_PK).first()
    if row and row.fetched_at and _age(row, now) > KEEP:
        row.delete()
        row = None
    if row and row.status == Status.OK and is_usable(row, now):
        if _age(row, now) > FRESH and can_lookup(now):
            claimed = ContentWarningTopicList.objects.filter(pk=row.pk).filter(
                Q(renewing_since__isnull=True) | Q(renewing_since__lt=now - CLAIM)
            ).update(renewing_since=now)
            if claimed:
                _queue_topics(renew=True)
        return row, "ok"
    if row and row.status == Status.PENDING:
        taken = ContentWarningTopicList.objects.filter(pk=row.pk, status=Status.PENDING).filter(
            Q(pending_since__isnull=True) | Q(pending_since__lt=now - CLAIM)
        ).update(pending_since=now, last_attempt_at=now)
        if taken:
            _queue_topics()
        return row, "waiting"
    if row and row.status == Status.ERROR:
        if row.last_attempt_at and now - row.last_attempt_at < RETRY_GAP:
            return row, "error"
        if not can_lookup(now):
            return row, "month"
        restarted = ContentWarningTopicList.objects.filter(
            pk=row.pk, status=Status.ERROR, last_attempt_at=row.last_attempt_at
        ).update(status=Status.PENDING, pending_since=now, last_attempt_at=now, error_code="")
        if restarted:
            _queue_topics()
        return row, "waiting"
    if not can_lookup(now):
        return None, "month"
    try:
        with transaction.atomic():
            row = ContentWarningTopicList.objects.create(
                pk=TOPIC_LIST_PK, status=Status.PENDING, pending_since=now, last_attempt_at=now
            )
    except IntegrityError:
        return ContentWarningTopicList.objects.filter(pk=TOPIC_LIST_PK).first(), "waiting"
    _queue_topics()
    return row, "waiting"


def _sentence_case(name):
    name = (name or "").strip()
    return name[:1].upper() + name[1:]


def run_topics(renew=False, now=None):
    """tasks.fetch_content_warning_topics: 3 requests (topics, categories,
    super-categories - the mockup groups topics by the broad groups)."""
    now = now or timezone.now()
    row = ContentWarningTopicList.objects.filter(pk=TOPIC_LIST_PK).first()
    if row is None or not enabled():
        return
    if not renew and row.status != Status.PENDING:
        return
    try:
        topics = send(dtdd.get_topics, now=now).data or []
        categories = send(dtdd.get_topic_categories, now=now).data or []
        supers = send(dtdd.get_topic_supercategories, now=now).data or []
    except (MonthUsedUp, Failed) as exc:
        if renew:
            _finish(row, renewing_since=None)
        else:
            _finish(row, status=Status.ERROR, pending_since=None,
                    error_code="monthly" if isinstance(exc, MonthUsedUp) else str(exc)[:40])
        return
    super_names = {s.get("id"): (s.get("shortName") or s.get("name") or "") for s in supers if isinstance(s, dict)}
    category_group = {
        c.get("id"): super_names.get(c.get("topicSuperCategoryId")) or c.get("name") or ""
        for c in categories if isinstance(c, dict)
    }
    slim, groups = [], []
    for topic in topics:
        if not isinstance(topic, dict) or topic.get("id") is None:
            continue
        group = _sentence_case(category_group.get(topic.get("topicCategoryId")) or "Other")
        if group not in groups:
            groups.append(group)
        slim.append({"id": int(topic["id"]), "name": _sentence_case(topic.get("name")), "group": group})
    _finish(row, status=Status.OK, topics=slim, groups=groups, fetched_at=timezone.now(), pending_since=None,
            renewing_since=None, error_code="")


TOPIC_LIST_REQUESTS = 3


def topics_after_lookup(now=None):
    """After a lookup that found warnings: when the server has no usable
    topic list (the groups for the pills), get it in this same job - 3
    requests, about once a month for the whole server. Nobody waits for it:
    the warnings already show, without pills until it's there. Skipped when
    another job is already getting it, right after an error, or when the 3
    requests would go past this month's stop."""
    now = now or timezone.now()
    if topic_list(now) is not None:
        return False
    budget = usage(now)
    if not budget["can_lookup"] or budget["used"] + TOPIC_LIST_REQUESTS > budget["stop_at"]:
        return False
    row = ContentWarningTopicList.objects.filter(pk=TOPIC_LIST_PK).first()
    if row is None:
        try:
            with transaction.atomic():
                row = ContentWarningTopicList.objects.create(
                    pk=TOPIC_LIST_PK, status=Status.PENDING, pending_since=now, last_attempt_at=now
                )
        except IntegrityError:
            return False
    else:
        if row.status == Status.ERROR and row.last_attempt_at and now - row.last_attempt_at < RETRY_GAP:
            return False
        claimed = ContentWarningTopicList.objects.filter(pk=row.pk).filter(
            Q(pending_since__isnull=True) | Q(pending_since__lt=now - CLAIM)
        ).update(status=Status.PENDING, pending_since=now, last_attempt_at=now, error_code="")
        if not claimed:
            return False
    try:
        run_topics(now=now)
    except Wait:
        _finish(row, status=Status.ERROR, error_code="rate_limit_exceeded", pending_since=None)
    return True


# --- cleanup and the key --------------------------------------------------------

def cleanup(now=None):
    """Daily: deletes what is older than 30 days. Sends nothing. With no
    key any more (taken out of .env rather than cleared in Settings),
    everything saved from them goes, as with Clear."""
    if not enabled():
        forget_everything()
        return 0
    now = now or timezone.now()
    cutoff = now - KEEP
    stale_claim = now - timedelta(days=1)
    deleted, _ = ContentWarnings.objects.filter(
        Q(fetched_at__lt=cutoff)
        | Q(fetched_at__isnull=True, last_attempt_at__lt=stale_claim)
        | Q(fetched_at__isnull=True, last_attempt_at__isnull=True)
    ).delete()
    ContentWarningTopicList.objects.filter(
        Q(fetched_at__lt=cutoff) | Q(fetched_at__isnull=True, last_attempt_at__lt=stale_claim)
    ).delete()
    ContentWarningRequest.objects.filter(sent_at__lt=now - timedelta(hours=1)).delete()
    return deleted


def forget_everything():
    """The key was removed: every copy of their data goes. People's chosen
    topic ids are their own settings and stay."""
    ContentWarnings.objects.all().delete()
    ContentWarningTopicList.objects.all().delete()
    ContentWarningRequest.objects.all().delete()


# --- what a page shows ------------------------------------------------------------

def verdict(yes, no):
    answers = (yes or 0) + (no or 0)
    if answers < MIN_ANSWERS:
        return "too_few"
    share = yes / answers
    if share >= YES_AT:
        return "yes"
    if share <= NO_AT:
        return "no"
    return "mixed"


def profile_topics(profile):
    return {int(t) for t in (getattr(profile, "content_warning_topics", None) or []) if str(t).isdigit()}


def flagged_for(row, profile, now=None):
    """How many of this person's topics the saved copy says Yes to (0 requests)."""
    if not (row and is_usable(row, now) and row.status == Status.OK):
        return 0
    mine = profile_topics(profile)
    return sum(1 for t in row.topics if t.get("id") in mine and verdict(t.get("yes"), t.get("no")) == "yes")


def saved_label(row, now=None):
    now = now or timezone.now()
    days = (timezone.localdate(now) - timezone.localdate(row.fetched_at)).days if row and row.fetched_at else 0
    if days <= 0:
        return "Saved today."
    if days == 1:
        return "Saved yesterday."
    return f"Saved {days} days ago."


def look_again_on(row):
    return timezone.localdate(row.fetched_at + KEEP) if row and row.fetched_at else None


VERDICT_WORDS = {"yes": "Yes", "mixed": "Mixed", "no": "No", "too_few": "Too few answers"}


def tiles(row, profile, now=None):
    """The opened view as tiles (mockup 50). Everything the page needs for
    the pills, Show all, the folded groups and Find a topic is in here, so
    none of them asks anyone anything (0 requests).

    yours: the person's topics with a word (Yes, Mixed, No, Too few answers).
    yes: everyone else's Yes topics, most yes answers first.
    groups: (name, count) of the Yes topics per topic-picker group, biggest
    first, empty ones left out; [] while the saved topic list isn't there.
    mixed / said_no / too_few: the three folded buttons."""
    mine = profile_topics(profile)
    listing = topic_list(now)
    group_of = {t.get("id"): t.get("group") or "" for t in (listing.topics if listing else [])}
    rows = []
    for t in row.topics if row else []:
        yes, no = t.get("yes") or 0, t.get("no") or 0
        answers = yes + no
        verdict_ = verdict(yes, no)
        rows.append({
            "id": t.get("id"),
            "name": _sentence_case(t.get("name")),
            "verdict": verdict_,
            "word": VERDICT_WORDS[verdict_],
            "yes": yes,
            "answers": answers,
            "percent": round(100 * yes / answers) if answers else 0,
            "group": group_of.get(t.get("id"), ""),
        })
    by_yes = lambda r: (-r["yes"], -r["answers"], r["name"].lower())
    yours = sorted((r for r in rows if r["id"] in mine), key=by_yes)
    others = [r for r in rows if r["id"] not in mine]
    yes = sorted((r for r in others if r["verdict"] == "yes"), key=by_yes)
    counts = {}
    for r in yes:
        if r["group"]:
            counts[r["group"]] = counts.get(r["group"], 0) + 1
    return {
        "yours": yours,
        "yours_flagged": sum(1 for r in yours if r["verdict"] == "yes"),
        "has_topics": bool(mine),
        "yes": yes,
        "groups": sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower())) if listing else [],
        "mixed": sorted((r for r in others if r["verdict"] == "mixed"), key=by_yes),
        "said_no": sorted((r for r in others if r["verdict"] == "no"), key=by_yes),
        "too_few": sorted((r for r in others if r["verdict"] == "too_few"), key=by_yes),
        "limit": TILE_LIMIT,
        "phone_limit": TILE_LIMIT_PHONE,
    }


# How many tiles a group shows before "Show all N": 12 on desktop, 6 on a
# phone (the phone cut is CSS, see .cw-tile.is-past-phone in app.css).
TILE_LIMIT = 12
TILE_LIMIT_PHONE = 6


def grouped(row, profile):
    """Your topics, then Yes and Mixed by number of yes answers, then the two
    closed groups. Each topic: name, verdict, yes, answers, percent."""
    mine = profile_topics(profile)
    rows = []
    for t in row.topics if row else []:
        yes, no = t.get("yes") or 0, t.get("no") or 0
        answers = yes + no
        rows.append({
            "id": t.get("id"),
            "name": _sentence_case(t.get("name")),
            "verdict": verdict(yes, no),
            "yes": yes,
            "answers": answers,
            "percent": round(100 * yes / answers) if answers else 0,
        })
    by_yes = lambda r: (-r["yes"], r["name"].lower())
    yours = sorted((r for r in rows if r["id"] in mine), key=by_yes)
    others = [r for r in rows if r["id"] not in mine]
    return {
        "yours": yours,
        "yours_flagged": sum(1 for r in yours if r["verdict"] == "yes"),
        "also": sorted((r for r in others if r["verdict"] in ("yes", "mixed")), key=by_yes),
        "said_no": sorted((r for r in others if r["verdict"] == "no"), key=lambda r: r["name"].lower()),
        "too_few": sorted((r for r in others if r["verdict"] == "too_few"), key=lambda r: r["name"].lower()),
        "has_topics": bool(mine),
    }
