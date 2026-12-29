"""0.215.1: changing DJANGO_SECRET_KEY safely (OLD_SECRET_KEY, re-encryption,
unreadable values as "not set") and the owner's warning about keys that are
only zeros."""

from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from . import crypto, instance_config, secret_keys, web_push
from .models import BackupDestination, ExternalAccount, InstanceConfig, NuvioConnection, Profile

OLD = "old-test-key-" + "a" * 40
NEW = "new-test-key-" + "b" * 40
WRONG = "wrong-test-key-" + "c" * 40
ZEROS = "0" * 64


def enc(secret, text):
    """Ciphertext as Spool saved it under `secret`."""
    return crypto._fernet_for(secret).encrypt(text.encode()).decode()


class KeyTestBase(TestCase):
    def setUp(self):
        crypto._reported.clear()
        secret_keys.invalidate_status()
        self.addCleanup(secret_keys.invalidate_status)
        self.addCleanup(crypto._reported.clear)
        from django.core.cache import cache

        cache.delete(InstanceConfig._CACHE_KEY)

    def make_profile(self, name, owner=False):
        user = User.objects.create_user(username=name.lower(), password="pw-for-tests-only", is_superuser=owner)
        return Profile.objects.get_or_create(user=user, defaults={"display_name": name})[0]

    def config_with(self, **fields):
        InstanceConfig.objects.update_or_create(pk=1, defaults=fields)
        from django.core.cache import cache

        cache.delete(InstanceConfig._CACHE_KEY)
        return InstanceConfig.objects.get(pk=1)


@override_settings(SECRET_KEY=NEW, OLD_SECRET_KEY=OLD)
class DecryptWithOldKeyTests(KeyTestBase):
    def test_new_key_reads_its_own_values(self):
        self.assertEqual(crypto.decrypt(crypto.encrypt("x")), "x")
        self.assertEqual(crypto.key_state(crypto.encrypt("x")), crypto.CURRENT)

    def test_old_key_reads_values_saved_before_the_change(self):
        ct = enc(OLD, "tmdb-key")
        self.assertEqual(crypto.decrypt(ct), "tmdb-key")
        self.assertEqual(crypto.key_state(ct), crypto.OLD)

    def test_encrypt_always_uses_the_new_key(self):
        self.assertEqual(crypto._fernet_for(NEW).decrypt(crypto.encrypt("v").encode()).decode(), "v")

    def test_value_under_a_third_key_is_unreadable(self):
        ct = enc(WRONG, "v")
        self.assertEqual(crypto.key_state(ct), crypto.UNREADABLE)
        with self.assertRaises(crypto.Unreadable):
            crypto.decrypt(ct)

    def test_empty_is_empty(self):
        self.assertEqual(crypto.key_state(""), crypto.EMPTY)

    def test_old_key_is_never_used_for_signing(self):
        self.assertNotIn(OLD, settings.SECRET_KEY_FALLBACKS)
        self.assertNotEqual(settings.SECRET_KEY, OLD)


@override_settings(SECRET_KEY=NEW, OLD_SECRET_KEY="")
class UnreadableIsNotSetTests(KeyTestBase):
    def test_read_answers_empty_and_logs_the_name_only(self):
        ct = enc(OLD, "the-secret-value")
        with self.assertLogs("tracker.crypto", "WARNING") as logs:
            self.assertEqual(crypto.read(ct, "TMDB API key"), "")
            crypto.read(ct, "TMDB API key")  # logged once per process
        self.assertEqual(len(logs.records), 1)
        text = logs.output[0]
        self.assertIn("TMDB API key", text)
        self.assertNotIn("the-secret-value", text)
        self.assertNotIn(ct, text)
        self.assertNotIn(OLD, text)
        self.assertNotIn(NEW, text)

    @override_settings(TMDB_API_KEY="")  # no .env fallback key, so only the saved one counts
    def test_model_getters_answer_empty_and_the_key_counts_as_not_set(self):
        cfg = self.config_with(trakt_client_id="cid", encrypted_trakt_client_secret=enc(OLD, "s"), encrypted_tmdb_api_key=enc(OLD, "k"))
        self.assertEqual(cfg.get_tmdb_api_key(), "")
        self.assertEqual(cfg.get_trakt_client_secret(), "")
        self.assertFalse(instance_config.key_is_set("tmdb"))

    def test_every_getter_is_safe(self):
        owner = self.make_profile("Ana", owner=True)
        bad = enc(OLD, "v")
        owner.encrypted_push_notification_urls = bad
        self.assertEqual(owner.get_push_notification_urls(), "")
        account = ExternalAccount(profile=owner, provider=ExternalAccount.Provider.TRAKT, encrypted_access_token=bad, encrypted_refresh_token=bad)
        self.assertEqual(account.get_access_token(), "")
        self.assertEqual(account.get_refresh_token(), "")
        self.assertEqual(NuvioConnection(profile=owner, encrypted_refresh_token=bad).get_refresh_token(), "")
        self.assertEqual(BackupDestination(profile=owner, encrypted_secret=bad).get_secret(), "")
        cfg = InstanceConfig(**{f: bad for f in secret_keys.INSTANCE_FIELDS})
        for getter in (
            "get_trakt_client_secret", "get_simkl_client_secret", "get_wetrakr_client_secret", "get_mal_client_secret",
            "get_tmdb_api_key", "get_mdblist_api_key", "get_fanart_api_key", "get_doesthedogdie_api_key",
            "get_sso_shared_secret", "get_google_client_secret", "get_dropbox_app_secret",
        ):
            self.assertEqual(getattr(cfg, getter)(), "", getter)

    def test_empty_never_overwrites_an_unreadable_value(self):
        bad = enc(OLD, "v")
        cfg = InstanceConfig(encrypted_tmdb_api_key=bad)
        cfg.set_tmdb_api_key("")
        self.assertEqual(cfg.encrypted_tmdb_api_key, bad)

    def test_a_new_value_replaces_an_unreadable_one(self):
        cfg = InstanceConfig(encrypted_tmdb_api_key=enc(OLD, "v"))
        cfg.set_tmdb_api_key("fresh")
        self.assertEqual(cfg.get_tmdb_api_key(), "fresh")

    def test_empty_still_clears_a_readable_value(self):
        cfg = InstanceConfig(encrypted_tmdb_api_key=crypto.encrypt("v"))
        cfg.set_tmdb_api_key("")
        self.assertEqual(cfg.encrypted_tmdb_api_key, "")

    def test_saving_the_settings_form_empty_keeps_the_value_and_the_right_old_key_brings_it_back(self):
        owner = self.make_profile("Ana", owner=True)
        Profile.objects.filter(pk=owner.pk).update(encrypted_push_notification_urls=enc(OLD, "ntfy://topic"))
        owner.refresh_from_db()
        owner.set_push_notification_urls(owner.get_push_notification_urls())  # a form round-trip
        owner.save()
        owner.refresh_from_db()
        with self.settings(OLD_SECRET_KEY=OLD):
            self.assertEqual(owner.get_push_notification_urls(), "ntfy://topic")


@override_settings(SECRET_KEY=NEW, OLD_SECRET_KEY=OLD)
class ReencryptTests(KeyTestBase):
    def setUp(self):
        super().setUp()
        self.ana = self.make_profile("Ana", owner=True)
        self.cfg = self.config_with(encrypted_tmdb_api_key=enc(OLD, "tmdb"), encrypted_fanart_api_key=crypto.encrypt("fan"))
        self.account = ExternalAccount.objects.create(
            profile=self.ana, provider=ExternalAccount.Provider.TRAKT,
            encrypted_access_token=enc(OLD, "access"), encrypted_refresh_token=enc(WRONG, "refresh"),
        )

    def test_old_values_move_to_the_new_key_and_others_are_left_alone(self):
        fanart_before = InstanceConfig.objects.get(pk=1).encrypted_fanart_api_key
        converted, unreadable = secret_keys.reencrypt()
        self.assertEqual(converted, 2)
        self.assertEqual(unreadable, ["Trakt sign-in (Ana)"])
        cfg = InstanceConfig.objects.get(pk=1)
        self.assertEqual(crypto.key_state(cfg.encrypted_tmdb_api_key), crypto.CURRENT)
        self.assertEqual(cfg.encrypted_fanart_api_key, fanart_before)
        refresh_before = self.account.encrypted_refresh_token
        self.account.refresh_from_db()
        self.assertEqual(self.account.encrypted_refresh_token, refresh_before)  # never touched
        with self.settings(OLD_SECRET_KEY=""):
            self.assertEqual(cfg.get_tmdb_api_key(), "tmdb")
            self.assertEqual(self.account.get_access_token(), "access")

    def test_running_twice_changes_nothing_the_second_time(self):
        secret_keys.reencrypt()
        snapshot = InstanceConfig.objects.get(pk=1).encrypted_tmdb_api_key
        converted, _ = secret_keys.reencrypt()
        self.assertEqual(converted, 0)
        self.assertEqual(InstanceConfig.objects.get(pk=1).encrypted_tmdb_api_key, snapshot)

    def test_stopped_halfway_nothing_is_half_done_and_a_rerun_finishes(self):
        real = crypto.encrypt
        calls = {"n": 0}

        def failing(text):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("stopped")
            return real(text)

        before = (InstanceConfig.objects.get(pk=1).encrypted_tmdb_api_key, ExternalAccount.objects.get(pk=self.account.pk).encrypted_access_token)
        with patch.object(crypto, "encrypt", failing), self.assertRaises(RuntimeError):
            secret_keys.reencrypt()
        after = (InstanceConfig.objects.get(pk=1).encrypted_tmdb_api_key, ExternalAccount.objects.get(pk=self.account.pk).encrypted_access_token)
        self.assertEqual(before, after)
        converted, _ = secret_keys.reencrypt()
        self.assertEqual(converted, 2)

    def test_adding_the_right_old_key_later_makes_a_value_work_again(self):
        with self.settings(OLD_SECRET_KEY=""):
            secret_keys.reencrypt()  # first start without OLD_SECRET_KEY
            self.assertEqual(InstanceConfig.objects.get(pk=1).get_tmdb_api_key(), "")
        secret_keys.reencrypt()  # restarted with the right one
        with self.settings(OLD_SECRET_KEY=""):
            self.assertEqual(InstanceConfig.objects.get(pk=1).get_tmdb_api_key(), "tmdb")

    def test_post_migrate_runs_it_and_logs_names_only(self):
        with self.assertLogs("tracker.secret_keys", "WARNING") as logs:
            secret_keys.on_post_migrate(apps.get_app_config("tracker"))
        joined = "\n".join(logs.output)
        self.assertIn("Re-encrypted 2", joined)
        self.assertIn("Trakt sign-in (Ana)", joined)
        self.assertNotIn(OLD, joined)
        self.assertNotIn(NEW, joined)
        self.assertEqual(crypto.key_state(InstanceConfig.objects.get(pk=1).encrypted_tmdb_api_key), crypto.CURRENT)

    def test_post_migrate_of_another_app_does_nothing(self):
        secret_keys.on_post_migrate(apps.get_app_config("auth"))
        self.assertEqual(crypto.key_state(InstanceConfig.objects.get(pk=1).encrypted_tmdb_api_key), crypto.OLD)

    def test_management_command(self):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("reencrypt_secrets", stdout=out)
        self.assertIn("Re-encrypted: 2", out.getvalue())
        self.assertIn("Trakt sign-in (Ana)", out.getvalue())
        self.assertNotIn("refresh", out.getvalue().replace("Re-encrypted", ""))

    def test_a_normal_update_with_no_key_change_converts_nothing(self):
        with self.settings(OLD_SECRET_KEY=""):
            cfg = self.config_with(encrypted_tmdb_api_key=crypto.encrypt("tmdb"))
            ExternalAccount.objects.filter(pk=self.account.pk).delete()
            converted, unreadable = secret_keys.reencrypt()
        self.assertEqual((converted, unreadable), (0, []))
        self.assertEqual(InstanceConfig.objects.get(pk=1).encrypted_tmdb_api_key, cfg.encrypted_tmdb_api_key)


@override_settings(SECRET_KEY=NEW, OLD_SECRET_KEY="", WEB_PUSH_VAPID_PRIVATE_KEY="")
class PushKeyTests(KeyTestBase):
    def test_unreadable_push_key_pauses_push_and_is_never_replaced(self):
        from py_vapid import Vapid

        vapid = Vapid()
        vapid.generate_keys()
        saved = enc(OLD, vapid.private_pem().decode())
        self.config_with(vapid_public_key="PUB", encrypted_vapid_private_key=saved)
        owner = self.make_profile("Ana", owner=True)
        owner.push_subscriptions.create(endpoint="https://fcm.googleapis.com/fcm/send/x", p256dh="p", auth="a")
        with patch("pywebpush.webpush") as send:
            self.assertEqual(web_push.send_to_profile(owner, "t", "b"), 0)
        send.assert_not_called()
        self.assertEqual(owner.push_subscriptions.count(), 1)
        cfg = InstanceConfig.objects.get(pk=1)
        self.assertEqual((cfg.vapid_public_key, cfg.encrypted_vapid_private_key), ("PUB", saved))
        self.assertEqual(web_push.public_key(), "PUB")
        with self.settings(OLD_SECRET_KEY=OLD):
            self.assertIsNotNone(web_push._vapid())


class WeakSettingsTests(KeyTestBase):
    @override_settings(SECRET_KEY=ZEROS)
    def test_zero_secret_key_is_flagged(self):
        self.assertIn("DJANGO_SECRET_KEY", secret_keys.weak_settings())

    def test_zero_database_password_is_flagged_on_postgres(self):
        db = dict(settings.DATABASES["default"], ENGINE="django.db.backends.postgresql", PASSWORD=ZEROS)
        with patch.object(settings, "DATABASES", {"default": db}):
            self.assertEqual(secret_keys.weak_settings(), ["DB_PASSWORD"])

    def test_real_values_are_not_flagged(self):
        db = dict(settings.DATABASES["default"], ENGINE="django.db.backends.postgresql", PASSWORD="a1b2c3")
        with patch.object(settings, "DATABASES", {"default": db}), self.settings(SECRET_KEY=NEW):
            self.assertEqual(secret_keys.weak_settings(), [])

    @override_settings(SECRET_KEY=ZEROS)
    def test_logged_with_a_link_and_no_value(self):
        with self.assertLogs("tracker.secret_keys", "WARNING") as logs:
            secret_keys.log_weak_settings()
        self.assertIn("DJANGO_SECRET_KEY is only zeros", logs.output[0])
        self.assertIn("MAINTENANCE.md#replacing-a-weak-secret-key-or-database-password", logs.output[0])


class OwnerBannerTests(KeyTestBase):
    def setUp(self):
        super().setUp()
        self.owner = self.make_profile("Ana", owner=True)
        self.member = self.make_profile("Bo")

    def page(self, profile):
        self.client.force_login(profile.user)
        return self.client.get(reverse("settings"))

    @override_settings(SECRET_KEY=NEW, OLD_SECRET_KEY="")
    def test_no_banner_normally(self):
        self.assertNotContains(self.page(self.owner), "data-secret-key-banner")

    @override_settings(SECRET_KEY=ZEROS)
    def test_owner_sees_the_zero_key_warning_members_do_not(self):
        response = self.page(self.owner)
        self.assertContains(response, 'data-secret-key-banner="weak"')
        self.assertContains(response, "DJANGO_SECRET_KEY is not safe")
        self.assertContains(response, secret_keys.DOCS_URL)
        self.assertNotContains(self.page(self.member), "data-secret-key-banner")

    @override_settings(SECRET_KEY=NEW, OLD_SECRET_KEY="")
    def test_pages_work_and_unreadable_values_are_named_never_shown(self):
        self.config_with(trakt_client_id="cid", encrypted_trakt_client_secret=enc(OLD, "trakt-secret-value"), encrypted_tmdb_api_key=enc(OLD, "tmdb-secret-value"))
        ExternalAccount.objects.create(profile=self.owner, provider=ExternalAccount.Provider.TRAKT, encrypted_access_token=enc(OLD, "access-value"))
        response = self.page(self.owner)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-secret-key-banner="unreadable"')
        for name in ("Trakt client secret", "TMDB API key", "Trakt sign-in (Ana)"):
            self.assertContains(response, name)
        for value in ("trakt-secret-value", "tmdb-secret-value", "access-value"):
            self.assertNotContains(response, value)
        self.client.force_login(self.owner.user)
        for url in ("/", "/history/", "/calendar/", "/lists/", "/stats/"):
            self.assertLess(self.client.get(url).status_code, 500, url)

    @override_settings(SECRET_KEY=NEW, OLD_SECRET_KEY=OLD)
    def test_after_re_encryption_the_owner_is_told_to_delete_the_line(self):
        self.config_with(encrypted_tmdb_api_key=enc(OLD, "tmdb"))
        self.assertNotContains(self.page(self.owner), 'data-secret-key-banner="delete-old"')
        secret_keys.reencrypt()
        response = self.page(self.owner)
        self.assertContains(response, 'data-secret-key-banner="delete-old"')
        self.assertContains(response, "Delete the OLD_SECRET_KEY line")
        self.assertNotContains(self.page(self.member), "data-secret-key-banner")


@override_settings(SECRET_KEY=NEW, OLD_SECRET_KEY="", TMDB_API_KEY="")
class ClearUnreadableSecretTests(KeyTestBase):
    """Server > Integrations' "Clear" is the owner asking for the value to go:
    it goes even when the current key can't read it, so the right
    OLD_SECRET_KEY added later can't bring back a key the owner removed."""

    def test_clear_removes_an_unreadable_secret(self):
        owner = self.make_profile("Ana", owner=True)
        self.config_with(trakt_client_id="cid", encrypted_trakt_client_secret=enc(OLD, "s"), encrypted_tmdb_api_key=enc(OLD, "k"))
        self.client.force_login(owner.user)
        for provider in ("trakt", "tmdb"):
            response = self.client.post(reverse("clear_instance_config_field", args=[provider]))
            self.assertEqual(response.status_code, 200)
        cfg = InstanceConfig.objects.get(pk=1)
        self.assertEqual((cfg.trakt_client_id, cfg.encrypted_trakt_client_secret, cfg.encrypted_tmdb_api_key), ("", "", ""))
        with self.settings(OLD_SECRET_KEY=OLD):
            self.assertEqual(InstanceConfig.objects.get(pk=1).get_tmdb_api_key(), "")

    def test_every_clear_link_names_a_real_field(self):
        from .views import _INSTANCE_CONFIG_CLEARABLE, _INSTANCE_CONFIG_SECRET_FIELD

        self.assertEqual(set(_INSTANCE_CONFIG_SECRET_FIELD), set(_INSTANCE_CONFIG_CLEARABLE))
        for field in _INSTANCE_CONFIG_SECRET_FIELD.values():
            self.assertIn(field, secret_keys.INSTANCE_FIELDS)
