"""SPL-77: "See activity" for the live watching add-on (tracker/nuvio_addon.py).

record() notes one message after the add-on has done its work, so it never
slows down or breaks a watch: any error here is logged and swallowed.

- A run of the same message for the same movie or episode (Nuvio reports a
  pause many times) is one line with a count, moved to the newest time.
- Kept per person: the newest KEEP rows, none older than DAYS. Cleaned on
  every save, so nothing else has to run.
- Saved: the time, play/pause/stop, the title and episode as Spool names
  them, the position in percent, what Spool did, and whether it went on to
  WeTrakr. Never the private link, an IP address or the request."""

import logging
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)

KEEP = 100
DAYS = 7
ACTIONS = {"start": "Play", "pause": "Pause", "stop": "Stop"}


def label_for(title, episode, fallback=""):
    if title is None:
        return fallback[:300]
    if episode is None:
        return title.name[:300]
    return f"{title.name} S{episode.season}E{episode.episode}"[:300]


def record(profile, action, title=None, episode=None, percent=None, result="ignored", reason="", wetrakr=False,
           fallback_label=""):
    try:
        _record(profile, action, title, episode, percent, result, reason, wetrakr, fallback_label)
    except Exception:
        logger.exception("add-on activity could not be saved for profile %s", getattr(profile, "pk", None))


def _record(profile, action, title, episode, percent, result, reason, wetrakr, fallback_label):
    from .models import AddonActivity

    now = timezone.now()
    label = label_for(title, episode, fallback_label)
    percent = None if percent is None else round(max(0.0, min(100.0, percent)), 1)
    last = AddonActivity.objects.filter(profile=profile).order_by("-at", "-id").first()
    if (last is not None and last.action == action and last.label == label and last.result == result
            and last.reason == reason[:200]):
        last.at, last.percent, last.count = now, percent, last.count + 1
        last.wetrakr = last.wetrakr or wetrakr
        last.save(update_fields=["at", "percent", "count", "wetrakr"])
    else:
        AddonActivity.objects.create(
            profile=profile, first_at=now, at=now, action=action[:8], label=label, title=title, percent=percent,
            result=result, reason=reason[:200], wetrakr=wetrakr,
        )
    _clean(profile, now)


def _clean(profile, now):
    from .models import AddonActivity

    rows = AddonActivity.objects.filter(profile=profile)
    rows.filter(at__lt=now - timedelta(days=DAYS)).delete()
    old = list(rows.order_by("-at", "-id").values_list("id", flat=True)[KEEP:])
    if old:
        AddonActivity.objects.filter(id__in=old).delete()


def latest(profile):
    from .models import AddonActivity

    return list(AddonActivity.objects.filter(profile=profile).select_related("title").order_by("-at", "-id")[:KEEP])
