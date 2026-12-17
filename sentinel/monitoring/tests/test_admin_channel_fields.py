from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.html import escape

from sentinel.monitoring.credentials import decrypt_secret, encrypt_secret
from sentinel.monitoring.models import CredentialReference, Delivery, WebhookChannel
from sentinel.system_settings.models import ProxyServer


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class NotificationChannelFieldTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("channel-config-admin")
        cls.url_ref = CredentialReference.objects.create(kind="webhook", env_name="LEGACY_WEBHOOK_URL")
        cls.signing_ref = CredentialReference.objects.create(kind="signing_secret", env_name="LEGACY_SIGNING_SECRET")
        cls.bot_ref = CredentialReference.objects.create(kind="bot_token", env_name="TELEGRAM_TOKEN")
        cls.channel = WebhookChannel.objects.create(
            name="Notifications", alias="test-channel", kind="telegram", chat_id="-1001234567890",
            message_thread_id=7, bot_token_credential=cls.bot_ref, bot_token_env="OLD_TG_TOKEN",
            url_credential=cls.url_ref, url_env="OLD_WEBHOOK_URL", signing_credential=cls.signing_ref,
            signing_secret_env="OLD_SIGNING_SECRET", message_prefix="Lark keyword",
        )

    def setUp(self):
        self.client.force_login(self.admin)
        self.edit_url = reverse("admin:monitoring_webhookchannel_change", args=[self.channel.pk])
        self.list_url = reverse("admin:monitoring_webhookchannel_changelist")
        self.common_fields = {"name": self.channel.name, "alias": self.channel.alias, "enabled": "on"}

    def test_telegram_edit_migrates_actual_token_and_preserves_inactive_settings(self):
        token = "123456:legacy-telegram-token"
        with patch.dict("os.environ", {"TELEGRAM_TOKEN": token}):
            response = self.client.get(self.edit_url)
        for css_class in ("show-for-webhook show-for-lark", "show-for-telegram"):
            self.assertContains(response, css_class)
        for field_name in (
            "url_env", "url_credential", "signing_secret_env", "signing_credential", "bot_token_credential", "bot_token_env",
        ):
            self.assertNotContains(response, f'name="{field_name}"')
        self.assertContains(response, f'value="{token}"')
        self.assertContains(response, 'type="text" name="bot_token"')

        with patch.dict("os.environ", {"TELEGRAM_TOKEN": token}):
            response = self.client.post(self.edit_url, {
                **self.common_fields, "name": "Renamed", "kind": "telegram", "chat_id": self.channel.chat_id,
                "message_thread_id": 7, "bot_token": token, "webhook_url": "x" * 4097,
                "signing_secret": "forged signing value", "message_prefix": "forged inactive prefix",
            })
        self.assertRedirects(response, self.list_url)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.name, "Renamed")
        self.assertEqual(decrypt_secret(self.channel.encrypted_bot_token), token)
        self.assertEqual(self.channel.bot_token_env, "")
        self.assertIsNone(self.channel.bot_token_credential_id)
        self.assertEqual(self.channel.encrypted_webhook_url, "")
        self.assertEqual(self.channel.encrypted_signing_secret, "")
        self.assertEqual(self.channel.url_env, "OLD_WEBHOOK_URL")
        self.assertEqual(self.channel.url_credential, self.url_ref)
        self.assertEqual(self.channel.signing_secret_env, "OLD_SIGNING_SECRET")
        self.assertEqual(self.channel.signing_credential, self.signing_ref)
        self.assertEqual(self.channel.message_prefix, "Lark keyword")
        self.assertEqual(self.channel.target_revision, 1)

    def test_type_switch_validates_active_fields_and_keeps_inactive_telegram_settings(self):
        WebhookChannel.objects.filter(pk=self.channel.pk).update(url_env="", url_credential=None)
        data = {**self.common_fields, "kind": "webhook"}
        response = self.client.post(self.edit_url, data)
        self.assertFormError(
            response.context["adminform"].form, "webhook_url", "请输入 Webhook URL。",
        )
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.kind, "telegram")

        url = "https://hooks.example.test/managed-destination"
        self.assertRedirects(self.client.post(self.edit_url, {
            **data, "webhook_url": url, "bot_token": "bad", "chat_id": "bad", "message_thread_id": "bad",
        }), self.list_url)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.kind, "webhook")
        self.assertEqual(decrypt_secret(self.channel.encrypted_webhook_url), url)
        self.assertEqual(self.channel.bot_token_credential, self.bot_ref)
        self.assertEqual(self.channel.bot_token_env, "OLD_TG_TOKEN")
        self.assertEqual(self.channel.chat_id, "-1001234567890")
        self.assertEqual(self.channel.message_thread_id, 7)
        self.assertEqual(self.channel.signing_credential, self.signing_ref)
        self.assertFalse(self.channel.direct_webhook_config)

    def test_direct_lark_populates_real_values_on_edit_and_keeps_submitted_values_on_validation_error(self):
        add_url = reverse("admin:monitoring_webhookchannel_add")
        self.assertNotContains(self.client.get(add_url), 'name="clear_signing_secret"')
        url = "https://hooks.example.test/private-hook?auth=private-parameter"
        secret = "strictly-private-test-signing-key"
        data = {"kind": "lark", "webhook_url": url, "signing_secret": secret, "enabled": "on"}
        invalid = self.client.post(add_url, data)
        self.assertIn("name", invalid.context["adminform"].form.errors)
        self.assertContains(invalid, escape(url))
        self.assertContains(invalid, secret)
        self.assertIn("no-store", invalid.headers["Cache-Control"])

        invalid_url = "file:///sensitive-invalid-hook"
        invalid = self.client.post(add_url, {**data, "name": "New Lark", "webhook_url": invalid_url})
        self.assertIn("webhook_url", invalid.context["adminform"].form.errors)
        self.assertContains(invalid, "sensitive-invalid-hook")
        self.assertContains(invalid, secret)

        with override_settings(CREDENTIAL_KEY=""):
            invalid = self.client.post(add_url, {**data, "name": "New Lark"})
        self.assertContains(invalid, "SENTINEL_CREDENTIAL_KEY")
        self.assertFalse(WebhookChannel.objects.filter(name="New Lark").exists())

        self.assertRedirects(self.client.post(add_url, {**data, "name": "New Lark"}), self.list_url)
        channel = WebhookChannel.objects.get(name="New Lark")
        self.assertNotEqual(channel.encrypted_webhook_url, url)
        self.assertEqual(decrypt_secret(channel.encrypted_webhook_url), url)
        self.assertEqual(decrypt_secret(channel.encrypted_signing_secret), secret)
        edit_url = reverse("admin:monitoring_webhookchannel_change", args=[channel.pk])
        response = self.client.get(edit_url)
        self.assertContains(response, 'type="text" name="webhook_url"')
        self.assertContains(response, 'type="text" name="signing_secret"')
        self.assertContains(response, escape(url))
        self.assertContains(response, secret)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertNotContains(response, 'name="clear_signing_secret"')
        self.assertNotContains(self.client.get(self.list_url), secret)

    def test_legacy_address_and_signer_can_be_migrated_after_queue_drains(self):
        WebhookChannel.objects.filter(pk=self.channel.pk).update(kind="lark")
        url = "https://hooks.example.test/private-hook?auth=private-parameter"
        secret = "private-signing-key"
        data = {**self.common_fields, "kind": "lark", "webhook_url": url, "signing_secret": secret}
        pending = Delivery.objects.create(channel=self.channel, payload={})
        with patch.dict("os.environ", {"LEGACY_WEBHOOK_URL": url, "LEGACY_SIGNING_SECRET": secret}):
            response = self.client.get(self.edit_url)
            self.assertContains(response, escape(url))
            self.assertContains(response, secret)
            response = self.client.post(self.edit_url, data)
            self.assertContains(response, "处理完成后才能修改通知类型或目标")
            Delivery.objects.filter(pk=pending.pk).update(status=Delivery.Status.SENT)
            self.assertRedirects(self.client.post(self.edit_url, data), self.list_url)

        self.channel.refresh_from_db()
        self.assertIsNone(self.channel.url_credential_id)
        self.assertEqual(self.channel.url_env, "")
        self.assertIsNone(self.channel.signing_credential_id)
        self.assertEqual(self.channel.signing_secret_env, "")
        ciphertext = self.channel.encrypted_webhook_url
        target_revision = self.channel.target_revision
        self.assertEqual(target_revision, 1)
        self.assertTrue(self.channel.direct_webhook_config)
        Delivery.objects.create(channel=self.channel, payload={}, target_revision=target_revision)

        response = self.client.post(self.edit_url, {**data, "webhook_url": url + "#ignored"})
        self.assertRedirects(response, self.list_url)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.encrypted_webhook_url, ciphertext)
        self.assertEqual(self.channel.target_revision, target_revision)
        self.assertEqual(decrypt_secret(self.channel.encrypted_signing_secret), secret)

        wrong_target = self.client.post(self.edit_url, {**data, "webhook_url": url + "&different=target"})
        self.assertContains(wrong_target, "处理完成后才能修改通知类型或目标")
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.encrypted_webhook_url, ciphertext)

    def test_blank_signing_secret_removes_direct_and_legacy_material_without_changing_url(self):
        url = "https://hooks.example.test/private-hook"
        ciphertext = encrypt_secret(url)
        WebhookChannel.objects.filter(pk=self.channel.pk).update(
            kind="lark", encrypted_webhook_url=ciphertext, encrypted_signing_secret=encrypt_secret("current-signing-key"),
        )
        data = {**self.common_fields, "kind": "lark", "webhook_url": url, "signing_secret": ""}
        self.assertRedirects(self.client.post(self.edit_url, data), self.list_url)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.encrypted_signing_secret, "")
        self.assertEqual(self.channel.signing_secret_env, "")
        self.assertIsNone(self.channel.signing_credential_id)
        self.assertEqual(self.channel.encrypted_webhook_url, ciphertext)
        self.assertEqual(self.channel.target_revision, 0)
        self.assertTrue(self.channel.direct_webhook_config)

    def test_unreadable_or_missing_material_requires_correction_in_edit(self):
        WebhookChannel.objects.filter(pk=self.channel.pk).update(kind="lark")
        with patch.dict("os.environ", {"LEGACY_WEBHOOK_URL": "", "LEGACY_SIGNING_SECRET": ""}):
            response = self.client.get(self.edit_url)
            self.assertContains(response, "旧配置无法读取，请填写实际值")
            invalid = self.client.post(self.edit_url, {**self.common_fields, "kind": "lark"})
            self.assertIn("webhook_url", invalid.context["adminform"].form.errors)

        WebhookChannel.objects.filter(pk=self.channel.pk).update(encrypted_webhook_url="unreadable-ciphertext")
        response = self.client.get(self.edit_url)
        self.assertContains(response, "已保存的值无法读取，请填写实际值")
        self.assertNotContains(response, "unreadable-ciphertext")

    def test_view_only_channel_admin_never_loads_secrets(self):
        viewer = get_user_model().objects.create_user("channel-viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_webhookchannel"))
        self.client.force_login(viewer)
        WebhookChannel.objects.filter(pk=self.channel.pk).update(encrypted_bot_token=encrypt_secret("12345:stored-token"))
        with patch("sentinel.monitoring.admin.channel_bot_token", side_effect=AssertionError("Unexpected secret fetch")):
            response = self.client.get(self.edit_url)
        self.assertNotContains(response, "12345:stored-token")

    def test_dingtalk_form_validates_and_refills_direct_configuration(self):
        add_url = reverse("admin:monitoring_webhookchannel_add")
        proxy = ProxyServer.objects.create(name="Corporate proxy", alias="corporate", host="proxy.example.test", port=8080)
        data = {
            "name": "DingTalk releases", "alias": "dingtalk-releases", "kind": "dingtalk", "enabled": "on",
            "dingtalk_app_key": "ding-app-key", "dingtalk_app_secret": "test-ding-secret",
            "dingtalk_robot_code": "ding-robot", "dingtalk_open_conversation_id": "cid-test-group",
            "dingtalk_notes": "示例群机器人", "proxy": proxy.alias,
        }
        invalid = self.client.post(add_url, {**data, "dingtalk_card_template_id": "unsupported-template"})
        self.assertIn("dingtalk_card_template_id", invalid.context["adminform"].form.errors)
        self.assertContains(invalid, data["dingtalk_app_secret"])
        self.assertRedirects(self.client.post(add_url, data), self.list_url)
        channel = WebhookChannel.objects.get(alias=data["alias"])
        self.assertEqual(channel.dingtalk_card_template_id, "StandardCard")
        self.assertEqual(channel.proxy, proxy)
        self.assertEqual(decrypt_secret(channel.encrypted_dingtalk_app_secret), data["dingtalk_app_secret"])
        self.assertFalse(Delivery.objects.filter(channel=channel).exists())
        edit_url = reverse("admin:monitoring_webhookchannel_change", args=[channel.pk])
        response = self.client.get(edit_url)
        self.assertContains(response, 'type="text" name="dingtalk_app_secret"')
        self.assertContains(response, data["dingtalk_app_secret"])
        self.assertContains(response, "普通自定义机器人 Webhook URL 不能用于此接口")
        self.assertEqual(response.context["adminform"].form["proxy"].value(), proxy.alias)
        self.assertRedirects(self.client.post(edit_url, {
            **data, "dingtalk_app_secret": "replacement-ding-secret", "proxy": "", "bark_level": "invalid-inactive-level",
        }), self.list_url)
        channel.refresh_from_db()
        self.assertEqual(decrypt_secret(channel.encrypted_dingtalk_app_secret), "replacement-ding-secret")
        self.assertIsNone(channel.proxy_id)
        self.assertEqual(channel.bark_level, "active")

    def test_bark_form_defaults_groups_and_refills_device_key(self):
        add_url = reverse("admin:monitoring_webhookchannel_add")
        data = {
            "name": "Bark releases", "alias": "bark-releases", "kind": "bark", "enabled": "on",
            "bark_device_key": "bark-device-test-key",
        }
        invalid = self.client.post(add_url, {**data, "bark_server_url": "https://bark.example.test?key=bad"})
        self.assertIn("bark_server_url", invalid.context["adminform"].form.errors)
        self.assertRedirects(self.client.post(add_url, data), self.list_url)
        channel = WebhookChannel.objects.get(alias=data["alias"])
        self.assertEqual(channel.bark_server_url, "https://api.day.app")
        self.assertEqual(channel.bark_group, "Release Sentinel")
        self.assertEqual(channel.bark_level, "active")
        self.assertEqual(decrypt_secret(channel.encrypted_bark_device_key), data["bark_device_key"])
        edit_url = reverse("admin:monitoring_webhookchannel_change", args=[channel.pk])
        response = self.client.get(edit_url)
        for value in ('type="text" name="bark_device_key"', data["bark_device_key"], "Bark · 基本连接", "Bark · 通知选项"):
            self.assertContains(response, value)
        response = self.client.post(edit_url, {
            **data, "bark_server_url": "https://bark.example.test/instance", "bark_level": "critical",
            "bark_group": "", "bark_sound": "alarm", "bark_icon_url": "https://bark.example.test/icon.png",
        })
        self.assertRedirects(response, self.list_url)
        channel.refresh_from_db()
        self.assertEqual(channel.bark_server_url, "https://bark.example.test/instance")
        self.assertEqual(channel.bark_level, "critical")
        self.assertEqual(channel.bark_group, "")
        self.assertEqual(channel.bark_sound, "alarm")
        self.assertEqual(channel.bark_icon_url, "https://bark.example.test/icon.png")

        viewer = get_user_model().objects.create_user("bark-viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_webhookchannel"))
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(edit_url), data["bark_device_key"])
