"""SPL-65: ratings, the Watchlist and lists from WeTrakr into Spool - off by
default, previewed before anything is added, only adds, no loop with Both
ways. Every call goes to the fake WeTrakr (tracker/fake_wetrakr.py)."""
from datetime import datetime
from datetime import timezone as dt_timezone
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import crypto, tasks, wetrakr_push
from .fake_wetrakr import FakeWeTrakr
from .models import (
    ExternalAccount,
    MediaType,
    Profile,
    PushedItem,
    SeasonRating,
    SyncLog,
    Title,
    WatchEvent,
    WatchList,
    WatchListItem,
)


def tmdb_details(kind, tmdb_id, *args, **kwargs):
    return {"name": f"TMDB {kind} {tmdb_id}", "year": "2011", "genres": [], "poster_url": ""}


@override_settings(WETRAKR_CLIENT_ID="fake-client-id", WETRAKR_CLIENT_SECRET="")
class PullBase(TestCase):
    def setUp(self):
        self.fake = FakeWeTrakr()
        self.now = [timezone.now().timestamp()]
        self.fake.clock = lambda: self.now[0]
        clock = mock.patch("django.utils.timezone.now",
                           side_effect=lambda: datetime.fromtimestamp(self.now[0], tz=dt_timezone.utc))
        clock.start()
        self.addCleanup(clock.stop)
        for target, kwargs in (("tracker.integrations.tmdb.get_full_details", {"side_effect": tmdb_details}),
                               ("tracker.integrations.tmdb.get_reports_metadata", {"return_value": {}}),
                               ("tracker.integrations.tmdb.find_match", {"return_value": None}),
                               ("tracker.integrations.tmdb.find_by_imdb_id", {"return_value": None})):
            patcher = mock.patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target in ("tracker.views._dispatch_sync_task_safely",):
            patcher = mock.patch(target, side_effect=self._run_now)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = User.objects.create_user("wren", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Wren")
        access, refresh = self.fake.sign_in()
        self.account = ExternalAccount.objects.create(
            profile=self.profile, provider=ExternalAccount.Provider.WETRAKR,
            encrypted_access_token=crypto.encrypt(access), encrypted_refresh_token=crypto.encrypt(refresh),
            wetrakr_plan="free", wetrakr_plan_checked_at=timezone.now(), sync_direction="pull",
        )
        self.client.force_login(self.user)
        # Spool already has these
        self.arrival = Title.objects.create(media_type=MediaType.MOVIE, name="Arrival", year=2016,
                                            external_ids={"tmdb": "329865", "tmdb_kind": "movie"})
        self.dark = Title.objects.create(media_type=MediaType.TV, name="Dark", year=2017,
                                         external_ids={"tmdb": "70523", "tmdb_kind": "tv"})

    def _run_now(self, task, args, timeout=2.0):
        with self.fake.patched():
            task(*args)

    def later(self, seconds=60):
        self.now[0] += seconds

    def watch(self, title, rating=None, days_ago=10):
        return WatchEvent.objects.create(profile=self.profile, title=title, user_rating=rating,
                                         watched_at=timezone.now() - timezone.timedelta(days=days_ago))

    def choose(self, *options, mode="once"):
        return self.client.post(reverse("wetrakr_pull_options"), {"option": list(options), "mode": mode})

    def check(self):
        self.client.post(reverse("wetrakr_pull_check"))
        self.account.refresh_from_db()
        return self.account.wetrakr_pull_preview

    def confirm(self):
        resp = self.client.post(reverse("wetrakr_pull_confirm"))
        self.account.refresh_from_db()
        return resp


class OffByDefaultTests(PullBase):
    def test_everything_is_off_and_a_sync_reads_none_of_it(self):
        self.assertEqual(self.account.wetrakr_pull_options, [])
        self.fake.add_rating(kind="movie", title_id=1, title="Arrival", tmdb=329865, rating=9)
        with self.fake.patched():
            tasks.sync_wetrakr_history(self.profile.id)
        paths = {path for _, path in self.fake.calls}
        self.assertFalse(any(p.startswith(("/sync/ratings", "/sync/lists", "/sync/tracking/planning")) for p in paths))

    def test_the_card_offers_it_only_when_wetrakr_imports(self):
        resp = self.client.get(f"{reverse('settings')}?tab=connected_apps")
        self.assertContains(resp, reverse("wetrakr_pull"))
        self.account.sync_direction = "push"
        self.account.save()
        resp = self.client.get(reverse("wetrakr_pull"))
        self.assertRedirects(resp, f"{reverse('settings')}?tab=connected_apps", fetch_redirect_response=False)


class PreviewThenConfirmTests(PullBase):
    def seed(self):
        self.watch(self.arrival)  # watched, not rated
        self.watch(self.dark, rating=7)  # already rated in Spool
        self.fake.add_rating(kind="movie", title_id=1, title="Arrival", tmdb=329865, rating=8.6)
        self.fake.add_rating(kind="show", title_id=2, title="Dark", tmdb=70523, rating=4.0)
        self.fake.add_rating(kind="season", title_id=2, title="Dark", tmdb=70523, rating=9.0, season=1)
        self.fake.add_rating(kind="movie", title_id=3, title="Heat", tmdb=949, rating=7.0)  # not watched in Spool
        self.fake.add_rating(kind="movie", title_id=4, title="Nowhere Film", rating=6.0)  # nobody knows it
        self.fake.add_rating(kind="episode", title_id=5, title="An episode", rating=10)
        self.fake.add_planning(kind="movie", title_id=3, title="Heat", tmdb=949)
        self.fake.add_planning(kind="movie", title_id=1, title="Arrival", tmdb=329865)  # already watched
        self.fake.add_list(name="Favourites", items=[("movie", 1, "Arrival", 329865), ("movie", 3, "Heat", 949),
                                                     ("movie", 6, "Lost Reel", None)])
        self.fake.add_list(name="Too many", items=[("movie", 1, "Arrival", 329865)], locked=True)

    def test_the_preview_counts_and_lists_without_saving_anything(self):
        self.seed()
        self.choose("ratings", "watchlist", "lists")
        preview = self.check()
        self.assertEqual(preview["status"], "ready")
        p = preview["preview"]
        self.assertEqual((p["ratings"]["new"], p["ratings"]["already"], p["ratings"]["not_watched"],
                          p["ratings"]["not_found"], p["ratings"]["episodes"]), (2, 1, 1, 1, 1))
        self.assertIn("Nowhere Film (2020)", p["ratings"]["not_found_titles"])
        self.assertEqual((p["watchlist"]["new"], p["watchlist"]["watched"]), (1, 1))
        favourites, locked = p["lists"]["lists"]
        self.assertEqual((favourites["new"], favourites["not_found"]), (2, 1))
        self.assertTrue(locked["locked"])
        # Nothing saved yet
        self.assertFalse(WatchEvent.objects.filter(user_rating=9).exists())
        self.assertFalse(SeasonRating.objects.exists())
        self.assertFalse(WatchListItem.objects.exists())
        self.assertFalse(WatchList.objects.filter(name="Favourites").exists())
        self.assertFalse(Title.objects.filter(name="Heat").exists())
        page = self.client.get(reverse("wetrakr_pull"))
        self.assertContains(page, "locked on WeTrakr")
        self.assertContains(page, "Titles that weren't found")
        self.assertContains(page, "Lost Reel")

    def test_confirm_adds_only_new_things_and_never_overwrites(self):
        self.seed()
        self.choose("ratings", "watchlist", "lists")
        self.check()
        self.confirm()
        arrival_event = WatchEvent.objects.get(profile=self.profile, title=self.arrival)
        self.assertEqual(arrival_event.user_rating, 9)  # 8.6 rounded
        self.assertEqual(WatchEvent.objects.get(profile=self.profile, title=self.dark).user_rating, 7)  # kept
        self.assertEqual(SeasonRating.objects.get(profile=self.profile, title=self.dark, season=1).rating, 9)
        self.assertFalse(WatchEvent.objects.filter(profile=self.profile, title__name="Heat").exists())
        watchlist = WatchListItem.objects.filter(watchlist__profile=self.profile, watchlist__is_watchlist=True)
        self.assertEqual([i.title.name for i in watchlist], ["Heat"])
        favourites = WatchList.objects.get(profile=self.profile, name="Favourites")
        self.assertEqual(sorted(i.title.name for i in favourites.items.all()), ["Arrival", "Heat"])
        self.assertFalse(WatchList.objects.filter(name="Too many").exists())
        self.account.refresh_from_db()
        self.assertEqual(self.account.wetrakr_pull_result["ratings"], 2)
        self.assertIn("Lost Reel (Favourites)", self.account.wetrakr_pull_result["not_found"])

    def test_running_it_twice_adds_nothing_twice(self):
        self.seed()
        self.choose("ratings", "watchlist", "lists")
        self.check()
        self.confirm()
        counts = (WatchListItem.objects.count(), SeasonRating.objects.count(), WatchList.objects.count())
        self.check()
        preview = self.account.wetrakr_pull_preview["preview"]
        self.assertEqual(preview["ratings"]["new"], 0)
        self.assertEqual(preview["watchlist"]["new"], 0)
        self.assertEqual(preview["lists"]["lists"][0]["new"], 0)
        self.confirm()
        self.assertEqual((WatchListItem.objects.count(), SeasonRating.objects.count(), WatchList.objects.count()), counts)

    def test_a_confirm_needs_a_preview_that_matches_the_switches(self):
        self.choose("ratings")
        self.check()
        self.choose("ratings", "lists")
        self.confirm()
        self.assertEqual(self.account.wetrakr_pull_confirmed, [])

    def test_while_it_is_being_added_the_page_waits_and_offers_no_second_click(self):
        self.seed()
        self.choose("ratings")
        self.check()
        with mock.patch("tracker.views._dispatch_sync_task_safely"):  # the worker hasn't run yet
            self.confirm()
        self.assertEqual(self.account.wetrakr_pull_preview["status"], "applying")
        page = self.client.get(reverse("wetrakr_pull")).content.decode()
        self.assertIn("Adding it to Spool", page)
        self.assertIn('hx-trigger="every 2s"', page)
        self.assertNotIn("Bring these in", page)
        from tracker import tasks
        self._run_now(tasks.wetrakr_pull_apply, [self.profile.id])
        self.account.refresh_from_db()
        self.assertEqual(self.account.wetrakr_pull_preview["status"], "applied")
        page = self.client.get(reverse("wetrakr_pull")).content.decode()
        self.assertIn("Done: 2 ratings", page)
        self.assertNotIn('hx-trigger="every 2s"', page)

    def test_a_failed_add_stops_the_waiting(self):
        self.seed()
        self.choose("ratings")
        self.check()
        with mock.patch("tracker.wetrakr_pull.apply", side_effect=RuntimeError("boom")), \
                self.assertRaises(RuntimeError):
            self.confirm()
        self.account.refresh_from_db()
        self.assertEqual(self.account.wetrakr_pull_preview["status"], "error")
        self.assertNotIn('hx-trigger="every 2s"', self.client.get(reverse("wetrakr_pull")).content.decode())

    def test_a_rating_never_invents_a_watch(self):
        self.fake.add_rating(kind="movie", title_id=1, title="Arrival", tmdb=329865, rating=9)
        self.choose("ratings")
        self.check()
        self.confirm()
        self.assertFalse(WatchEvent.objects.exists())

    def test_a_zero_rating_stays_on_wetrakr(self):
        self.watch(self.arrival)
        self.fake.add_rating(kind="movie", title_id=1, title="Arrival", tmdb=329865, rating=0.3)
        self.choose("ratings")
        preview = self.check()["preview"]["ratings"]
        self.assertEqual((preview["zero"], preview["new"]), (1, 0))


class BothWaysTests(PullBase):
    def test_what_came_from_wetrakr_is_never_sent_back(self):
        self.account.sync_direction = "both"
        self.account.push_confirmed_at = timezone.now()
        self.account.push_options = self.account.push_options_confirmed = ["ratings", "watchlist", "lists"]
        self.account.save()
        self.watch(self.arrival)
        self.fake.add_rating(kind="movie", title_id=1, title="Arrival", tmdb=329865, rating=8)
        self.fake.add_planning(kind="show", title_id=2, title="Dark", tmdb=70523)
        self.fake.add_list(name="Favourites", items=[("movie", 1, "Arrival", 329865)])
        self.choose("ratings", "watchlist", "lists", mode="keep")
        self.check()
        self.confirm()
        self.assertTrue(PushedItem.objects.filter(kind="rating", key=f"movie:{self.arrival.id}", value="8").exists())
        self.assertEqual(wetrakr_push._pending_ratings(self.profile), [])
        self.assertEqual(wetrakr_push._pending_watchlist(self.profile), [])
        self.assertEqual(wetrakr_push._pending_lists(self.profile), [])

    def test_a_list_spool_sent_comes_back_into_the_same_list(self):
        mine = WatchList.objects.create(profile=self.profile, name="Spool picks")
        WatchListItem.objects.create(watchlist=mine, title=self.arrival)
        remote = self.fake.add_list(name="Spool picks (renamed on WeTrakr)",
                                    items=[("movie", 1, "Arrival", 329865), ("show", 2, "Dark", 70523)])
        PushedItem.objects.create(profile=self.profile, provider="wetrakr", kind="list", key=f"list:{mine.id}",
                                  value=str(remote["id"]), status="sent")
        self.choose("lists")
        self.check()
        self.confirm()
        self.assertEqual(sorted(i.title.name for i in mine.items.all()), ["Arrival", "Dark"])
        self.assertEqual(WatchList.objects.filter(profile=self.profile, is_watchlist=False).count(), 1)


class KeepInSyncTests(PullBase):
    def sync(self):
        before = len(self.fake.calls)
        with self.fake.patched():
            tasks.sync_wetrakr_history(self.profile.id)
        return [path for _, path in self.fake.calls[before:]]

    def test_keep_in_sync_adds_new_things_on_later_syncs_and_reads_nothing_when_nothing_moved(self):
        self.fake.add_planning(kind="movie", title_id=3, title="Heat", tmdb=949)
        self.choose("watchlist", mode="keep")
        self.check()
        self.confirm()
        self.assertEqual(WatchListItem.objects.count(), 1)
        self.later()
        self.sync()  # old history read (SPL-64), then the Watchlist moved since the preview? no
        self.later()
        self.sync()
        self.later(600)
        self.fake.add_planning(kind="show", title_id=2, title="Dark", tmdb=70523)
        self.later(60)
        paths = self.sync()
        self.assertIn("/sync/tracking/planning/shows", paths)
        self.assertEqual(paths.count("/sync/last_activities"), 1)  # shared with the history sync
        self.assertEqual(WatchListItem.objects.count(), 2)
        self.later(600)
        paths = self.sync()
        self.assertEqual(paths, ["/sync/last_activities"])

    def test_once_does_not_carry_on(self):
        self.fake.add_planning(kind="movie", title_id=3, title="Heat", tmdb=949)
        self.choose("watchlist", mode="once")
        self.check()
        self.confirm()
        self.later(600)
        self.fake.add_planning(kind="show", title_id=2, title="Dark", tmdb=70523)
        self.later(60)
        self.sync()
        self.later(60)
        self.sync()
        self.assertEqual(WatchListItem.objects.count(), 1)

    def test_removing_something_on_wetrakr_removes_nothing_in_spool(self):
        self.fake.add_planning(kind="movie", title_id=3, title="Heat", tmdb=949)
        self.choose("watchlist", mode="keep")
        self.check()
        self.confirm()
        self.fake.planning["tester"] = []
        self.fake._touch("tester", "movies", "last_tracking_removed_at", self.now[0])
        self.later(600)
        self.sync()
        self.sync()
        self.assertEqual(WatchListItem.objects.count(), 1)

    def test_a_daily_limit_mid_check_says_so(self):
        self.fake.add_planning(kind="movie", title_id=3, title="Heat", tmdb=949)
        self.fake.user_quota = 0
        self.account.wetrakr_plan = "vip"
        self.account.save()
        self.choose("watchlist")
        with override_settings(WETRAKR_QUOTA_HEADROOM=-1):
            preview = self.check()
        self.assertEqual(preview["status"], "paused")
        self.assertContains(self.client.get(reverse("wetrakr_pull")), "daily request limit")


class NothingComesBackTests(KeepInSyncTests):
    """What was removed in Spool after it came in stays removed; a public or
    shared list is never where the other side's items go."""

    def test_a_list_item_removed_in_spool_stays_removed_when_the_list_changes_on_wetrakr(self):
        remote = self.fake.add_list(name="Favourites", items=[("movie", 1, "Arrival", 329865)])
        self.choose("lists", mode="keep")
        self.check()
        self.confirm()
        WatchListItem.objects.filter(title=self.arrival).delete()  # removed in Spool
        self.later(600)
        self.fake.add_list_item("tester", remote["id"], "show", 2, "Dark", 70523)
        self.later(60)
        self.sync()
        names = sorted(WatchListItem.objects.values_list("title__name", flat=True))
        self.assertEqual(names, ["Dark"])

    def test_a_list_deleted_on_wetrakr_keeps_spools_list_and_the_sync_going(self):
        remote = self.fake.add_list(name="Favourites", items=[("movie", 1, "Arrival", 329865)])
        other = self.fake.add_list(name="Later", items=[("movie", 1, "Arrival", 329865)])
        self.choose("lists", mode="keep")
        self.check()
        self.confirm()
        self.later(600)
        self.fake.remove_list("tester", remote["id"])
        self.fake.add_list_item("tester", other["id"], "show", 2, "Dark", 70523)
        self.later(60)
        self.sync()
        self.later(60)
        self.sync()
        self.assertEqual(SyncLog.objects.filter(profile=self.profile).first().status, SyncLog.Status.SUCCESS)
        lists = {w.name: sorted(w.items.values_list("title__name", flat=True))
                 for w in WatchList.objects.filter(profile=self.profile, is_watchlist=False)}
        self.assertEqual(lists, {"Favourites": ["Arrival"], "Later": ["Arrival", "Dark"]})

    def test_check_again_leaves_out_a_rating_and_a_watchlist_title_removed_in_spool(self):
        self.watch(self.arrival)
        self.fake.add_rating(kind="movie", title_id=1, title="Arrival", tmdb=329865, rating=8)
        self.fake.add_planning(kind="movie", title_id=3, title="Heat", tmdb=949)
        self.choose("ratings", "watchlist")
        self.check()
        self.confirm()
        WatchEvent.objects.filter(title=self.arrival).update(user_rating=None)
        WatchListItem.objects.all().delete()
        preview = self.check()["preview"]
        self.assertEqual((preview["ratings"]["new"], preview["ratings"]["removed"]), (0, 1))
        self.assertEqual((preview["watchlist"]["new"], preview["watchlist"]["removed"]), (0, 1))
        self.assertContains(self.client.get(reverse("wetrakr_pull")), "removed in Spool (left out)")

    def test_a_new_score_on_wetrakr_for_a_removed_rating_comes_in(self):
        self.watch(self.arrival)
        rating = self.fake.add_rating(kind="movie", title_id=1, title="Arrival", tmdb=329865, rating=8)
        self.choose("ratings")
        self.check()
        self.confirm()
        WatchEvent.objects.filter(title=self.arrival).update(user_rating=None)
        self.fake.ratings["tester"] = [r for r in self.fake.ratings["tester"] if r["obj"] is not rating]
        self.fake.add_rating(kind="movie", title_id=1, title="Arrival", tmdb=329865, rating=6)
        self.assertEqual(self.check()["preview"]["ratings"]["new"], 1)

    def test_a_public_wetrakr_list_never_becomes_where_spool_sends(self):
        self.fake.add_list(name="Shared picks", items=[("movie", 1, "Arrival", 329865)], privacy="public")
        self.choose("lists")
        self.check()
        self.confirm()
        self.assertEqual(WatchListItem.objects.count(), 1)
        self.assertFalse(PushedItem.objects.filter(kind=PushedItem.Kind.LIST).exists())

    def test_a_shared_spool_list_with_the_same_name_is_not_used(self):
        shared = WatchList.objects.create(profile=self.profile, name="Favourites", is_shared=True)
        self.fake.add_list(name="Favourites", items=[("movie", 1, "Arrival", 329865)])
        self.choose("lists")
        self.check()
        self.confirm()
        self.assertEqual(shared.items.count(), 0)
        made = WatchList.objects.get(profile=self.profile, name="Favourites", is_shared=False)
        self.assertEqual(made.items.count(), 1)

    def test_a_list_shared_after_it_was_linked_gets_nothing_more(self):
        remote = self.fake.add_list(name="Favourites", items=[("movie", 1, "Arrival", 329865)])
        self.choose("lists", mode="keep")
        self.check()
        self.confirm()
        linked = WatchList.objects.get(profile=self.profile, name="Favourites")
        linked.is_shared = True
        linked.save()
        self.later(600)
        self.fake.add_list_item("tester", remote["id"], "show", 2, "Dark", 70523)
        self.later(60)
        self.sync()
        self.assertEqual(sorted(linked.items.values_list("title__name", flat=True)), ["Arrival"])
        private = WatchList.objects.get(profile=self.profile, name="Favourites", is_shared=False)
        self.assertEqual(sorted(private.items.values_list("title__name", flat=True)), ["Arrival", "Dark"])

    def test_a_check_or_add_that_never_finished_stops_the_waiting(self):
        self.choose("watchlist")
        self.account.refresh_from_db()
        self.account.wetrakr_pull_preview = {"status": "applying", "options": ["watchlist"],
                                             "started": (timezone.now() - timezone.timedelta(minutes=11)).isoformat()}
        self.account.save()
        page = self.client.get(reverse("wetrakr_pull")).content.decode()
        self.assertNotIn('hx-trigger="every 2s"', page)
        self.assertIn("could not be read just now", page)
        self.account.wetrakr_pull_preview = {**self.account.wetrakr_pull_preview, "started": timezone.now().isoformat()}
        self.account.save()
        self.assertIn('hx-trigger="every 2s"', self.client.get(reverse("wetrakr_pull")).content.decode())

    def test_the_get_mark_survives_a_history_sync_that_was_already_running(self):
        self.sync()  # the first (old) history read
        real = tasks.wetrakr.upsert_history_items

        def written_meanwhile(profile, items, **kwargs):
            # Get from WeTrakr saves its mark while the history sync runs.
            tasks._save_pull_state(ExternalAccount.objects.get(pk=self.account.pk), {"since": "meanwhile"})
            return real(profile, items, **kwargs)

        self.later(600)
        with mock.patch.object(tasks.wetrakr, "upsert_history_items", side_effect=written_meanwhile):
            self.sync()
        self.account.refresh_from_db()
        self.assertEqual(self.account.wetrakr_sync_state.get("pull"), {"since": "meanwhile"})
        self.assertTrue(self.account.wetrakr_sync_state.get("journal_mark"))
