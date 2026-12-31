"""0.219.3 (wrapped-prompt.md Parts 3 and 4, mockup 64): the story, the new
picture and the share popup. Nothing is made, posted or shared until the
person presses a button."""
from datetime import date
from unittest import mock

from django.contrib.auth.models import User
from django.urls import reverse

from .models import Profile, WatchEvent, WrappedReport
from .tests_wrapped_0219 import Base, local
from .wrapped import page, picture, story

ORDER = ["opening", "time", "top", "next", "first", "best_day", "run", "home", "badges", "last"]


def _fake_png(template_name, context, fmt="portrait", full_page=False):
    from .wrapped import render

    token = "S" * 32
    path = render.generated_dir() / f"{token}.png"
    path.write_bytes(b"\x89PNG fake")
    return token, path


class StoryBase(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        for d in range(1, 6):
            self.watch(local(2025, 3, d, 20))
        self.watch(local(2025, 3, 6, 20))
        self.watch(local(2025, 3, 6, 21))
        self.watch(local(2025, 3, 7, 21), title=self.movie)
        self.watch(local(2025, 4, 2, 21), title=self.movie)

    def cards(self, period, household=None):
        data = page.page_data(self.profile, period, today=date(2026, 6, 1))
        return story.cards(self.profile, period, data, household)

    def html(self, url):
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()


class StoryCardsTests(StoryBase):
    def test_the_year_keeps_the_order_and_leaves_out_cards_without_data(self):
        kinds = [c["kind"] for c in self.cards(page.Period(page.YEAR, 2025))]
        self.assertEqual(kinds, [k for k in ORDER if k in kinds])
        self.assertEqual(kinds[0], "opening")
        self.assertEqual(kinds[-1], "last")
        self.assertLessEqual(len(kinds), 10)
        self.assertNotIn("home", kinds)  # watched alone: no household card
        self.assertIn("run", kinds)  # March 1 to 7
        self.assertEqual([c["n"] for c in self.cards(page.Period(page.YEAR, 2025))], list(range(1, len(kinds) + 1)))

    def test_a_month_has_at_most_six_cards(self):
        cards = self.cards(page.Period(page.MONTH, 2025, 3))
        self.assertLessEqual(len(cards), 6)
        self.assertTrue({c["kind"] for c in cards} <= set(story.MONTH_KINDS))
        self.assertEqual(cards[-1]["text"], cards[-1]["text"].split(" See you")[0])  # no "See you in" for a month

    def test_no_plays_no_story(self):
        self.assertEqual(self.cards(page.Period(page.MONTH, 2025, 8)), [])
        html = self.html(reverse("wrapped_month", args=[2025, 8]))
        self.assertNotIn("data-story", html)
        self.assertNotIn("js/wrapped-story", html)

    def test_the_number_one_and_the_next_ones(self):
        cards = {c["kind"]: c for c in self.cards(page.Period(page.YEAR, 2025))}
        self.assertEqual(cards["top"]["name"], "Kestrel Point")
        self.assertEqual(cards["top"]["text"], "7 episodes, 5 hours")
        self.assertEqual([r["name"] for r in cards["next"]["rows"]], ["Glass Harbour"])
        self.assertEqual(cards["next"]["rows"][0]["hours"], "3 h")

    def test_the_longest_run_uses_whole_month_names(self):
        run = {c["kind"]: c for c in self.cards(page.Period(page.YEAR, 2025))}["run"]
        self.assertEqual(run["name"], "7 days in a row")
        self.assertEqual(run["text"], "From March 1 to March 7")

    def test_the_best_day_needs_two_plays(self):
        best = {c["kind"]: c for c in self.cards(page.Period(page.YEAR, 2025))}["best_day"]
        self.assertEqual(best["label"], "March 6")
        self.assertEqual(best["big"], "2")
        self.assertTrue(best["text"].startswith("episodes in one day."))

    def test_the_last_card_says_see_you_next_year_and_offers_share(self):
        last = self.cards(page.Period(page.YEAR, 2025))[-1]
        self.assertEqual(last["label"], "Last one of the year")
        self.assertEqual(last["name"], "Glass Harbour")
        self.assertTrue(last["text"].endswith("See you in 2026."))
        self.assertEqual(last["share"], "Share your year")

    def test_the_household_card_says_where_you_came(self):
        other_user = User.objects.create_user("w2193b", password="pw-for-tests-only")
        other = Profile.objects.create(user=other_user, display_name="Nik", timezone="America/Los_Angeles")
        for d in range(1, 30):
            WatchEvent.objects.create(profile=other, title=self.movie, watched_at=local(2025, 5, d, 20))
        period = page.Period(page.YEAR, 2025)
        house = page.household(self.profile, period, date(2026, 6, 1))
        home = {c["kind"]: c for c in self.cards(period, house)}["home"]
        self.assertEqual(home["big"], "2nd")
        self.assertEqual([w["profile"].display_name for w in home["who"]], ["Nik", "Ana"])


class TimeCardTests(StoryBase):
    def card(self, minutes, days):
        return story._time(page.Period(page.YEAR, 2026), {"minutes": minutes, "days": days})

    def test_days_hours_and_one_day_in_every_n(self):
        card = self.card(46 * 1440 + 16 * 60, 365)  # mockup 64
        self.assertEqual(card["big"], "46")
        self.assertEqual(card["text"], "days and 16 hours. That's one day in every eight.")
        self.assertEqual(sum(card["grid"]), 10)  # every eighth of 80 dots

    def test_less_than_a_day_says_hours_or_minutes(self):
        self.assertEqual((self.card(150, 31)["big"], self.card(150, 31)["text"]), ("2", "hours."))
        self.assertEqual((self.card(40, 31)["big"], self.card(40, 31)["text"]), ("40", "minutes."))
        self.assertNotIn("grid", self.card(150, 31))


class StoryPageTests(StoryBase):
    def test_the_page_has_play_your_year_and_the_story_as_text(self):
        html = self.html(reverse("wrapped_year", args=[2025]))
        self.assertIn("data-story-open", html)
        self.assertIn("Play your year", html)
        self.assertIn("js/wrapped-story", html)
        self.assertIn('<dialog class="wst"', html)
        # Screen readers get every card as one list.
        self.assertIn("<li>Your number one: Kestrel Point, 7 episodes, 5 hours.</li>", html)
        # Pictures wait in data-src until their card (or the one before) shows.
        story_part = html.split('<dialog class="wst"', 1)[1].split("</dialog>", 1)[0]
        self.assertNotIn(' src="', story_part)

    def test_the_month_says_play_your_month(self):
        self.assertIn("Play your month", self.html(reverse("wrapped_month", args=[2025, 3])))


class PictureAndPopupTests(StoryBase):
    def test_the_popup_has_size_options_copy_and_download(self):
        html = self.html(reverse("wrapped_year", args=[2025]))
        for text in ("Share your year", 'name="wpg-fmt"', 'value="story"', "My name", "Hours and titles", "Number one",
                     "Other favourites", "Personality", "Longest streak", 'data-act="copy"', 'data-act="download"'):
            self.assertIn(text, html)
        # The phone's own share menu stays hidden until the browser has one.
        self.assertRegex(html, r'data-act="share" hidden')

    def test_opening_the_page_makes_and_sends_nothing(self):
        with mock.patch("requests.post") as post, mock.patch("requests.get") as get:
            self.html(reverse("wrapped_year", args=[2025]))
            self.html(reverse("wrapped_year_frame", args=[2025]) + "?fmt=story&hide=name")
            self.html(reverse("wrapped_all_time_frame"))
        post.assert_not_called()
        self.assertFalse(any("discord" in str(c) for c in get.call_args_list))
        self.assertFalse(WrappedReport.objects.exists())

    def test_the_frame_draws_the_new_picture(self):
        html = self.html(reverse("wrapped_year_frame", args=[2025]) + "?fmt=portrait&hide=")
        self.assertIn("SPOOL", html)
        self.assertIn("2025", html)
        self.assertIn("Kestrel Point", html)
        self.assertIn("Ana", html)
        off = self.html(reverse("wrapped_year_frame", args=[2025]) + "?fmt=portrait&hide=name,top")
        self.assertNotIn(">Ana<", off)

    def test_a_picture_is_reused_only_with_the_same_size_and_options(self):
        since = date(2025, 1, 1)
        base = dict(profile=self.profile, kind="yearly", period_label="2025", since=since, until=date(2026, 1, 1))
        WrappedReport.objects.create(**base, template_name="portrait", token="a" * 32)  # the older design
        resp = self.client.get(reverse("wrapped_year", args=[2025]) + "?fmt=portrait&hide=")
        self.assertIsNone(resp.context["share"]["report"])
        made = WrappedReport.objects.create(**base, template_name="portrait-0", token="b" * 32)
        resp = self.client.get(reverse("wrapped_year", args=[2025]) + "?fmt=portrait&hide=")
        self.assertEqual(resp.context["share"]["report"], made)
        resp = self.client.get(reverse("wrapped_year", args=[2025]) + "?fmt=portrait&hide=name")
        self.assertIsNone(resp.context["share"]["report"])

    def test_saved_as_names_the_size_and_what_was_left_off(self):
        self.assertEqual(picture.saved_as("portrait", set()), "portrait-0")
        self.assertEqual(picture.saved_as("story", {"name", "top"}), "story-5")
        self.assertLessEqual(len(picture.saved_as("portrait", set(picture.KEYS))), 20)

    @mock.patch("tracker.wrapped.render.render_png", side_effect=_fake_png)
    def test_a_scheduled_recap_uses_the_saved_options_and_the_new_picture(self, render_png):
        from .wrapped import service

        self.profile.wrapped_hidden_stats = ["name", "split"]
        self.profile.save(update_fields=["wrapped_hidden_stats"])
        report = service.generate(self.profile, "yearly", 2025, deliver=False)
        self.assertEqual(report.status, "success")
        self.assertEqual(report.template_name, "portrait-3")  # 0.219.4: the old "split" now hides "Hours and titles"
        self.assertEqual(render_png.call_args.args[0], "share")
        self.assertEqual(render_png.call_args.args[1]["name"], "")

    @mock.patch("tracker.wrapped.render.render_png", side_effect=_fake_png)
    def test_the_picture_needs_the_button_and_posts_nowhere_without_the_switch(self, _render):
        from .wrapped import service

        self.profile.wrapped_webhook_url = "https://discord.com/api/webhooks/1/abc"
        self.profile.wrapped_discord_enabled = False
        self.profile.save()
        with mock.patch("tracker.wrapped.service.requests.post") as post:
            resp = self.client.post(reverse("wrapped_create"), {"kind": "yearly", "year": 2025, "fmt": "story", "hide": ""},
                                    HTTP_ACCEPT="application/json")
            service.generate(self.profile, "yearly", 2025, deliver=True)
        self.assertTrue(resp.json()["ok"])
        post.assert_not_called()

    def test_settings_lists_the_pictures_options(self):
        html = self.html(reverse("settings") + "?tab=wrapped")
        for key, label in picture.SHOW:
            self.assertIn(f"wrapped_show_{key}", html)
            self.assertIn(label, html)


class PictureChoicesStayOffTests(StoryBase):
    """0.219.4: what was turned off for the picture stays off."""

    def test_older_saved_choices_read_as_the_nearest_new_ones(self):
        self.profile.wrapped_hidden_stats = ["top_titles", "split", "first_last", "name"]
        self.profile.save(update_fields=["wrapped_hidden_stats"])
        self.assertEqual(picture.hidden_from_profile(self.profile), {"top", "favourites", "hours", "name"})
        ctx, _has = picture.context(self.profile, page.Period(page.YEAR, 2025), inline=False)
        self.assertIsNone(ctx["top"])
        self.assertEqual(ctx["posters"], [])
        self.assertEqual(ctx["stats"], [])
        html = self.html(reverse("settings") + "?tab=wrapped")
        self.assertNotIn('name="wrapped_show_top" class="checkbox checkbox-primary checkbox-sm" checked', html)
        self.assertIn('name="wrapped_show_personality" class="checkbox checkbox-primary checkbox-sm" checked', html)

    def test_no_number_one_backdrop_when_number_one_is_off(self):
        period = page.Period(page.YEAR, 2025)
        data = page.page_data(self.profile, period)
        data["hero"]["top5"][0]["backdrop"] = "https://image.tmdb.org/t/p/original/one.jpg"
        data["hero"]["backdrop"] = "https://image.tmdb.org/t/p/original/one.jpg"
        with mock.patch.object(page, "page_data", return_value=data):
            on, _ = picture.context(self.profile, period, hidden=set(), inline=False)
            off, _ = picture.context(self.profile, period, hidden={"top"}, inline=False)
        self.assertIn("one.jpg", on["backdrop"])
        self.assertEqual(off["backdrop"], "")

    def test_the_buttons_never_keep_a_picture_made_for_older_choices(self):
        js = open("static/js/wrapped-actions.js", encoding="utf-8").read()
        self.assertIn("group.dataset.choice", js)
        self.assertIn("The choices changed", js)
