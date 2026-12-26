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


def token_for(event):
    data = {
        "event": _fields(WatchEvent, event),
        "pushes": [_fields(PushRecord, r, skip=("id", "watch_event_id", "updated_at")) for r in event.push_records.all()],
    }
    return signing.dumps(json.loads(json.dumps(data, cls=DjangoJSONEncoder)), salt=SALT, compress=True)


class Refused(Exception):
    pass


def restore(token, profile):
    """Puts the play back. Returns the WatchEvent; raises Refused for a bad, old or someone else's token."""
    try:
        data = signing.loads(token, salt=SALT, max_age=MAX_AGE)
    except signing.BadSignature as exc:  # includes SignatureExpired
        raise Refused("bad") from exc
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
