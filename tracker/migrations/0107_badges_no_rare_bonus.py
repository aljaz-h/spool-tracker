# 0.215.2: rare tiers no longer pay 1.5x. One add-only field (approved), then a
# quiet one-time recount of every earned tier's XP (tracker/badges.py).

from django.db import migrations, models


def recount(apps, schema_editor):
    from tracker.badges import recount_without_rare_bonus

    recount_without_rare_bonus(apps.get_model("tracker", "ProfileBadgeTier"), apps.get_model("tracker", "Profile"))


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0106_tmdb_copies'),
    ]

    operations = [
        migrations.AddField(
            model_name='profile',
            name='pending_notices',
            field=models.JSONField(blank=True, default=list),
        ),
        # Reversing keeps the recounted XP: the old bonus depended on who held
        # what at the time, so it can't be put back exactly.
        migrations.RunPython(recount, migrations.RunPython.noop),
    ]
