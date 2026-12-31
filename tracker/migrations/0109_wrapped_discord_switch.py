# 0.219.1: recaps on for everybody means the page, the bell and push only.
# Nothing goes to Discord (or anywhere outside Spool) until the person turns
# "Post my recaps to Discord" on. The switch starts on only where that was
# agreed before 0.219.0:
# - on a server updating now: recaps were on and a webhook was saved;
# - on a server that already ran 0.219.0's 0108 (it turned recaps on for
#   everybody, so the old switch is gone): a recap of theirs was actually
#   posted to Discord before that update.
# Then recaps are turned on for everybody. No data is deleted; reversing it
# drops the new switch and leaves recaps as they are.

from datetime import timedelta

from django.db import migrations, models
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

# 0108 applied longer ago than this means it ran in an earlier update
# (0.219.0), not a moment ago in this one.
SAME_RUN = timedelta(minutes=30)


def note_consent_then_turn_on(apps, schema_editor):
    Profile = apps.get_model("tracker", "Profile")
    WrappedReport = apps.get_model("tracker", "WrappedReport")
    with_webhook = Profile.objects.exclude(wrapped_webhook_url="")
    row = MigrationRecorder.Migration.objects.using(schema_editor.connection.alias).filter(
        app="tracker", name="0108_wrapped_recaps_on"
    ).first()
    if row is not None and row.applied < timezone.now() - SAME_RUN:
        # Already on 0.219.0: only a recap really posted to Discord before it counts.
        posted = WrappedReport.objects.filter(delivered_discord=True, created_at__lt=row.applied)
        agreed = with_webhook.filter(pk__in=posted.values("profile_id"))
    else:
        agreed = with_webhook.filter(wrapped_recaps_enabled=True)
    agreed.update(wrapped_discord_enabled=True)
    Profile.objects.filter(wrapped_recaps_enabled=False).update(wrapped_recaps_enabled=True)


class Migration(migrations.Migration):
    dependencies = [("tracker", "0108_wrapped_recaps_on")]

    operations = [
        migrations.AddField(
            model_name="profile",
            name="wrapped_discord_enabled",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(note_consent_then_turn_on, migrations.RunPython.noop),
    ]
