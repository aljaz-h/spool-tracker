# 0.219.2: puts right a server that ran an earlier version of 0108/0109.
# Decided by what is in the database, never by guessing:
# - the Discord switch column is missing: 0.219.0's 0108 ran (it turned
#   recaps on for everybody, so who had them off is no longer known). The
#   column is added, off for everybody; recaps are left exactly as they are.
# - 0.219.1's 0109_wrapped_discord_switch ran: it guessed who had agreed to
#   Discord. The switch is turned off for everybody; recaps are left alone.
# - otherwise 0108 just added the switch in this update with the right
#   values: nothing to do.
# Either way nothing goes to Discord until the person turns it on in
# Settings, Wrapped. Deletes no data; reversing it changes nothing.

from django.db import migrations
from django.db.migrations.recorder import MigrationRecorder

OLD_0109 = "0109_wrapped_discord_switch"


def has_column(schema_editor, table, column):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        return column in {c.name for c in connection.introspection.get_table_description(cursor, table)}


def repair(apps, schema_editor):
    Profile = apps.get_model("tracker", "Profile")
    if not has_column(schema_editor, Profile._meta.db_table, "wrapped_discord_enabled"):
        schema_editor.add_field(Profile, Profile._meta.get_field("wrapped_discord_enabled"))
        return
    ran_old_0109 = MigrationRecorder.Migration.objects.using(schema_editor.connection.alias).filter(
        app="tracker", name=OLD_0109
    ).exists()
    if ran_old_0109:
        Profile.objects.filter(wrapped_discord_enabled=True).update(wrapped_discord_enabled=False)


class Migration(migrations.Migration):
    dependencies = [("tracker", "0108_wrapped_recaps_on")]

    operations = [migrations.RunPython(repair, migrations.RunPython.noop)]
