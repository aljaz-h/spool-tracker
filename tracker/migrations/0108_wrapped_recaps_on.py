# 0.219.0 (wrapped-prompt.md Part 5): recaps on for everybody - the default
# for new profiles, and once for the existing ones. The off switch stays in
# Settings > Wrapped. Changes no data besides the switch; reversing it leaves
# the switches as they are now.

from django.db import migrations, models


def turn_on(apps, schema_editor):
    apps.get_model("tracker", "Profile").objects.filter(wrapped_recaps_enabled=False).update(wrapped_recaps_enabled=True)


class Migration(migrations.Migration):
    dependencies = [("tracker", "0107_badges_no_rare_bonus")]

    operations = [
        migrations.AlterField(
            model_name="profile",
            name="wrapped_recaps_enabled",
            field=models.BooleanField(default=True),
        ),
        migrations.RunPython(turn_on, migrations.RunPython.noop),
    ]
