"""0.215.1: a removed title's saved poster in lists, History and Home."""

import datetime
import shutil
import tempfile

from django.utils import timezone

from . import tmdb_copies
from .integrations import tmdb
from .models import Title
from .tests_tmdb_copies_0215 import SHOW_ID, CopiesBase

TMDB_POSTER = "https://image.tmdb.org/t/p/w500/poster.jpg"
SAVED_POSTER = f"/media/tmdb_saved/tv/{SHOW_ID}/poster.jpg"


class RemovedTitlePosterTests(CopiesBase):
    def setUp(self):
        super().setUp()
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        media = self.settings(MEDIA_ROOT=folder)
        media.enable()
        self.addCleanup(media.disable)

    def remove(self):
        """Two real 404 days, so the title is marked removed the normal way."""
        self.fake.state = "gone"
        tmdb_copies.check_title(self.show, timezone.now() - datetime.timedelta(days=1))
        tmdb_copies.check_title(self.show)
        self.show.refresh_from_db()
        self.assertIsNotNone(self.show.tmdb_removed_on)

    def test_a_removed_title_uses_its_saved_poster_everywhere(self):
        self.build()
        self.remove()
        self.assertEqual(self.show.poster_url, SAVED_POSTER)

    def test_without_a_copy_the_poster_stays_tmdbs(self):
        self.remove()
        self.assertEqual(self.show.poster_url, TMDB_POSTER)

    def test_with_the_setting_off_the_poster_stays_tmdbs(self):
        self.build()
        self.switch(False)
        self.remove()
        self.assertEqual(self.show.poster_url, TMDB_POSTER)

    def test_back_on_tmdb_it_uses_tmdbs_poster_again(self):
        self.build()
        self.remove()
        self.fake.state = "live"
        self.assertEqual(tmdb_copies.look_again(self.show), "back")
        self.show.refresh_from_db()
        self.assertEqual(self.show.poster_url, TMDB_POSTER)

    def test_moved_to_a_new_id_it_uses_the_new_ids_poster(self):
        self.build()
        self.remove()
        self.fake.state = "live"
        self.fake.extra["tv/777"] = {
            "id": 777, "name": "One Piece", "first_air_date": "1999-10-20", "poster_path": "/new.jpg",
            "genres": [], "seasons": [], "external_ids": {}, "credits": {"cast": [], "crew": []},
        }
        tmdb_copies.move_to(self.show, "tv", SHOW_ID, 777)
        self.show.refresh_from_db()
        self.assertEqual(self.show.poster_url, f"{tmdb.IMAGE_BASE}/new.jpg")

    def test_the_nightly_run_swaps_titles_removed_before_this_version(self):
        self.build()
        self.mark_removed()  # marked, pictures saved, poster still TMDB's
        tmdb_copies.save_pictures(self.show)
        Title.objects.filter(pk=self.show.pk).update(poster_url=TMDB_POSTER)
        tmdb_copies.nightly(gap=0)
        self.show.refresh_from_db()
        self.assertEqual(self.show.poster_url, SAVED_POSTER)

    def test_a_poster_that_isnt_a_saved_one_is_left_alone(self):
        own = "https://example.org/own.jpg"
        Title.objects.filter(pk=self.show.pk).update(poster_url=own)
        self.show.refresh_from_db()
        self.assertFalse(tmdb_copies.use_tmdb_poster(self.show, "tv", SHOW_ID, "/poster.jpg"))
        self.assertEqual(self.show.poster_url, own)

    def test_lists_show_the_saved_poster(self):
        from django.urls import reverse

        from .models import WatchList, WatchListItem

        self.build()
        self.remove()
        watchlist = WatchList.objects.create(profile=self.profile, name="Later")
        WatchListItem.objects.create(watchlist=watchlist, title=self.show)
        self.client.login(username="copyowner", password="pass12345")
        html = self.client.get(reverse("list_detail", args=[watchlist.pk])).content.decode()
        self.assertIn(SAVED_POSTER, html)
        self.assertNotIn("image.tmdb.org/t/p/w342/poster.jpg", html)
