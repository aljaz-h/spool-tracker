import time

from django.core.management.base import BaseCommand

from tracker import fake_nuvio
from tracker.models import Title, WatchEvent, WatchProgress
from tracker.nuvio_push import nuvio_ids


class Command(BaseCommand):
    help = (
        "Runs a fake Nuvio server in memory, for a test stack only. Point "
        "NUVIO_API_URL at it and sign in to Nuvio in Spool with the email and "
        "password below. It is seeded from titles already in this database "
        "(so every id is a real one), never contacts the real Nuvio and "
        "forgets everything when it stops."
    )

    def add_arguments(self, parser):
        parser.add_argument("--host", default="0.0.0.0")
        parser.add_argument("--port", type=int, default=8299)
        parser.add_argument("--email", default="tester@example.com")
        parser.add_argument("--password", default="test-only")
        parser.add_argument("--titles", type=int, default=8, help="How many titles to seed from this database (default 8).")
        parser.add_argument("--untouched-for", default="", help=(
            "Sign-in username whose history decides which titles count as untouched for the "
            "library-only rows (default: nobody's history may touch them)."))

    def handle(self, *args, **options):
        fake = fake_nuvio.FakeNuvio(email=options["email"], password=options["password"], profiles=(1, 2))
        now = int(time.time() * 1000)
        day = 86_400_000
        # Four kinds of rows, each on its own titles: watched movies, Plan to
        # Watch movies, shows with a watched episode and Continue Watching,
        # and shows only in the library (Watching / On hold). Library-only
        # rows use titles nobody here has played or tracked, so Get library
        # shows what it does on any profile.
        each = max(1, options["titles"] // 4)
        events, progress = WatchEvent.objects.all(), WatchProgress.objects.all()
        if options["untouched_for"]:
            events = events.filter(profile__user__username=options["untouched_for"])
            progress = progress.filter(profile__user__username=options["untouched_for"])
        untouched = Title.objects.exclude(pk__in=events.values("title")).exclude(pk__in=progress.values("title"))
        used = set()

        def pick(queryset, kinds):
            found = []
            for title in queryset.filter(media_type__in=kinds).order_by("pk").iterator():
                if len(found) >= each:
                    break
                if title.pk not in used and nuvio_ids(title):
                    used.add(title.pk)
                    found.append(title)
            return found

        movies, shows = ("movie",), ("tv", "anime")
        seeded = 0
        for i, title in enumerate(pick(Title.objects.all(), movies)):
            fake.add_watched(1, nuvio_ids(title)[0], "movie", now - (i + 1) * day, title=title.name)
            seeded += 1
        for title in pick(untouched, movies):
            fake.add_library(1, nuvio_ids(title)[0], "movie", title.name, status="plantowatch", added_at=now - day)
            seeded += 1
        for i, title in enumerate(pick(Title.objects.all(), shows)):
            content_id = nuvio_ids(title)[0]
            fake.add_watched(1, content_id, "series", now - (i + 2) * day, title=title.name, season=1, episode=1)
            fake.add_progress(1, content_id, "series", 600_000, 2_700_000, now - day, season=1, episode=2)
            seeded += 1
        for i, title in enumerate(pick(untouched, shows)):
            fake.add_library(1, nuvio_ids(title)[0], "series", title.name,
                             status="hold" if i % 2 else "watching", added_at=now - 2 * day)
            seeded += 1
        self.stdout.write(
            f"Fake Nuvio on http://{options['host']}:{options['port']} with {seeded} titles on profile 1 "
            f"(profile 2 is empty). Sign in as {options['email']} with the password given by --password."
        )
        fake_nuvio.serve(fake, host=options["host"], port=options["port"])
