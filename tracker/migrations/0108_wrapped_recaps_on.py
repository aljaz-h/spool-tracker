# 0.219.0 (wrapped-prompt.md Part 5): recaps on for everybody - the default
# for new profiles, and once for the existing ones.
#
# 0.219.2: recaps being on means the page, the bell and push only. Posting
# to Discord has its own switch, wrapped_discord_enabled, added here and
# filled in BEFORE recaps are turned on, so it holds what each person had
# agreed to: on only where recaps were on and a webhook was saved.
#
# As first released (0.219.0) this migration only turned recaps on for
# everybody, which also started Discord posts for profiles with a webhook
# but recaps off. A server that already ran that version doesn't run this
# one again; 0109_wrapped_discord_repair puts those servers right.

from django.db import migrations, models


def note_consent_then_turn_on(apps, schema_editor):
    Profile = apps.get_model("tracker", "Profile")
    Profile.objects.filter(wrapped_recaps_enabled=True).exclude(wrapped_webhook_url="").update(
        wrapped_discord_enabled=True
    )
    Profile.objects.filter(wrapped_recaps_enabled=False).update(wrapped_recaps_enabled=True)


class Migration(migrations.Migration):
    dependencies = [("tracker", "0107_badges_no_rare_bonus")]

    operations = [
        migrations.AlterField(
            model_name="profile",
            name="wrapped_recaps_enabled",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="profile",
            name="wrapped_discord_enabled",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(note_consent_then_turn_on, migrations.RunPython.noop),
    ]
