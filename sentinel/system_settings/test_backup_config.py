from cryptography.fernet import Fernet
from django.test import TestCase, override_settings
from django.utils import timezone

from sentinel.monitoring.credentials import decrypt_secret, encrypt_managed_credential, encrypt_secret, read_managed_credential
from sentinel.monitoring.models import CredentialReference, Delivery, Detection, MonitorTask, UpdateEvent, WebhookChannel

from .backup_codec import BackupError
from .backup_config import RestoreResult, create_backup, restore_backup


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
