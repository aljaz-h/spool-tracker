from django.core.management.base import BaseCommand

from tracker import fake_wetrakr


class Command(BaseCommand):
    help = (
        "Runs a fake WeTrakr API in memory, for a test stack only. Point "
        "WETRAKR_API_URL at it, WETRAKR_ACTIVATE_URL at its /activate page as "
        "the browser reaches it, and WETRAKR_CLIENT_ID at --client-id. It never "
        "contacts the real WeTrakr and forgets everything when it stops."
    )

    def add_arguments(self, parser):
        parser.add_argument("--host", default="0.0.0.0")
        parser.add_argument("--port", type=int, default=8298)
        parser.add_argument("--client-id", default="fake-client-id")
        parser.add_argument(
            "--demo-plays", action="store_true",
            help="Give the fake account (the one that presses Allow) a few made-up plays to sync.",
        )

    def handle(self, *args, **options):
        fake = fake_wetrakr.FakeWeTrakr(client_id=options["client_id"])
        if options["demo_plays"]:
            # Made-up titles with real TMDB ids, so a test stack can match them.
            fake.add_movie_play(movie_id=501, title="Arrival", tmdb=329865, release_date="2016-11-11",
                                watched_at="2026-10-02T20:00:00.000Z")
            fake.add_movie_play(movie_id=502, title="Heat", tmdb=949, release_date="1995-12-15",
                                watched_at="2026-10-09T21:00:00.000Z")
            for number in (1, 2, 3):
                fake.add_episode_play(show_id=601, show_title="Dark", tmdb=70523, season=1, number=number,
                                      watched_at=f"2026-10-1{number}T20:00:00.000Z")
        self.stdout.write(f"Fake WeTrakr on http://{options['host']}:{options['port']} (approval page: /activate).")
        fake_wetrakr.serve(fake, host=options["host"], port=options["port"])
