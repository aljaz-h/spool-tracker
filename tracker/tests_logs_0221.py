"""0.221.0: one Logs line per sync. Reading, sending history and sending the
Watchlist come together ("4 in, 85 sent, Watchlist up to date"); a failed
part keeps its own line with the reason."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from . import selectors
from .models import Profile, SyncLog
from .tests_nuvio_0220 import NuvioBase


class OneLinePerSyncTests(TestCase):
    def setUp(self):
        self.profile = Profile.objects.create(user=User.objects.create_user("logs", password="pw-for-tests-only"),
                                              display_name="Lou")
        self.at = timezone.now() - timedelta(hours=1)

    def part(self, direction, count=0, status="success", provider="nuvio", titles=(), error="", gap=1, length=2):
        start = self.at + timedelta(seconds=gap)
        log = SyncLog.objects.create(profile=self.profile, provider=provider, direction=direction, status=status,
                                     item_count=count if status == "success" else None,
                                     imported_titles=list(titles), error_message=error)
        SyncLog.objects.filter(pk=log.pk).update(started_at=start, finished_at=start + timedelta(seconds=length))
        self.at = start + timedelta(seconds=length)
        return log

    def lines(self, provider="nuvio"):
        return [e for e in selectors._log_entries(profile_id=self.profile.id) if e["provider"] == provider]

    def test_read_send_and_watchlist_are_one_line(self):
        self.part("pull", 4, titles=["Glass Harbour"])
        self.part("push", 85, titles=["Kestrel Point S1E1"])
        self.part("list", 0)
        [line] = self.lines()
        self.assertEqual(line["detail"], "4 in, 85 sent, Watchlist up to date")
        self.assertEqual(line["action"], "Sync, Nuvio")
        self.assertEqual(line["item_count"], 89)
        self.assertEqual(line["imported_titles"], ["Glass Harbour", "Sent: Kestrel Point S1E1"])
        self.assertEqual(line["status"], "success")

    def test_nothing_changed_says_only_nothing_new(self):
        self.part("pull")
        self.part("push")
        self.part("list")
        [line] = self.lines()
        self.assertEqual(line["detail"], "Nothing new")

    def test_a_watchlist_that_added_titles(self):
        self.part("push", 2)
        self.part("list", 3, titles=["Dune"])
        [line] = self.lines()
        self.assertEqual(line["detail"], "2 sent, 3 added to Watchlist")
        self.assertEqual(line["imported_titles"], ["Watchlist: Dune"])

    def test_a_failed_part_keeps_its_own_line_with_the_reason(self):
        self.part("pull", 4)
        self.part("push", status="failed", error="503 from Nuvio")
        self.part("list", 0)
        lines = sorted(self.lines(), key=lambda e: e["status"])
        self.assertEqual([(e["status"], e["detail"], e["error_message"]) for e in lines],
                         [("failed", "", "503 from Nuvio"), ("success", "4 in, Watchlist up to date", "")])
        self.assertEqual(lines[0]["action"], "Send, Nuvio")  # which part failed
        # Both in one group in the grouped view.
        page, _summary = selectors.combined_log_groups(None, profile_id=self.profile.id)
        nuvio = [g for g in page.object_list if g["entries"] and g["entries"][0]["provider"] == "nuvio"]
        self.assertEqual(len(nuvio), 1)
        self.assertEqual(len(nuvio[0]["entries"]), 2)

    def test_wetrakr_too(self):
        self.part("pull", 2, provider="wetrakr")
        self.part("push", 3, provider="wetrakr", error="1 rewatch not confirmed")
        [line] = self.lines("wetrakr")
        self.assertEqual(line["detail"], "2 in, 3 sent")
        self.assertEqual(line["error_message"], "1 rewatch not confirmed")  # kept under More

    def test_two_syncs_an_hour_apart_are_two_lines(self):
        self.part("pull", 1)
        self.part("push", 1)
        self.at += timedelta(hours=1)
        self.part("pull", 0)
        self.part("push", 0)
        self.assertEqual(sorted(e["detail"] for e in self.lines()), ["1 in, 1 sent", "Nothing new"])

    def test_a_sync_of_one_part_is_as_before(self):
        self.part("pull", 0)
        self.at += timedelta(hours=1)
        self.part("push", 3)
        self.assertEqual(sorted(e["detail"] for e in self.lines()), ["Nothing new to import", "Sent 3 items"])

    def test_the_short_row_shows_the_summary_not_the_note(self):
        from django.template.loader import render_to_string

        self.part("pull", 2, provider="wetrakr")
        self.part("push", 3, provider="wetrakr", error="1 rewatch not confirmed")
        html = render_to_string("tracker/partials/settings_logs_short.html", {"entries": self.lines("wetrakr")})
        self.assertIn("2 in, 3 sent", html)
        self.assertIn("1 rewatch not confirmed", html)  # under More


class RealNuvioSyncIsOneLineTests(NuvioBase):
    def test_a_both_ways_sync_with_the_watchlist_is_one_line(self):
        from . import tasks
        from .models import MediaType, WatchList

        WatchList.objects.create(profile=self.profile, name="Watchlist", is_watchlist=True)
        self.connection.sync_direction = "both"
        self.connection.push_confirmed_at = timezone.now()
        self.connection.send_watchlist = True
        self.connection.watchlist_confirmed_at = timezone.now()
        self.connection.save()
        self.watch(self.movie)

        def same(media_type, content_id, *a):
            return self.movie if media_type == MediaType.MOVIE else self.show

        with self.fake.patched(), mock.patch("tracker.integrations.nuvio._get_or_create_title", side_effect=same):
            tasks.sync_nuvio_history(self.profile.id)
        self.assertEqual(sorted(SyncLog.objects.values_list("direction", flat=True)), ["list", "pull", "push"])
        [line] = [e for e in selectors._log_entries(profile_id=self.profile.id) if e["provider"] == "nuvio"]
        self.assertEqual(line["detail"], "1 sent, Watchlist up to date")
