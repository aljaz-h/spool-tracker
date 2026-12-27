"""0.211.0: Undo for "Remove last watched".

Before a play is deleted, token_for(event) packs every field of it (and its push records, which
are deleted with it) into a signed token. The answer shows a toast with Undo; Undo posts the
token back to restore_play, which puts the same play back: same id when it is still free, same
date, rating and source. A token only works for the profile it was made for, and for a while.
"""

import json

from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction

from .models import PushRecord, WatchEvent

SALT = "spool.undo-play"
MAX_AGE = 30 * 60


def _fields(model, obj, skip=()):
    return {
        f.attname: f.value_to_string(obj) if f.get_internal_type() in ("DateTimeField", "DateField") else f.value_from_object(obj)
        for f in model._meta.concrete_fields
        if f.attname not in skip
    }


# 0.212.0: History's "Remove all" in a group panel brings back at most this many plays at once.
MAX_MANY = 100


def _pack(event):
    return {
        "event": _fields(WatchEvent, event),
        "pushes": [_fields(PushRecord, r, skip=("id", "watch_event_id", "updated_at")) for r in event.push_records.all()],
    }


def _sign(data):
    return signing.dumps(json.loads(json.dumps(data, cls=DjangoJSONEncoder)), salt=SALT, compress=True)


def token_for(event):
    return _sign(_pack(event))


def token_for_many(events):
    """One token for several plays (History's group panel, 0.212.0). None above MAX_MANY:
    that many plays don't fit a token that is safe to send back. Prefetch push_records."""
    events = list(events)
    if not events or len(events) > MAX_MANY:
        return None
    return _sign({"plays": [_pack(e) for e in events]})


class Refused(Exception):
    pass


def _load(token):
    try:
        return signing.loads(token, salt=SALT, max_age=MAX_AGE)
    except signing.BadSignature as exc:  # includes SignatureExpired
        raise Refused("bad") from exc


def restore(token, profile):
    """Puts the play back. Returns the WatchEvent; raises Refused for a bad, old or someone else's token."""
    data = _load(token)
    if "plays" in data:
        raise Refused("bad")
    return _restore_one(data, profile)


def restore_any(token, profile):
    """restore() for a token_for() or a token_for_many(): the plays back, all or none. Returns a list."""
    data = _load(token)
    plays = data.get("plays") if "plays" in data else [data]
    if not plays or len(plays) > MAX_MANY:
        raise Refused("bad")
    with transaction.atomic():
        return [_restore_one(p, profile) for p in plays]


def _restore_one(data, profile):
    fields = dict(data.get("event") or {})
    if profile is None or fields.get("profile_id") != profile.pk:
        raise Refused("not yours")
    values = {}
    for f in WatchEvent._meta.concrete_fields:
        if f.attname in fields:
            values[f.attname] = f.to_python(fields[f.attname])
    pk = values.pop("id", None)
    with transaction.atomic():
        if pk is not None and WatchEvent.objects.filter(pk=pk).exists():
            # Already back (Undo twice) or the id is taken: never a second copy of the same play.
            existing = WatchEvent.objects.filter(pk=pk, profile=profile).first()
            if existing is not None:
                return existing
            pk = None
        event = WatchEvent(pk=pk, **values)
        event.save(force_insert=True)
        for push in data.get("pushes") or []:
            push_values = {f.attname: f.to_python(push[f.attname]) for f in PushRecord._meta.concrete_fields if f.attname in push}
            PushRecord.objects.get_or_create(
                provider=push_values.pop("provider"), watch_event=event, defaults=push_values,
            )
    return event
