"""SPL-67 step 1: Continue watching (where a movie or episode was left
halfway) kept the same in Spool and WeTrakr - per person, off by default,
each direction its own reviewed switch, the newest position wins, nothing
goes back and forth, and a position never adds a watch or changes a status.
Every call goes to the fake WeTrakr."""
from django.utils import timezone

from .models import Episode, PushedItem, WatchEvent, WatchProgress
from .tests_wetrakr_statuses_spl66 import StatusBase

S = WatchProgress.Status


class ProgressBase(StatusBase):
    def setUp(self):
        super().setUp()
        self.arrival.runtime_minutes = 100  # 6000 s, so a percent is easy to read
        self.arrival.save()

    def get_on(self, mode="keep"):
        self.choose("progress", mode=mode)
        preview = self.check()["preview"]
        self.confirm()
        self.account.refresh_from_db()
        return preview

    def send_on(self, direction="push"):
        self.account.refresh_from_db()
        self.account.sync_direction = direction
        self.account.push_confirmed_at = timezone.now()
        self.account.push_options = self.account.push_options_confirmed = ["progress"]
        self.account.save()

    def left_in_spool(self, title, seconds, episode=None, duration=None):
        row, _ = WatchProgress.objects.update_or_create(
            profile=self.profile, title=title,
            defaults={"status": S.WATCHING, "position_seconds": seconds, "current_episode": episode,
                      "duration_seconds": duration, "last_activity_at": timezone.now()},
        )
        return row

    def left_on_wetrakr_arrival(self, progress=40, at=None):
        return self.fake.set_playback("tester", kind="movie", title_id=1, title="Arrival", tmdb=329865,
                                      progress=progress, runtime=6000, at=at)

    def left_on_wetrakr_dark(self, season=1, number=3, progress=25, at=None):
        return self.fake.set_playback("tester", kind="episode", title_id=2, title="Dark", tmdb=70523,
                                      season=season, number=number, progress=progress, runtime=3600, at=at)

    def row(self, title):
        return WatchProgress.objects.filter(profile=self.profile, title=title).first()

    def playing_reads(self, paths):
        return [p for p in paths if p.startswith("/sync/tracking/playing/")]

    def paused_posts(self):
        out = []
        for _user, body in self.fake.tracking_posts:
            movies = [m for m in body.get("movies") or [] if m.get("status") == "paused"]
            shows = [s for s in body.get("shows") or [] if s.get("seasons") and not s.get("status")]
            if movies or shows:
                out.append({"movies": movies, "shows": shows})
        return out


class OffByDefaultTests(ProgressBase):
    def test_nothing_is_read_sent_or_moved_until_switched_on(self):
        self.account.sync_direction = "both"
        self.account.push_confirmed_at = timezone.now()
        self.account.save()
        self.left_in_spool(self.arrival, 1200)
        self.left_on_wetrakr_dark()
        paths = self.sync()
        self.later()
        paths += self.sync()
        self.assertEqual(self.playing_reads(paths), [])
        self.assertEqual(self.paused_posts(), [])
        self.assertIsNone(self.row(self.dark))
        self.assertEqual(self.row(self.arrival).position_seconds, 1200)


class GetTests(ProgressBase):
    def test_the_preview_shows_what_would_move_and_confirm_puts_it_on_continue_watching(self):
        self.left_on_wetrakr_arrival(progress=40)
        self.left_on_wetrakr_dark(progress=25)
        preview = self.get_on(mode="once")
        self.assertEqual(preview["progress"]["new"], 2)
        self.assertIn("Arrival: 40%", preview["progress"]["samples"])
        self.assertIn("Dark S1E3: 25%", preview["progress"]["samples"])
        arrival = self.row(self.arrival)
        self.assertEqual((arrival.status, arrival.position_seconds, arrival.duration_seconds), (S.WATCHING, 2400, 6000))
        dark = self.row(self.dark)
        self.assertEqual((dark.current_episode.season, dark.current_episode.episode), (1, 3))
        self.assertEqual(dark.position_seconds, 900)
        self.assertFalse(WatchEvent.objects.filter(profile=self.profile).exists())  # never a watch

    def test_keep_in_sync_reads_the_playing_list_only_when_it_moved(self):
        self.get_on()
        self.later()
        self.sync()  # the first sync after the confirm reads it once, to note where it stands
        self.later()
        self.assertEqual(self.playing_reads(self.sync()), [])
        self.left_on_wetrakr_arrival(progress=55)
        self.later()
        self.assertEqual(len(self.playing_reads(self.sync())), 2)
        self.assertEqual(self.row(self.arrival).position_seconds, 3300)
        self.later()
        self.assertEqual(self.playing_reads(self.sync()), [])

    def test_the_newest_position_wins(self):
        self.get_on()
        self.left_on_wetrakr_arrival(progress=30)
        self.later(60)
        self.left_in_spool(self.arrival, 4200)  # 70%, later in Spool
        self.sync()
        self.assertEqual(self.row(self.arrival).position_seconds, 4200)
        self.later(60)
        self.left_on_wetrakr_arrival(progress=10)  # later on WeTrakr
        self.later(60)
        self.sync()
        self.assertEqual(self.row(self.arrival).position_seconds, 600)

    def test_a_title_finished_in_spool_after_it_was_left_there_is_not_brought_back(self):
        self.get_on()
        self.left_on_wetrakr_arrival(progress=40)
        self.later(60)
        WatchEvent.objects.create(profile=self.profile, title=self.arrival, watched_at=timezone.now())
        self.later(60)
        self.sync()
        self.assertIsNone(self.row(self.arrival))

    def test_dropped_on_hold_and_finished_titles_are_left_out_and_keep_their_status(self):
        self.progress(self.dark, S.ON_HOLD)
        self.progress(self.arrival, S.COMPLETED)
        self.left_on_wetrakr_arrival()
        self.left_on_wetrakr_dark()
        preview = self.get_on()
        self.assertEqual(preview["progress"]["left_out"], 2)
        self.assertEqual(self.status(self.dark), S.ON_HOLD)
        self.assertEqual(self.status(self.arrival), S.COMPLETED)
        self.assertEqual(self.row(self.dark).position_seconds, 0)

    def test_a_title_spool_does_not_have_is_left_out(self):
        self.fake.set_playback("tester", kind="movie", title_id=9, title="Nobody Has It", tmdb=999999, progress=50)
        preview = self.get_on()
        self.assertEqual(preview["progress"]["unknown"], 1)
        self.assertEqual(WatchProgress.objects.filter(profile=self.profile).count(), 0)

    def test_a_position_cleared_in_spool_does_not_come_back_while_wetrakr_keeps_the_same(self):
        self.left_on_wetrakr_arrival(progress=40)
        self.get_on()
        self.row(self.arrival).delete()
        self.later()
        self.fake.set_playback("tester", kind="episode", title_id=2, title="Dark", tmdb=70523, season=1, number=1,
                               progress=20, runtime=3600)  # moves the playing list
        self.later()
        self.sync()
        self.assertIsNone(self.row(self.arrival))
        self.assertIsNotNone(self.row(self.dark))

    def test_only_the_newest_episode_of_a_show_is_taken(self):
        self.left_on_wetrakr_dark(season=1, number=2, progress=50, at=self.now[0] - 600)
        self.left_on_wetrakr_dark(season=1, number=5, progress=10)
        self.get_on()
        dark = self.row(self.dark)
        self.assertEqual(dark.current_episode.episode, 5)


class SendTests(ProgressBase):
    def test_a_movie_and_an_episode_are_sent_as_wetrakr_documents_them(self):
        self.send_on()
        self.left_in_spool(self.arrival, 2700)  # 45%
        episode = Episode.objects.create(title=self.dark, season=2, episode=4, runtime_minutes=60)
        self.left_in_spool(self.dark, 1800, episode=episode)  # 50%
        self.sync()
        [post] = self.paused_posts()
        [movie] = post["movies"]
        self.assertEqual((movie["ids"]["tmdb"], movie["status"], movie["progress"]), (329865, "paused", 45.0))
        self.assertIn("paused_at", movie)
        [show] = post["shows"]
        self.assertNotIn("status", show)  # paused on a show would mean On hold
        self.assertEqual(show["seasons"][0]["number"], 2)
        [ep] = show["seasons"][0]["episodes"]
        self.assertEqual((ep["number"], ep["status"], ep["progress"]), (4, "paused", 50.0))
        self.assertEqual(self.fake.playback_of("tester", ("movie", "tmdb329865"))["progress"], 45.0)
        self.assertEqual(self.fake.playback_of("tester", ("episode", 2, 2, 4))["progress"], 50.0)
        self.assertIsNone(self.fake.status_of("tester", 2))

    def test_what_comes_back_rounded_is_not_taken_for_a_new_position(self):
        self.send_on(direction="both")
        self.get_on()
        self.send_on(direction="both")
        self.left_in_spool(self.arrival, 2538)  # 42.3%; WeTrakr answers 42
        for _ in range(3):
            self.sync()
            self.later(120)
        self.assertEqual(len(self.paused_posts()), 1)
        self.assertEqual(self.row(self.arrival).position_seconds, 2538)

    def test_many_pauses_between_syncs_are_one_request(self):
        self.send_on()
        for seconds in range(100, 2100, 100):  # twenty pauses
            self.left_in_spool(self.arrival, seconds)
        before = len(self.fake.calls)
        self.sync()
        writes = [c for c in self.fake.calls[before:] if c[0] == "POST"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(self.fake.playback_of("tester", ("movie", "tmdb329865"))["progress"], round(2000 / 60, 1))
        self.later()
        self.sync()
        self.assertEqual(len(self.paused_posts()), 1)  # nothing new: nothing sent

    def test_nothing_without_a_length_or_a_position_is_sent(self):
        self.send_on()
        self.arrival.runtime_minutes = None
        self.arrival.save()
        self.left_in_spool(self.arrival, 1200)
        self.left_in_spool(self.dark, 0, episode=Episode.objects.create(title=self.dark, season=1, episode=1))
        self.sync()
        self.assertEqual(self.paused_posts(), [])

    def test_a_title_already_watched_on_wetrakr_is_not_sent_again_and_again(self):
        self.send_on()
        self.fake.add_movie_play("tester", movie_id=1, title="Arrival", tmdb=329865)
        self.left_in_spool(self.arrival, 1200)
        self.sync()
        self.later()
        self.sync()
        self.assertEqual(len(self.paused_posts()), 1)
        item = PushedItem.objects.get(profile=self.profile, kind="progress")
        self.assertIn("Already watched", item.detail)

    def test_an_episode_of_a_show_wetrakr_does_not_know_is_marked_not_found(self):
        self.send_on()
        self.fake.known_shows.clear()  # WeTrakr answers it under notFound.episodes, as its docs say
        episode = Episode.objects.create(title=self.dark, season=2, episode=4, runtime_minutes=60)
        self.left_in_spool(self.dark, 1800, episode=episode)
        self.sync()
        item = PushedItem.objects.get(profile=self.profile, kind="progress")
        self.assertEqual(item.status, "not_found")

    def test_the_daily_limit_leaves_it_for_the_next_sync(self):
        self.send_on()
        self.left_in_spool(self.arrival, 1200)
        self.fake.used_today["tester"] = self.fake.user_quota
        self.sync()
        self.assertIsNone(self.fake.playback_of("tester", ("movie", "tmdb329865")))
        self.assertFalse(PushedItem.objects.filter(profile=self.profile, kind="progress").exists())
        self.fake.used_today["tester"] = 0
        self.later(86400)  # WeTrakr's daily reset
        self.sync()
        self.assertEqual(self.fake.playback_of("tester", ("movie", "tmdb329865"))["progress"], 20.0)
