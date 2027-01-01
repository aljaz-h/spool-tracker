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

    def handle(self, *args, **options):
        fake = fake_wetrakr.FakeWeTrakr(client_id=options["client_id"])
        self.stdout.write(f"Fake WeTrakr on http://{options['host']}:{options['port']} (approval page: /activate).")
        fake_wetrakr.serve(fake, host=options["host"], port=options["port"])
