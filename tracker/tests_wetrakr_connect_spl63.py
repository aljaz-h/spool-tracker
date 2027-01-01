"""SPL-63: connecting WeTrakr with its device sign-in, the backup code box,
token refresh without a redirect address, and "signed out" for good. Every
call goes to a fake WeTrakr (tracker/fake_wetrakr.py), never the real one."""
from unittest import mock

import requests
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from . import tasks
from .fake_wetrakr import FakeWeTrakr
from .integrations import wetrakr
from .models import (
    DataLog,
    ExternalAccount,
    InstanceConfig,
    Notification,
    Profile,
    SyncLog,
)

HX = {"HTTP_HX_REQUEST": "true"}


@override_settings(WETRAKR_CLIENT_ID="fake-client-id", WETRAKR_CLIENT_SECRET="", WETRAKR_REDIRECT_URI="")
class WeTrakrBase(TestCase):
    def setUp(self):
        self.fake = FakeWeTrakr()
        self.now = [1_000_000.0]
        self.fake.clock = lambda: self.now[0]
        self.user = User.objects.create_user("wt", password="pw-for-tests-only")
        self.profile = Profile.objects.create(user=self.user, display_name="Wren")
        self.client.force_login(self.user)
        patcher = mock.patch("tracker.views.time", mock.Mock(time=lambda: self.now[0]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, **extra):
        with self.fake.patched():
            return self.client.post(reverse("wetrakr_device_start"), **{**HX, **extra})

    def poll(self, **extra):
        with self.fake.patched():
            return self.client.post(reverse("wetrakr_device_poll"), **{**HX, **extra})

    def user_code(self):
        return self.client.session["wetrakr_device"]["user_code"]

    def wait(self, seconds):
        self.now[0] += seconds


class DeviceSignInTests(WeTrakrBase):
    def test_connect_shows_a_code_and_open_wetrakr_with_it_filled_in(self):
        resp = self.start()
        code = self.user_code()
        self.assertContains(resp, code)
        self.assertContains(resp, f"https://wetrakr.com/activate?code={code}")
        self.assertContains(resp, 'hx-trigger="every 5s"')
        self.assertFalse(ExternalAccount.objects.exists())

    def test_allow_on_wetrakr_finishes_by_itself(self):
        self.start()
        self.fake.approve(self.user_code())
        self.wait(5)
        resp = self.poll()
        self.assertEqual(resp.status_code, 204)
        self.assertIn("/settings/sync-direction/wetrakr/", resp["HX-Redirect"])
        account = ExternalAccount.objects.get(profile=self.profile, provider="wetrakr")
        self.assertIn(account.get_access_token(), self.fake.access_tokens)
        self.assertEqual(account.redirect_uri, "")
        self.assertNotIn("wetrakr_device", self.client.session)

    def test_waiting_asks_wetrakr_no_faster_than_its_interval(self):
        self.start()
        self.poll()
        self.poll()
        self.assertEqual(self.fake.calls.count(("POST", "/oauth/device/token")), 0)
        self.wait(5)
        resp = self.poll()
        self.assertEqual(self.fake.calls.count(("POST", "/oauth/device/token")), 1)
        self.assertContains(resp, self.user_code())  # still waiting

    def test_slow_down_waits_longer(self):
        self.start()
        self.wait(5)
        self.poll()
        self.fake.device_interval = 10  # WeTrakr now wants longer waits
        self.wait(5)
        self.poll()
        self.assertEqual(self.client.session["wetrakr_device"]["interval"], 10)

    def test_denied_and_expired_say_so_with_try_again(self):
        self.start()
        self.fake.deny(self.user_code())
        self.wait(5)
        resp = self.poll()
        self.assertContains(resp, "Access was denied on WeTrakr.")
        self.assertContains(resp, "Try again")
        self.assertNotContains(resp, "hx-trigger")
        self.start()
        self.wait(601)
        resp = self.poll()
        self.assertContains(resp, "The code expired")
        self.assertFalse(ExternalAccount.objects.exists())
        self.assertTrue(DataLog.objects.filter(provider="wetrakr", status=DataLog.Status.FAILED).exists())

    def test_too_many_codes(self):
        for _ in range(5):
            self.start()
        resp = self.start()
        self.assertContains(resp, "Too many tries")
        self.assertContains(resp, "Try again")

    def test_a_reload_shows_the_same_code(self):
        self.start()
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, self.user_code())
        self.assertContains(resp, "Open WeTrakr")

    def test_cancel(self):
        self.start()
        self.client.post(reverse("wetrakr_device_cancel"), **HX)
        self.assertNotIn("wetrakr_device", self.client.session)

    @override_settings(WETRAKR_CLIENT_ID="")
    def test_not_set_up(self):
        resp = self.start()
        self.assertContains(resp, "set up on this server yet")

    def test_works_without_javascript_too(self):
        with self.fake.patched():
            resp = self.client.post(reverse("wetrakr_device_start"))
        self.assertRedirects(resp, reverse("settings") + "?tab=connected_apps", fetch_redirect_response=False)
        self.fake.approve(self.user_code())
        self.wait(5)
        with self.fake.patched():
            resp = self.client.post(reverse("wetrakr_device_poll"))
        self.assertIn("/settings/sync-direction/wetrakr/", resp["Location"])


OOB = "urn:ietf:wg:oauth:2.0:oob"


class OtherWayTests(WeTrakrBase):
    """The redirect sign-in ("Use the other way") lives only inside the
    device panel, and only one way is ever shown."""

    def page(self):
        return self.client.get(reverse("settings") + "?tab=connected_apps").content.decode()

    def use_oob(self):
        InstanceConfig.objects.update_or_create(pk=1, defaults={"wetrakr_redirect_uri": OOB})

    def other_way(self, **extra):
        return self.client.post(reverse("wetrakr_other_way"), **{**HX, **extra})

    def test_the_plain_row_is_like_the_other_services(self):
        self.use_oob()
        html = self.page()
        self.assertNotIn("redirect instead", html)
        self.assertNotIn("Use the other way", html)
        self.assertNotIn('action="/import/wetrakr/code/"', html)
        self.assertIn(reverse("wetrakr_device_start"), html)

    def test_the_code_panel_offers_the_other_way(self):
        resp = self.start()
        self.assertContains(resp, "Use the other way")
        self.assertContains(resp, f'action="{reverse("wetrakr_other_way")}"')

    def test_a_failed_code_offers_it_next_to_try_again(self):
        self.start()
        self.fake.deny(self.user_code())
        self.wait(5)
        html = self.poll().content.decode()
        self.assertIn("Try again", html)
        self.assertIn("Use the other way", html)
        self.assertLess(html.index("Try again"), html.index("Use the other way"))

    def test_choosing_it_cancels_the_code_and_shows_the_code_box(self):
        self.use_oob()
        self.start()
        code = self.user_code()
        resp = self.other_way()
        self.assertNotIn("wetrakr_device", self.client.session)
        self.assertNotContains(resp, code)
        self.assertNotContains(resp, "hx-trigger")  # no more asking about the old code
        self.assertContains(resp, 'action="/import/wetrakr/code/"')
        self.assertContains(resp, "https://wetrakr.com/oauth/authorize?")
        self.assertNotContains(resp, "Use the other way")
        self.assertEqual(self.client.session["wetrakr_awaiting_code"], OOB)
        # A reload shows the same box, and still only one way.
        html = self.page()
        self.assertEqual(html.count('action="/import/wetrakr/code/"'), 1)
        self.assertNotIn(code, html)

    def test_with_a_normal_redirect_it_shows_only_the_approval_link(self):
        self.start()
        resp = self.other_way()
        self.assertContains(resp, "Open WeTrakr")
        self.assertContains(resp, "https://wetrakr.com/oauth/authorize?")
        self.assertNotContains(resp, 'action="/import/wetrakr/code/"')
        self.assertNotIn("wetrakr_awaiting_code", self.client.session)

    def test_cancel_goes_back_to_the_plain_row(self):
        self.use_oob()
        self.other_way()
        resp = self.client.post(reverse("wetrakr_device_cancel"), **HX)
        self.assertNotContains(resp, "Open WeTrakr")
        for key in ("wetrakr_other_way", "wetrakr_awaiting_code", "wetrakr_oauth_verifier", "wetrakr_device"):
            self.assertNotIn(key, self.client.session)
        self.assertNotIn('action="/import/wetrakr/code/"', self.page())

    def test_connect_again_closes_the_other_way(self):
        self.use_oob()
        self.other_way()
        resp = self.start()
        self.assertContains(resp, self.user_code())
        self.assertNotContains(resp, 'action="/import/wetrakr/code/"')
        self.assertNotIn("wetrakr_other_way", self.client.session)

    def test_a_changed_redirect_uri_drops_the_box(self):
        self.use_oob()
        self.other_way()
        InstanceConfig.objects.filter(pk=1).update(wetrakr_redirect_uri="")
        self.assertNotIn('action="/import/wetrakr/code/"', self.page())
        self.assertNotIn("wetrakr_other_way", self.client.session)

    @override_settings(WETRAKR_CLIENT_ID="")
    def test_not_set_up(self):
        resp = self.other_way()
        self.assertContains(resp, "set up on this server yet")

    def test_a_poll_still_on_its_way_doesnt_undo_the_other_way(self):
        from django.test import Client

        self.use_oob()
        self.start()
        self.wait(5)
        second_tab = Client()
        second_tab.cookies = self.client.cookies

        def wetrakr_answers_while_the_person_switches(device_code, client_id):
            second_tab.post(reverse("wetrakr_other_way"), **HX)
            return 400, {"error": "authorization_pending"}

        with mock.patch("tracker.integrations.wetrakr.poll_device_token",
                        side_effect=wetrakr_answers_while_the_person_switches):
            resp = self.client.post(reverse("wetrakr_device_poll"), **HX)
        self.assertEqual(resp.status_code, 204)
        session = self.client.session
        self.assertNotIn("wetrakr_device", session)
        self.assertIn("wetrakr_other_way", session)
        self.assertIn("wetrakr_oauth_verifier", session)
        self.assertEqual(session["wetrakr_awaiting_code"], OOB)

    def test_works_without_javascript_too(self):
        self.use_oob()
        resp = self.client.post(reverse("wetrakr_other_way"))
        self.assertRedirects(resp, reverse("settings") + "?tab=connected_apps", fetch_redirect_response=False)
        self.assertIn('action="/import/wetrakr/code/"', self.page())
        resp = self.client.post(reverse("wetrakr_paste_code"), {"cancel": "1"})
        self.assertRedirects(resp, reverse("settings") + "?tab=connected_apps", fetch_redirect_response=False)
        self.assertNotIn("wetrakr_other_way", self.client.session)

    def test_signed_out_card_does_the_same(self):
        account = ExternalAccount.objects.create(profile=self.profile, provider="wetrakr")
        account.set_access_token("at-old")
        account.save()
        SyncLog.objects.create(profile=self.profile, provider="wetrakr", status=SyncLog.Status.FAILED,
                               error_message=wetrakr.SIGNED_OUT_MESSAGE)
        self.use_oob()
        html = self.page()
        self.assertIn("Connect again", html)
        self.assertNotIn("Use the other way", html)
        self.start()
        self.assertIn("Use the other way", self.page())
        self.other_way()
        html = self.page()
        self.assertEqual(html.count('action="/import/wetrakr/code/"'), 1)
        self.assertNotIn(self.client.session.get("wetrakr_device", {}).get("user_code", "no-code"), html)


@override_settings(WETRAKR_CLIENT_SECRET="secret-for-tests-only")
class RefusedCodeLogTests(WeTrakrBase):
    """A refused code logs WeTrakr's own error name and message, never the
    code, the verifier, the secret or a token."""

    def last_log(self):
        return DataLog.objects.filter(provider="wetrakr", status=DataLog.Status.FAILED).latest("id").error_message

    def assert_clean(self, message, *secret_values):
        for value in ("secret-for-tests-only", *secret_values):
            self.assertNotIn(value, message)
        self.assertNotIn("Bad Request for url", message)

    def test_a_pasted_code_that_is_refused(self):
        InstanceConfig.objects.update_or_create(pk=1, defaults={"wetrakr_redirect_uri": OOB})
        self.client.post(reverse("wetrakr_other_way"), **HX)
        verifier = self.client.session["wetrakr_oauth_verifier"]
        with self.fake.patched():
            self.client.post(reverse("wetrakr_paste_code"), {"code": "pasted-code-1234"})
        message = self.last_log()
        self.assertIn("HTTP 400 invalid_grant", message)
        self.assertIn("invalid, expired or was already used", message)
        self.assert_clean(message, "pasted-code-1234", verifier)

    def test_a_callback_code_that_is_refused(self):
        self.client.post(reverse("wetrakr_other_way"), **HX)
        state = self.client.session["wetrakr_oauth_state"]
        verifier = self.client.session["wetrakr_oauth_verifier"]
        with self.fake.patched():
            self.client.get(reverse("wetrakr_callback"), {"code": "callback-code-5678", "state": state})
        message = self.last_log()
        self.assertIn("invalid_grant", message)
        self.assert_clean(message, "callback-code-5678", verifier)
        # That approval link is used up: the row is plain again, not a dead link.
        page = self.client.get(reverse("settings") + "?tab=connected_apps").content.decode()
        self.assertNotIn("https://wetrakr.com/oauth/authorize?", page)

    def test_a_device_code_refused_as_a_bad_request(self):
        self.start()
        device_code = self.client.session["wetrakr_device"]["device_code"]
        self.wait(5)
        with mock.patch("tracker.integrations.wetrakr.poll_device_token",
                        return_value=(400, {"error": "INVALID_REQUEST", "message": f"Unknown field near {device_code}"})):
            self.client.post(reverse("wetrakr_device_poll"), **HX)
        message = self.last_log()
        self.assertIn("HTTP 400 INVALID_REQUEST: Unknown field near [hidden]", message)
        self.assert_clean(message, device_code)

    def test_echoed_values_are_hidden(self):
        detail = wetrakr.describe_refusal(400, {"error": "invalid_grant", "error_description": "code abcd-1234 is bad"},
                                          hide=("abcd-1234", None, ""))
        self.assertEqual(detail, "WeTrakr refused it: HTTP 400 invalid_grant: code [hidden] is bad")

    def test_no_answer_at_all(self):
        self.assertEqual(wetrakr.refusal_detail(requests.ConnectionError("boom")),
                         "Couldn't reach WeTrakr (ConnectionError).")


class RefreshTests(WeTrakrBase):
    def connect(self, redirect_uri=""):
        access, refresh = self.fake.sign_in()
        account = ExternalAccount.objects.create(profile=self.profile, provider="wetrakr", redirect_uri=redirect_uri)
        account.set_access_token(access)
        account.set_refresh_token(refresh)
        account.save()
        self.fake.routes[("GET", "/plan-usage")] = lambda fake, user, q, b: (200, {"plan": "free"})
        return account

    def call(self, account):
        def plan():
            account.refresh_from_db()
            return wetrakr.get_plan_usage(account.get_access_token(), "fake-client-id")

        with self.fake.patched():
            return tasks._run_sync(self.profile, "wetrakr", lambda: (0, [plan()["plan"]]))

    def test_a_device_sign_in_keeps_working_after_the_first_refresh(self):
        account = self.connect(redirect_uri="")
        old_refresh = account.get_refresh_token()
        self.fake.expire_access()

        def plan():
            account.refresh_from_db()
            return wetrakr.get_plan_usage(account.get_access_token(), "fake-client-id")

        with self.fake.patched():
            result = tasks._call_with_refresh(account, wetrakr, "fake-client-id", "", plan)
        self.assertEqual(result["plan"], "free")
        account.refresh_from_db()
        self.assertNotEqual(account.get_refresh_token(), old_refresh)

    def test_people_connected_the_old_way_notice_no_change(self):
        account = self.connect(redirect_uri="https://spool.example/import/wetrakr/callback/")
        self.fake.expire_access()
        with self.fake.patched():
            result = tasks._call_with_refresh(
                account, wetrakr, "fake-client-id", "",
                lambda: wetrakr.get_plan_usage(ExternalAccount.objects.get(pk=account.pk).get_access_token(), "fake-client-id"),
            )
        self.assertEqual(result["plan"], "free")

    def test_other_services_still_need_their_redirect_address(self):
        account = ExternalAccount.objects.create(profile=self.profile, provider="trakt", redirect_uri="")
        account.set_refresh_token("rt")
        account.save()
        refresh = mock.Mock()
        self.assertFalse(tasks._refresh_account_token(account, mock.Mock(refresh_access_token=refresh), "id", "secret"))
        refresh.assert_not_called()

    def test_signed_out_for_good_asks_to_connect_again_once(self):
        account = self.connect()
        self.fake.revoke()
        for _ in range(2):
            with self.assertRaises(wetrakr.WeTrakrSignedOut), self.fake.patched():
                tasks._run_sync(self.profile, "wetrakr", lambda: tasks._call_with_refresh(
                    account, wetrakr, "fake-client-id", "",
                    lambda: wetrakr.get_plan_usage(account.get_access_token(), "fake-client-id")))
        log = SyncLog.objects.filter(provider="wetrakr").latest("id")
        self.assertEqual(log.error_message, wetrakr.SIGNED_OUT_MESSAGE)
        self.assertEqual(Notification.objects.filter(profile=self.profile, kind=Notification.Kind.SYNC_FAILED).count(), 1)
        resp = self.client.get(reverse("settings") + "?tab=connected_apps")
        self.assertContains(resp, "WeTrakr signed Spool out")
        self.assertContains(resp, "Connect again")

    def test_connecting_again_keeps_the_account_and_clears_the_notice(self):
        account = self.connect()
        account.sync_direction = "push"
        account.save(update_fields=["sync_direction"])
        SyncLog.objects.create(profile=self.profile, provider="wetrakr", status=SyncLog.Status.FAILED,
                               error_message=wetrakr.SIGNED_OUT_MESSAGE)
        self.start()
        self.fake.approve(self.user_code())
        self.wait(5)
        with mock.patch("tracker.views._dispatch_sync_task_safely"):
            self.poll()
        account.refresh_from_db()
        self.assertEqual(account.sync_direction, "push")
        self.assertEqual(ExternalAccount.objects.filter(provider="wetrakr").count(), 1)
        self.assertIn(account.get_access_token(), self.fake.access_tokens)


class FakeWeTrakrLimitsTests(TestCase):
    """The fake itself answers WeTrakr's limits the documented way, so the
    sync work after SPL-63 can be tested against them."""

    def setUp(self):
        self.fake = FakeWeTrakr(user_quota=3)
        self.token, _ = self.fake.sign_in()
        self.fake.routes[("GET", "/plan-usage")] = lambda fake, user, q, b: (200, {"plan": "free"})
        self.fake.routes[("POST", "/sync/tracking")] = lambda fake, user, q, b: (200, {"added": {}})

    def test_daily_quota_is_a_quota_error(self):
        with self.fake.patched():
            for _ in range(3):
                wetrakr.get_plan_usage(self.token, "fake-client-id")
            with self.assertRaises(wetrakr.WeTrakrQuotaError) as raised:
                wetrakr.get_plan_usage(self.token, "fake-client-id")
        self.assertEqual(raised.exception.error_code, "QUOTA_EXCEEDED")

    def test_app_quota(self):
        self.fake.app_quota = 0
        with self.fake.patched(), self.assertRaises(wetrakr.WeTrakrQuotaError) as raised:
            wetrakr.get_plan_usage(self.token, "fake-client-id")
        self.assertEqual(raised.exception.error_code, "APP_QUOTA_EXCEEDED")

    def test_at_most_two_writes_at_once(self):
        self.fake.writes_in_flight["tester"] = 2
        status, data, headers = self.fake.handle("POST", "https://api.wetrakr.com/sync/tracking", body={},
                                                 headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual((status, data["error"], headers["Retry-After"]), (429, "CONCURRENCY_LIMIT", "1"))

    def test_quota_headers_on_every_answer(self):
        with self.fake.patched():
            resp = wetrakr._request("GET", "/plan-usage", self.token, "fake-client-id")
        self.assertEqual(resp.headers["X-Quota-Remaining"], "2")
        self.assertIn("X-App-Quota-Remaining", resp.headers)

    def test_wrong_tokens(self):
        with self.fake.patched(), self.assertRaises(requests.HTTPError) as raised:
            wetrakr.get_plan_usage("at-unknown", "fake-client-id")
        self.assertEqual(raised.exception.response.status_code, 401)
