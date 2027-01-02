"""SPL-68: watches removed on WeTrakr become a question - never a deletion
by itself. Off by default; tied to exactly the removed play (WeTrakr's
play id), never a guess; Keep is not asked again and a kept watch is not
sent back. Every call goes to the fake WeTrakr."""
from django.urls import reverse
from django.utils import timezone

from . import tasks, wetrakr_removed
from .models import PushedItem, WatchEvent
from .tests_wetrakr_statuses_spl66 import StatusBase


class RemovedBase(StatusBase):
    def import_arrival(self, when="2026-12-01T20:00:00Z"):
        play_id = self.fake.add_movie_play("tester", movie_id=1, title="Arrival", tmdb=329865, watched_at=when)
        self.later(60)
        self.sync()
        return play_id

    def ask_on(self):
        return self.client.post(reverse("wetrakr_removed_option"), {"on": "1"})

    def remove_on_wetrakr(self, play_id):
        self.later(600)
        self.fake.delete_play("tester", play_id)
        self.later(60)
        return self.sync()

    def arrival_watches(self):
        return WatchEvent.objects.filter(profile=self.profile, title=self.arrival)


class OffByDefaultTests(RemovedBase):
    def test_nothing_is_asked_or_removed_while_it_is_off(self):
        play_id = self.import_arrival()
        self.sync()
        self.remove_on_wetrakr(play_id)
        self.assertEqual(self.arrival_watches().count(), 1)
        self.assertFalse(PushedItem.objects.filter(kind="removed").exists())
        page = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(page, "Ask about watches removed on WeTrakr")
        self.assertNotContains(page, "removed on WeTrakr. Nothing is removed here")


class AskTests(RemovedBase):
    def test_a_removed_watch_is_asked_about_and_kept_until_a_click(self):
        play_id = self.import_arrival()
        self.assertEqual(self.arrival_watches().get().wetrakr_play_id, play_id)
        self.ask_on()
        self.sync()
        self.remove_on_wetrakr(play_id)
        self.assertEqual(self.arrival_watches().count(), 1)  # nothing deleted by itself
        self.assertContains(self.client.get(reverse("settings") + "?tab=connected_apps"),
                            "1 watch was removed on WeTrakr")
        page = self.client.get(reverse("wetrakr_removed"))
        self.assertContains(page, "Arrival")
        self.assertContains(page, "Remove here too")
        self.assertContains(page, "Keep in Spool")

    def test_remove_here_too_removes_only_that_watch(self):
        first = self.import_arrival("2026-11-01T20:00:00Z")
        self.import_arrival("2026-12-01T20:00:00Z")  # a rewatch, still on WeTrakr
        self.ask_on()
        self.sync()
        self.remove_on_wetrakr(first)
        [(_q, event)] = wetrakr_removed.pending(self.profile)
        self.assertEqual(event.wetrakr_play_id, first)
        self.client.post(reverse("wetrakr_removed_decide"), {"event": event.id, "action": "remove"})
        remaining = list(self.arrival_watches())
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].watched_at.month, 12)
        self.assertEqual(wetrakr_removed.pending(self.profile), [])

    def test_keep_is_not_asked_again_and_is_not_sent_back(self):
        play_id = self.import_arrival()
        self.send_on(direction="both")
        self.ask_on()
        self.sync()
        self.remove_on_wetrakr(play_id)
        self.assertEqual(len(wetrakr_removed.pending(self.profile)), 1)
        self.client.post(reverse("wetrakr_removed_decide"), {"all": "1", "action": "keep"})
        self.assertEqual(wetrakr_removed.pending(self.profile), [])
        posts = len(self.fake.tracking_posts)
        self.later(600)
        self.sync()
        self.later(600)
        self.sync()
        # the same removal read again (the journal's overlap): still not asked
        wetrakr_removed.note_removed(self.profile, self.fake.journal["tester"])
        self.assertEqual(wetrakr_removed.pending(self.profile), [])
        self.assertTrue(self.arrival_watches().exists())
        sent_movies = [m for _u, b in self.fake.tracking_posts[posts:] for m in b.get("movies") or []]
        self.assertEqual(sent_movies, [])


class ExactMatchTests(RemovedBase):
    def test_watches_synced_before_get_their_play_id_when_switched_on(self):
        play_id = self.import_arrival()
        self.arrival_watches().update(wetrakr_play_id="")  # as before this version
        reads = len(self.fake.calls)
        self.ask_on()
        compact = [p for _m, p in self.fake.calls[reads:] if p.startswith("/sync/tracking/watched/history/")]
        self.assertEqual(len(compact), 2)  # one page each for movies and episodes
        self.assertEqual(self.arrival_watches().get().wetrakr_play_id, play_id)
        self.remove_on_wetrakr(play_id)
        self.assertEqual(len(wetrakr_removed.pending(self.profile)), 1)

    def test_a_watch_that_never_came_from_or_went_to_wetrakr_is_never_asked_about(self):
        play_id = self.import_arrival()
        mine = WatchEvent.objects.create(profile=self.profile, title=self.dark, watched_at=timezone.now())
        self.arrival_watches().update(wetrakr_play_id="", source="")  # not linked any more
        self.ask_on()
        self.remove_on_wetrakr(play_id)
        self.assertEqual(wetrakr_removed.pending(self.profile), [])
        self.assertEqual(WatchEvent.objects.filter(pk=mine.pk).count(), 1)

    def test_a_sent_watch_takes_its_play_id_from_the_answer(self):
        self.send_on(direction="both")
        self.ask_on()
        mine = WatchEvent.objects.create(profile=self.profile, title=self.arrival,
                                         watched_at=timezone.now() - timezone.timedelta(days=1))
        self.sync()
        mine.refresh_from_db()
        self.assertTrue(mine.wetrakr_play_id)
        self.remove_on_wetrakr(mine.wetrakr_play_id)
        [(_q, event)] = wetrakr_removed.pending(self.profile)
        self.assertEqual(event.pk, mine.pk)

    def test_watches_sent_together_get_their_play_ids_from_the_next_sync(self):
        # WeTrakr's real answer names only play_id (0.220.1), so with two
        # watches sent in one request neither can be told apart by the
        # answer: the next sync reads them back and gives each its own.
        from .models import MediaType, Title

        heat = Title.objects.create(media_type=MediaType.MOVIE, name="Heat", year=1995, external_ids={"tmdb": "949", "tmdb_kind": "movie"})
        self.send_on(direction="both")
        self.ask_on()
        day = timezone.now() - timezone.timedelta(days=1)
        a = WatchEvent.objects.create(profile=self.profile, title=self.arrival, watched_at=day.replace(microsecond=0))
        b = WatchEvent.objects.create(profile=self.profile, title=heat, watched_at=(day - timezone.timedelta(hours=3)).replace(microsecond=0))
        self.sync()
        a.refresh_from_db(), b.refresh_from_db()
        self.assertEqual((a.wetrakr_play_id, b.wetrakr_play_id), ("", ""))  # never a guess
        self.later(60)
        self.sync()
        a.refresh_from_db(), b.refresh_from_db()
        self.assertTrue(a.wetrakr_play_id and b.wetrakr_play_id)
        self.assertNotEqual(a.wetrakr_play_id, b.wetrakr_play_id)

    def test_turning_it_off_hides_the_questions(self):
        play_id = self.import_arrival()
        self.ask_on()
        self.remove_on_wetrakr(play_id)
        self.client.post(reverse("wetrakr_removed_option"), {"on": "0"})
        self.assertNotContains(self.client.get(reverse("wetrakr_removed")), "Remove here too")
        self.assertTrue(self.arrival_watches().exists())
        self.assertEqual(tasks.wetrakr_map_play_ids(self.profile.id), 0)


class SentWatchComesBackOnceTests(RemovedBase):
    """Found while building SPL-68: WeTrakr keeps a sent watch to the
    millisecond, Spool to the microsecond, so with Both ways the next pull
    took the sent play for a new one and made a second watch."""

    def test_a_watch_sent_with_both_ways_is_not_imported_back_as_a_second_watch(self):
        self.send_on(direction="both")
        WatchEvent.objects.create(profile=self.profile, title=self.arrival,
                                  watched_at=timezone.now().replace(microsecond=123456) - timezone.timedelta(days=1))
        self.sync()
        self.later(600)
        self.sync()
        self.later(600)
        self.sync()
        self.assertEqual(self.arrival_watches().count(), 1)


class SameMomentPlaysTests(RemovedBase):
    """Episodes marked watched together share one moment; the answer's plays
    are matched to a watch only when that is unambiguous, never in order."""

    def test_plays_at_one_moment_are_never_given_to_the_wrong_episode(self):
        from . import wetrakr_push
        from .models import Episode

        when = timezone.now().replace(microsecond=0) - timezone.timedelta(days=1)
        one = WatchEvent.objects.create(profile=self.profile, title=self.dark, watched_at=when,
                                        episode=Episode.objects.create(title=self.dark, season=1, episode=1))
        two = WatchEvent.objects.create(profile=self.profile, title=self.dark, watched_at=when,
                                        episode=Episode.objects.create(title=self.dark, season=1, episode=2))
        stamp = when.isoformat().replace("+00:00", "Z")
        answer = {"added": {"plays": [{"type": "episode", "play_id": "p-two", "watched_at": stamp},
                                      {"type": "episode", "play_id": "p-one", "watched_at": stamp}]}}
        wetrakr_push.remember_play_ids([one, two], answer)
        one.refresh_from_db()
        two.refresh_from_db()
        self.assertEqual((one.wetrakr_play_id, two.wetrakr_play_id), ("", ""))

    def test_the_next_read_gives_each_episode_its_own_play(self):
        from .models import Episode

        self.send_on(direction="both")
        when = timezone.now().replace(microsecond=0) - timezone.timedelta(days=1)
        events = [WatchEvent.objects.create(profile=self.profile, title=self.dark, watched_at=when,
                                            episode=Episode.objects.create(title=self.dark, season=1, episode=n))
                  for n in (1, 2)]
        self.sync()
        self.later(600)
        self.sync()
        on_wetrakr = {p["number"]: p["play_id"] for p in self.fake.plays["tester"] if p["kind"] == "episode"}
        for event in events:
            event.refresh_from_db()
            self.assertEqual(event.wetrakr_play_id, on_wetrakr[event.episode.episode])
        self.assertEqual(WatchEvent.objects.filter(profile=self.profile, title=self.dark).count(), 2)
