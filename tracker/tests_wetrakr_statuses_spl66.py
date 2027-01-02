"""SPL-66: show statuses (Watching, On hold, Dropped) kept the same in Spool
and WeTrakr - per person, off by default, each direction its own reviewed
switch, the newest change wins, nothing goes back and forth, and a status
never adds or removes a watch. Every call goes to the fake WeTrakr."""
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from . import tasks
from .models import Episode, MediaType, PushedItem, Title, WatchEvent, WatchProgress
from .tests_wetrakr_pull_spl65 import PullBase

S = WatchProgress.Status


class StatusBase(PullBase):
    def setUp(self):
        super().setUp()
        self.fake.known_shows[2] = self.fake._media("show", 2, "Dark", 70523, "2017-12-01")
        self.severance = Title.objects.create(media_type=MediaType.TV, name="Severance", year=2022,
                                              external_ids={"tmdb": "95396", "tmdb_kind": "tv"})
        self.fake.known_shows[3] = self.fake._media("show", 3, "Severance", 95396, "2022-02-18")

    def progress(self, title, status):
        row, _ = WatchProgress.objects.update_or_create(profile=self.profile, title=title, defaults={"status": status})
        return row

    def status(self, title):
        row = WatchProgress.objects.filter(profile=self.profile, title=title).first()
        return row.status if row else None

    def on_wetrakr(self, show_id, status):
        self.fake.set_show_status("tester", show_id=show_id, status=status)

    def sync(self):
        before = len(self.fake.calls)
        with self.fake.patched():
            tasks.sync_wetrakr_history(self.profile.id)
        return [path for _, path in self.fake.calls[before:]]

    def status_reads(self, paths):
        return [p for p in paths if p.startswith(("/sync/tracking/hold/", "/sync/tracking/dropped/"))]

    def status_posts(self):
        return [body for _user, body in self.fake.tracking_posts
                if any("status" in s and s["status"] != "watched" for s in body.get("shows") or [])]

    def get_on(self, mode="keep"):
        self.choose("statuses", mode=mode)
        preview = self.check()
        self.confirm()
        self.account.refresh_from_db()
        return preview

    def send_on(self, direction="push"):
        self.account.refresh_from_db()
        self.account.sync_direction = direction
        self.account.push_confirmed_at = timezone.now()
        self.account.push_options = self.account.push_options_confirmed = ["statuses"]
        self.account.save()


class OffByDefaultTests(StatusBase):
    def test_nothing_is_read_or_changed_until_switched_on(self):
        self.progress(self.dark, S.WATCHING)
        self.on_wetrakr(2, "hold")
        self.sync()
        self.later()
        paths = self.sync()
        self.assertEqual(self.status_reads(paths), [])
        self.assertEqual(self.status(self.dark), S.WATCHING)
        self.assertNotIn("statuses", self.account.wetrakr_pull_options or [])
        self.assertNotIn("statuses", self.account.push_options or [])


class GetTests(StatusBase):
    def test_a_preview_first_then_on_hold_and_no_watch_is_touched(self):
        self.watch(self.dark)
        self.watch(self.dark, days_ago=3)
        self.progress(self.dark, S.WATCHING)
        self.on_wetrakr(2, "hold")
        self.choose("statuses", mode="keep")
        preview = self.check()["preview"]["statuses"]
        self.assertEqual(preview["new"], 1)
        self.assertEqual(preview["samples"], ["Dark: Watching \u2192 On hold"])
        self.assertEqual(self.status(self.dark), S.WATCHING)  # nothing before the click
        self.assertContains(self.client.get(reverse("wetrakr_pull")), "Dark: Watching")
        self.confirm()
        self.assertEqual(self.status(self.dark), S.ON_HOLD)
        self.assertEqual(WatchEvent.objects.filter(title=self.dark).count(), 2)
        self.assertContains(self.client.get(reverse("wetrakr_pull")), "1 show status changed")

    def test_keep_in_sync_follows_later_changes_including_picking_it_up_again(self):
        self.progress(self.dark, S.WATCHING)
        self.on_wetrakr(2, "hold")
        self.get_on()
        self.sync()
        self.later(600)
        self.on_wetrakr(2, "dropped")
        self.later(60)
        self.sync()
        self.assertEqual(self.status(self.dark), S.DROPPED)
        self.later(600)
        self.on_wetrakr(2, "watching")
        self.later(60)
        self.sync()
        self.assertEqual(self.status(self.dark), S.WATCHING)

    def test_once_stops_after_the_confirm(self):
        self.progress(self.dark, S.WATCHING)
        self.on_wetrakr(2, "hold")
        self.get_on(mode="once")
        self.later(600)
        self.on_wetrakr(2, "dropped")
        self.later(60)
        self.sync()
        self.assertEqual(self.status(self.dark), S.ON_HOLD)

    def test_a_status_alone_never_creates_a_title(self):
        self.fake.set_show_status("tester", show_id=9, title="Nobody Knows This Show", status="hold")
        titles = Title.objects.count()
        self.choose("statuses", mode="keep")
        self.assertEqual(self.check()["preview"]["statuses"]["unknown"], 1)
        self.confirm()
        self.assertEqual(Title.objects.count(), titles)

    def test_getting_only_reads_nothing_more_for_changes_made_in_spool(self):
        self.progress(self.dark, S.WATCHING)
        self.get_on()
        self.sync()
        self.later(600)
        self.progress(self.dark, S.ON_HOLD)  # not sent: sending is off
        self.sync()
        self.later(600)
        paths = self.sync()
        self.assertEqual(self.status_reads(paths), [])
        self.assertEqual(self.status_posts(), [])


class SendTests(StatusBase):
    def test_on_hold_is_sent_as_hold_and_read_back_as_paused(self):
        self.send_on()
        self.progress(self.dark, S.ON_HOLD)
        self.sync()
        self.assertEqual(self.fake.status_of("tester", 2), "hold")
        sent = self.status_posts()[-1]["shows"]
        self.assertEqual([s["status"] for s in sent], ["hold"])
        _status, rows, _headers = self.fake._status_page("tester", {"target": "shows", "extended": "interactions"}, "hold")
        self.assertEqual(rows[0]["interactions"]["user"]["tracking"]["last"]["status"], "paused")

    def test_the_send_preview_counts_statuses(self):
        self.send_on()
        self.progress(self.dark, S.DROPPED)
        page = self.client.get(reverse("push_preview", args=["wetrakr"]))
        self.assertContains(page, "1 show status")

    def test_a_show_whose_episodes_are_sent_stays_on_hold(self):
        self.send_on()
        self.progress(self.dark, S.ON_HOLD)
        self.sync()
        self.assertEqual(self.fake.status_of("tester", 2), "hold")
        episode = Episode.objects.create(title=self.dark, season=1, episode=1)
        WatchEvent.objects.create(profile=self.profile, title=self.dark, episode=episode,
                                  watched_at=timezone.now() - timezone.timedelta(days=2))
        self.later(600)
        self.sync()
        self.assertTrue(any(s.get("status") == "watched" for _u, b in self.fake.tracking_posts for s in b.get("shows", [])))
        self.assertEqual(self.fake.status_of("tester", 2), "hold")
        self.assertEqual(self.status(self.dark), S.ON_HOLD)


class BothWaysTests(StatusBase):
    def both_on(self):
        self.send_on(direction="both")
        self.get_on()
        self.send_on(direction="both")

    def test_nothing_goes_back_and_forth(self):
        self.progress(self.dark, S.WATCHING)
        self.both_on()
        self.later(600)
        self.progress(self.dark, S.ON_HOLD)
        self.sync()
        self.later(600)
        self.sync()
        self.later(600)
        paths = self.sync()
        self.assertEqual(len(self.status_posts()), 1)
        self.assertEqual(self.status_reads(paths), [])
        self.assertEqual(self.fake.status_of("tester", 2), "hold")
        self.assertEqual(self.status(self.dark), S.ON_HOLD)

    def test_the_newest_change_wins_either_way(self):
        self.progress(self.dark, S.WATCHING)
        self.progress(self.severance, S.WATCHING)
        self.both_on()
        self.later(600)
        # Dark: Spool first, WeTrakr later -> WeTrakr's
        self.progress(self.dark, S.ON_HOLD)
        self.later(30)
        self.on_wetrakr(2, "dropped")
        # Severance: WeTrakr first, Spool later -> Spool's
        self.on_wetrakr(3, "dropped")
        self.later(30)
        self.progress(self.severance, S.ON_HOLD)
        self.later(60)
        self.sync()
        self.assertEqual(self.status(self.dark), S.DROPPED)
        self.assertEqual(self.fake.status_of("tester", 2), "dropped")
        self.assertEqual(self.status(self.severance), S.ON_HOLD)
        self.assertEqual(self.fake.status_of("tester", 3), "hold")

    def test_a_finished_show_and_removed_progress_are_left_alone(self):
        self.progress(self.dark, S.COMPLETED)
        self.progress(self.severance, S.ON_HOLD)
        self.both_on()
        self.sync()
        self.assertEqual(self.fake.status_of("tester", 3), "hold")
        WatchProgress.objects.filter(title=self.severance).delete()  # removed in Spool
        self.later(600)
        self.on_wetrakr(2, "dropped")
        self.on_wetrakr(3, "dropped")
        self.later(60)
        self.sync()
        self.sync()
        self.assertEqual(self.status(self.dark), S.COMPLETED)
        self.assertIsNone(self.status(self.severance))
        self.assertTrue(PushedItem.objects.filter(kind="status", key=f"show:{self.severance.id}", value="x").exists())

    def test_a_daily_limit_changes_nothing_and_raises_nothing(self):
        self.progress(self.dark, S.WATCHING)
        self.both_on()
        self.later(600)
        self.progress(self.dark, S.ON_HOLD)
        self.fake.user_quota = 0
        self.account.refresh_from_db()
        self.account.wetrakr_plan = "vip"
        self.account.save()
        with override_settings(WETRAKR_QUOTA_HEADROOM=-1):
            self.sync()
        self.assertEqual(self.status(self.dark), S.ON_HOLD)
        self.assertNotEqual(self.fake.status_of("tester", 2), "hold")
