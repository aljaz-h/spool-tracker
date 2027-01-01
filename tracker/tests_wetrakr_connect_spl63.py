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


class BackupCodeBoxTests(WeTrakrBase):
    def page(self):
        return self.client.get(reverse("settings") + "?tab=connected_apps").content.decode()

    def test_code_box_is_on_the_page_before_any_reload(self):
        InstanceConfig.objects.update_or_create(pk=1, defaults={"wetrakr_redirect_uri": "urn:ietf:wg:oauth:2.0:oob"})
        html = self.page()
        self.assertIn('x-show="awaiting"', html)
        self.assertIn('action="/import/wetrakr/code/"', html)
        self.assertIn('@click="awaiting = true"', html)

    def test_with_a_normal_redirect_there_is_no_code_box(self):
        html = self.page()
        self.assertNotIn('action="/import/wetrakr/code/"', html)
        self.assertIn("sign in on WeTrakr with a redirect instead", html)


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
