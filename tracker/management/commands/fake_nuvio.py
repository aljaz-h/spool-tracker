import time

from django.core.management.base import BaseCommand

from tracker import fake_nuvio
from tracker.models import Title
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

    def handle(self, *args, **options):
        fake = fake_nuvio.FakeNuvio(email=options["email"], password=options["password"], profiles=(1, 2))
        now = int(time.time() * 1000)
        day = 86_400_000
        # Half movies, half shows, so every kind of row has something.
        half = options["titles"] // 2
        picked = []
        for kinds, wanted in ((("movie",), options["titles"] - half), (("tv", "anime"), half)):
            for title in Title.objects.filter(media_type__in=kinds).order_by("pk").iterator():
                if len([t for t in picked if t.media_type in kinds]) >= wanted:
                    break
                if nuvio_ids(title):
                    picked.append(title)
        seeded = 0
        for title in picked:
            ids = nuvio_ids(title)
            content_id = ids[0]
            if title.media_type == "movie":
                content_type = "movie"
                if seeded % 2:
                    fake.add_watched(1, content_id, content_type, now - (seeded + 1) * day, title=title.name)
                else:
                    fake.add_library(1, content_id, content_type, title.name, status="plantowatch", added_at=now - day)
            else:
                content_type = "series"
                fake.add_watched(1, content_id, content_type, now - (seeded + 2) * day, title=title.name, season=1, episode=1)
                fake.add_progress(1, content_id, content_type, 600_000, 2_700_000, now - day, season=1, episode=2)
                fake.add_library(1, content_id, content_type, title.name,
                                 status="hold" if seeded % 2 else "watching", added_at=now - 2 * day)
            seeded += 1
        self.stdout.write(
            f"Fake Nuvio on http://{options['host']}:{options['port']} with {seeded} titles on profile 1 "
            f"(profile 2 is empty). Sign in as {options['email']} with the password given by --password."
        )
        fake_nuvio.serve(fake, host=options["host"], port=options["port"])
