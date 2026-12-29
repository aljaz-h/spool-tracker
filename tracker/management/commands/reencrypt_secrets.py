from django.core.management.base import BaseCommand

from tracker import secret_keys


class Command(BaseCommand):
    help = (
        "Re-encrypts saved secrets still under OLD_SECRET_KEY with the current DJANGO_SECRET_KEY. "
        "Also runs by itself after `migrate`. Safe to run again. Prints names only, never values."
    )

    def handle(self, *args, **options):
        converted, unreadable = secret_keys.reencrypt()
        self.stdout.write(f"Re-encrypted: {converted}")
        if unreadable:
            self.stdout.write("Can't be read with either key (treated as not set):")
            for name in unreadable:
                self.stdout.write(f"  {name}")
        else:
            self.stdout.write("Nothing left that can't be read.")
