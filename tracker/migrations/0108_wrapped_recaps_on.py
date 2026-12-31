# 0.219.0 (wrapped-prompt.md Part 5): recaps on by default for new profiles.
# 0.219.1: turning them on for the existing profiles moved to 0109, which
# first notes who had agreed to Discord - as first released, this migration
# turned recaps on for everybody, which also started Discord posts for
# profiles that had a webhook saved but recaps off (0109 repairs that on a
# server that already ran it). Changes no data now.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tracker", "0107_badges_no_rare_bonus")]

    operations = [
        migrations.AlterField(
            model_name="profile",
            name="wrapped_recaps_enabled",
            field=models.BooleanField(default=True),
        ),
    ]
