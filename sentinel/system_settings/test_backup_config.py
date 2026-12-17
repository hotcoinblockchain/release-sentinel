from cryptography.fernet import Fernet
from django.test import TestCase, override_settings
from django.utils import timezone

from sentinel.monitoring.credentials import decrypt_secret, encrypt_managed_credential, encrypt_secret, read_managed_credential
from sentinel.monitoring.models import CredentialReference, Delivery, Detection, MonitorTask, UpdateEvent, WebhookChannel

from .backup_codec import BackupError, read_backup, seal_backup
from .backup_config import RestoreResult, create_backup, restore_backup
from .models import LLMProvider, ProxyServer


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class ConfigurationBackupTests(TestCase):
    password = "isolated-backup-password"
    token = "fixture-private-api-token"
    url = "https://hooks.example.test/fixture-lark-secret"
    signing_key = "fixture-signing-secret"
    bot_token = "123:fixture-telegram-bot-secret"

    @classmethod
    def setUpTestData(cls):
        cls.token_credential = CredentialReference.objects.create(
            name="Repository access", alias="repo-token", kind="token",
            encrypted_data=encrypt_managed_credential({"token": cls.token}),
        )
        cls.ssh_key = CredentialReference.objects.create(
            name="Unused SSH access", alias="ssh-key", kind="ssh_key",
            encrypted_data=encrypt_managed_credential({"private_key": "fixture SSH\nkey"}),
        )
        cls.legacy_credential = CredentialReference.objects.create(
            name="Old URL reference", alias="legacy-url", kind="webhook", env_name="LEGACY_BACKUP_HOOK",
        )
        cls.lark = WebhookChannel.objects.create(
            name="Lark destination", alias="lark", kind="lark", is_default=True, direct_webhook_config=True,
            encrypted_webhook_url=encrypt_secret(cls.url), encrypted_signing_secret=encrypt_secret(cls.signing_key),
        )
        cls.telegram = WebhookChannel.objects.create(
            name="Telegram destination", alias="telegram", kind="telegram", chat_id="-123", message_thread_id=2,
            encrypted_bot_token=encrypt_secret(cls.bot_token),
        )
        cls.legacy_channel = WebhookChannel.objects.create(
            name="Unused legacy destination", alias="legacy-hook", enabled=False, url_credential=cls.legacy_credential,
        )
        cls.task = MonitorTask.objects.create(
            name="Monitored repository", owner="example", repo="fixture", token_credential=cls.token_credential,
        )
        cls.task.channels.set([cls.lark, cls.telegram])
        detection = cls.task.detections.create(
            kind="tag", rules={"include": "v*", "exclude": ""}, initialized_at=timezone.now(), last_value={"count": 2},
        )
        cls.task.detections.create(kind="release", enabled=False, rules={"include_prereleases": True})
        cls.event = UpdateEvent.objects.create(
            detection=detection, task_name=cls.task.name, repository=cls.task.repository, kind="tag",
            event_type="tag_created", discovered_at=timezone.now(), new_value="v2",
        )
        Delivery.objects.create(event=cls.event, channel=cls.lark, payload={"event_type": "tag_created"})

    def test_glob_backup_roundtrip_with_legacy_and_disabled_detections(self):
        patterns = {"include": ["v*", "stable-*"], "exclude": ["*-beta*", "*-rc*"]}
        self.task.detections.filter(kind="release").update(rules=patterns)
        other = MonitorTask.objects.create(name="Versions", source="directory", web_url="https://example.test/")
        other.detections.create(kind="version", rules={
            **patterns, "pattern": "(?P<version>.+)", "entry_include": ["*.zip", "*.tar"],
            "entry_exclude": ["*test*", "*old*"],
        })
        backup = create_backup(self.password)
        Delivery.objects.all().delete()
        UpdateEvent.objects.all().delete()
        MonitorTask.objects.all().delete()
        self.assertEqual(restore_backup(backup, self.password).tasks, 2)
        self.assertEqual(restore_backup(backup, self.password).tasks, 0)
        self.assertEqual(Detection.objects.get(kind="tag").rules, {"include": "v*", "exclude": ""})
        self.assertEqual(Detection.objects.get(kind="release", enabled=False).rules, patterns)
        self.assertEqual(Detection.objects.get(kind="version").rules["entry_exclude"], ["*test*", "*old*"])
        document = read_backup(backup, self.password)
        MonitorTask.objects.all().delete()
        document["tasks"][1]["detections"][0]["rules"]["exclude"] = ["valid", 42]
        with self.assertRaises(BackupError):
            restore_backup(seal_backup(document, self.password), self.password)
        self.assertFalse(MonitorTask.objects.exists())

    def test_portable_restore_keeps_secrets_and_bindings_without_runtime_state(self):
        registry_token = "isolated-registry-backup-value"
        registry = MonitorTask.objects.create(
            source="npm", name="Private package", registry_target="@team/package", registry_auth="token",
            registry_url="https://registry.example.test/npm/", registry_token_encrypted=encrypt_secret(registry_token),
        )
        registry.detections.create(kind="version", rules={"mode": "dist_tag", "tag": "next"})
        backup = create_backup(self.password)
        for value in (self.token, self.url, self.signing_key, self.bot_token, "Monitored repository", registry_token):
            self.assertNotIn(value.encode(), backup)
        old_ciphertext = self.token_credential.encrypted_data
        Delivery.objects.all().delete()
        UpdateEvent.objects.all().delete()
        MonitorTask.objects.all().delete()
        WebhookChannel.objects.all().delete()
        CredentialReference.objects.all().delete()

        with override_settings(CREDENTIAL_KEY=Fernet.generate_key()):
            self.assertEqual(restore_backup(backup, self.password), RestoreResult(3, 3, 2))
            task = MonitorTask.objects.get(config_id=self.task.config_id)
            self.assertFalse(task.enabled)
            self.assertEqual(task.status, MonitorTask.Status.PAUSED)
            self.assertEqual(task.token_credential.alias, "repo-token")
            self.assertNotEqual(task.token_credential.encrypted_data, old_ciphertext)
            self.assertEqual(read_managed_credential(task.token_credential), {"token": self.token})
            self.assertCountEqual(task.channels.values_list("alias", flat=True), ["lark", "telegram"])
            lark = task.channels.get(alias="lark")
            self.assertTrue(lark.is_default)
            self.assertEqual(decrypt_secret(lark.encrypted_webhook_url), self.url)
            self.assertEqual(decrypt_secret(lark.encrypted_signing_secret), self.signing_key)
            telegram = task.channels.get(alias="telegram")
            self.assertEqual(decrypt_secret(telegram.encrypted_bot_token), self.bot_token)
            self.assertEqual((telegram.chat_id, telegram.message_thread_id), ("-123", 2))
            legacy = WebhookChannel.objects.get(alias="legacy-hook")
            self.assertEqual(legacy.url_credential.env_name, "LEGACY_BACKUP_HOOK")
            release = task.detections.get(kind="release")
            self.assertFalse(release.enabled)
            self.assertEqual(release.rules, {"include_prereleases": True})
            tag = task.detections.get(kind=Detection.Kind.TAG)
            self.assertIsNone(tag.initialized_at)
            self.assertIsNone(tag.last_value)
            self.assertFalse(UpdateEvent.objects.exists())
            self.assertFalse(Delivery.objects.exists())
            restored_registry = MonitorTask.objects.get(config_id=registry.config_id)
            self.assertEqual(restored_registry.registry_auth, "token")
            self.assertEqual(decrypt_secret(restored_registry.registry_token_encrypted), registry_token)
            self.assertNotEqual(restored_registry.registry_token_encrypted, registry.registry_token_encrypted)
            self.assertFalse(restored_registry.enabled)
            version = restored_registry.detections.get()
            self.assertEqual(version.rules, {"mode": "dist_tag", "tag": "next"})
            self.assertIsNone(version.initialized_at)
            self.assertEqual(restore_backup(backup, self.password), RestoreResult(0, 0, 0))

    def test_conflict_rolls_back_additions_and_preserves_runtime_state(self):
        backup = create_backup(self.password)
        self.assertEqual(restore_backup(backup, self.password), RestoreResult(0, 0, 0))
        CredentialReference.objects.filter(pk=self.ssh_key.pk).delete()
        WebhookChannel.objects.filter(pk=self.lark.pk).update(name="Existing edited destination")

        with self.assertRaisesRegex(BackupError, "配置不同的通知通道"):
            restore_backup(backup, self.password)

        self.assertFalse(CredentialReference.objects.filter(alias="ssh-key").exists())
        self.assertEqual(WebhookChannel.objects.get(pk=self.lark.pk).name, "Existing edited destination")
        self.assertTrue(UpdateEvent.objects.filter(pk=self.event.pk).exists())
        self.assertTrue(Delivery.objects.filter(event_id=self.event.pk).exists())
        self.assertTrue(MonitorTask.objects.get(pk=self.task.pk).enabled)

    def test_portable_restore_includes_proxy_and_llm_auth_and_restores_paused_task_bindings(self):
        proxy_password = "isolated-proxy-password"
        model_key = "isolated-model-service-key"
        proxy = ProxyServer.objects.create(
            name="Proxy", alias="test-proxy", scheme="socks5", host="proxy.example.test", port=1080,
            auth="password", username="fixture", encrypted_password=encrypt_secret(proxy_password), enabled=False,
        )
        provider = LLMProvider.objects.create(
            name="Model service", alias="test-llm", model="fixture-model", base_url="https://llm.example.test/v1",
            output_token_parameter="max_completion_tokens", proxy=proxy, encrypted_api_key=encrypt_secret(model_key),
        )
        task = MonitorTask.objects.create(
            name="Summarized", owner="team", repo="project", proxy=proxy,
            release_summary_provider=provider, release_summary_enabled=True,
        )
        task.detections.create(kind="release")

        backup = create_backup(self.password)
        for value in (model_key, proxy_password, "fixture-model"):
            self.assertNotIn(value.encode(), backup)
        task.delete()
        provider.delete()
        proxy.delete()
        with self.assertRaises(BackupError):
            restore_backup(backup, "incorrect-backup-password")
        self.assertFalse(ProxyServer.objects.exists())
        # This target has its own encryption key and no preexisting configuration.
        Delivery.objects.all().delete()
        UpdateEvent.objects.all().delete()
        MonitorTask.objects.all().delete()
        WebhookChannel.objects.all().delete()
        CredentialReference.objects.all().delete()
        with override_settings(CREDENTIAL_KEY=Fernet.generate_key()):
            self.assertEqual(restore_backup(backup, self.password), RestoreResult(3, 3, 2, proxies=1, llm_providers=1))
            restored = MonitorTask.objects.get(config_id=task.config_id)
            self.assertFalse(restored.enabled)
            self.assertFalse(restored.proxy.enabled)
            self.assertEqual(restored.proxy.alias, "test-proxy")
            self.assertNotEqual(restored.proxy.encrypted_password, proxy.encrypted_password)
            self.assertEqual(decrypt_secret(restored.proxy.encrypted_password), proxy_password)
            self.assertTrue(restored.release_summary_enabled)
            model = restored.release_summary_provider
            self.assertEqual(model.proxy, restored.proxy)
            self.assertEqual(model.output_token_parameter, "max_completion_tokens")
            self.assertNotEqual(model.encrypted_api_key, provider.encrypted_api_key)
            self.assertEqual(decrypt_secret(model.encrypted_api_key), model_key)
            self.assertEqual(restore_backup(backup, self.password), RestoreResult(0, 0, 0))

    def test_portable_restore_preserves_dingtalk_and_bark_connections(self):
        app_secret = "fixture-dingtalk-app-secret"
        device_key = "fixture-bark-device-key"
        proxy = ProxyServer.objects.create(
            name="Notification proxy", alias="notification-proxy", host="proxy.example.test", port=8080, enabled=False,
        )
        dingtalk = WebhookChannel.objects.create(
            name="DingTalk", alias="dingtalk", kind=WebhookChannel.Kind.DINGTALK, proxy=proxy,
            dingtalk_app_key="ding-application", encrypted_dingtalk_app_secret=encrypt_secret(app_secret),
            dingtalk_robot_code="ding-bot", dingtalk_open_conversation_id="cid-fixture", dingtalk_notes="Test group",
        )
        bark = WebhookChannel.objects.create(
            name="Bark", alias="bark", kind=WebhookChannel.Kind.BARK, proxy=proxy,
            bark_server_url="https://bark.example.test/notices", encrypted_bark_device_key=encrypt_secret(device_key),
            bark_group="Node upgrades", bark_level="timeSensitive", bark_sound="minuet",
            bark_icon_url="https://bark.example.test/icon.png",
        )
        self.task.channels.add(dingtalk, bark)
        backup = create_backup(self.password)
        self.assertNotIn(app_secret.encode(), backup)
        self.assertNotIn(device_key.encode(), backup)

        Delivery.objects.all().delete()
        UpdateEvent.objects.all().delete()
        MonitorTask.objects.all().delete()
        WebhookChannel.objects.all().delete()
        CredentialReference.objects.all().delete()
        ProxyServer.objects.all().delete()

        with override_settings(CREDENTIAL_KEY=Fernet.generate_key()):
            self.assertEqual(restore_backup(backup, self.password), RestoreResult(3, 5, 1, proxies=1))
            channels = MonitorTask.objects.get(config_id=self.task.config_id).channels
            self.assertCountEqual(channels.values_list("alias", flat=True), ["lark", "telegram", "dingtalk", "bark"])
            restored_dingtalk = channels.get(alias="dingtalk")
            self.assertEqual(restored_dingtalk.dingtalk_open_conversation_id, "cid-fixture")
            self.assertEqual(restored_dingtalk.dingtalk_card_template_id, "StandardCard")
            self.assertEqual(restored_dingtalk.dingtalk_notes, "Test group")
            self.assertEqual(decrypt_secret(restored_dingtalk.encrypted_dingtalk_app_secret), app_secret)
            self.assertNotEqual(restored_dingtalk.encrypted_dingtalk_app_secret, dingtalk.encrypted_dingtalk_app_secret)
            restored_bark = channels.get(alias="bark")
            self.assertEqual(restored_bark.bark_server_url, "https://bark.example.test/notices")
            self.assertEqual(restored_bark.bark_level, "timeSensitive")
            self.assertEqual(decrypt_secret(restored_bark.encrypted_bark_device_key), device_key)
            self.assertNotEqual(restored_bark.encrypted_bark_device_key, bark.encrypted_bark_device_key)
            self.assertEqual(restored_bark.proxy, restored_dingtalk.proxy)
            self.assertEqual(restored_bark.proxy.alias, "notification-proxy")
            self.assertFalse(restored_bark.proxy.enabled)
            self.assertEqual(restore_backup(backup, self.password), RestoreResult(0, 0, 0))

    def test_sections_are_independent_and_restored_tasks_use_existing_dependencies(self):
        self.task.channels.remove(self.telegram)
        backup = create_backup(self.password, sections=["tasks"])
        document = read_backup(backup, self.password)
        self.assertEqual(document["format_version"], 2)
        self.assertEqual(len(document["tasks"]), 1)
        for section in ("credentials", "channels", "proxies", "llm_providers"):
            self.assertEqual(document[section], [])
        Delivery.objects.all().delete()
        UpdateEvent.objects.all().delete()
        MonitorTask.objects.all().delete()
        self.assertEqual(restore_backup(backup, self.password), RestoreResult(0, 0, 1))
        restored = MonitorTask.objects.get(config_id=self.task.config_id)
        self.assertEqual(restored.token_credential_id, self.token_credential.pk)
        self.assertEqual(restored.channels.get().pk, self.lark.pk)

        legacy_channels = create_backup(self.password, sections=["channels"])
        self.legacy_channel.delete()
        self.assertEqual(restore_backup(legacy_channels, self.password), RestoreResult(0, 1, 0))
        self.assertEqual(WebhookChannel.objects.get(alias="legacy-hook").url_credential_id, self.legacy_credential.pk)

    def test_missing_dependency_rolls_back_and_legacy_backup_can_still_restore(self):
        channels_only = create_backup(self.password, sections=["channels"])
        legacy_document = read_backup(create_backup(self.password), self.password)
        legacy_document = {key: legacy_document[key] for key in ("credentials", "channels", "tasks")}
        legacy_file = seal_backup({"format_version": 1, **legacy_document}, self.password)
        Delivery.objects.all().delete()
        UpdateEvent.objects.all().delete()
        MonitorTask.objects.all().delete()
        WebhookChannel.objects.all().delete()
        CredentialReference.objects.all().delete()
        with self.assertRaisesRegex(BackupError, "通道凭据引用缺失"):
            restore_backup(channels_only, self.password)
        self.assertFalse(WebhookChannel.objects.exists())
        self.assertEqual(restore_backup(legacy_file, self.password), RestoreResult(3, 3, 1))

    def test_invalid_selection_and_omitted_secrets_are_not_read(self):
        for sections in ([], ["unexpected"]):
            with self.subTest(sections=sections), self.assertRaises(BackupError):
                create_backup(self.password, sections=sections)
        CredentialReference.objects.filter(pk=self.token_credential.pk).update(encrypted_data="unreadable")
        backup = create_backup(self.password, sections=["tasks"])
        self.assertEqual(read_backup(backup, self.password)["credentials"], [])

    def test_legacy_and_current_encrypted_model_backups(self):
        provider = LLMProvider.objects.create(
            name="Fixture", alias="model", base_url="https://models.example.test/v1",
            model="primary", fallback_model="fixture:free",
        )
        current = create_backup(self.password, sections=["llm_providers"])
        document = read_backup(current, self.password)
        self.assertEqual(document["llm_providers"][0].pop("fallback_model"), "fixture:free")
        legacy = seal_backup(document, self.password)
        provider.delete()
        for raw, expected in ((legacy, ""), (current, "fixture:free")):
            self.assertEqual(restore_backup(raw, self.password).llm_providers, 1)
            self.assertEqual(LLMProvider.objects.get().fallback_model, expected)
            self.assertEqual(restore_backup(raw, self.password).llm_providers, 0)
            LLMProvider.objects.all().delete()
