from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from sentinel.monitoring.models import CredentialReference, Delivery, WebhookChannel


class ManagedCredentialsMigrationTests(TransactionTestCase):
    def test_legacy_credential_keeps_id_environment_and_task_binding(self):
        before = ("monitoring", "0005_default_notification_channel")
        after = ("monitoring", "0006_managed_credentials")
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([before])
        old = executor.loader.project_state([before]).apps
        legacy = old.get_model("monitoring", "CredentialReference").objects.create(
            alias="legacy-token", kind="token", env_name="LEGACY_TOKEN",
        )
        task = old.get_model("monitoring", "MonitorTask").objects.create(
            name="Old task", owner="test", repo="project", token_credential_id=legacy.pk,
        )

        upgrade = MigrationExecutor(connection)
        upgrade.migrate([after])
        current = upgrade.loader.project_state([after]).apps

        upgraded = CredentialReference.objects.get(pk=legacy.pk)
        self.assertEqual(upgraded.name, "legacy-token")
        self.assertEqual(upgraded.alias, "legacy-token")
        self.assertEqual(upgraded.env_name, "LEGACY_TOKEN")
        self.assertEqual(upgraded.encrypted_data, "")
        self.assertEqual(current.get_model("monitoring", "MonitorTask").objects.get(pk=task.pk).token_credential_id, upgraded.pk)

    def test_channel_secrets_migration_preserves_legacy_reference_and_queued_target(self):
        before = ("monitoring", "0006_managed_credentials")
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([before])
        old = executor.loader.project_state([before]).apps
        reference = old.get_model("monitoring", "CredentialReference").objects.create(
            alias="legacy-hook", kind="webhook", env_name="LEGACY_WEBHOOK",
        )
        channel = old.get_model("monitoring", "WebhookChannel").objects.create(
            name="Existing Lark", kind="lark", url_credential_id=reference.pk,
            signing_secret_env="LEGACY_SIGNING", is_default=True, target_revision=2,
        )
        queued = old.get_model("monitoring", "Delivery").objects.create(
            channel_id=channel.pk, status="retry", target_revision=2, payload={"event_type": "version_changed"},
        )

        MigrationExecutor(connection).migrate(latest)

        upgraded = WebhookChannel.objects.get(pk=channel.pk)
        self.assertEqual(upgraded.url_credential_id, reference.pk)
        self.assertEqual(upgraded.signing_secret_env, "LEGACY_SIGNING")
        self.assertEqual((upgraded.encrypted_webhook_url, upgraded.encrypted_signing_secret), ("", ""))
        self.assertTrue(upgraded.is_default)
        self.assertEqual(upgraded.target_revision, 2)
        upgraded_delivery = Delivery.objects.get(pk=queued.pk)
        self.assertEqual(upgraded_delivery.target_revision, 2)
        self.assertEqual(upgraded_delivery.status, Delivery.Status.RETRY)

    def test_existing_direct_url_with_a_legacy_signer_keeps_compatible_reading(self):
        before = ("monitoring", "0007_channel_webhook_secrets")
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([before])
        old = executor.loader.project_state([before]).apps
        channels = old.get_model("monitoring", "WebhookChannel").objects
        direct = channels.create(name="Direct Lark", kind="lark", encrypted_webhook_url="sample-ciphertext")
        mixed = channels.create(
            name="Mixed Lark", kind="lark", encrypted_webhook_url="sample-ciphertext", signing_secret_env="LEGACY_SIGNING",
        )
        telegram = channels.create(name="Legacy Telegram", kind="telegram", bot_token_env="LEGACY_BOT")

        MigrationExecutor(connection).migrate(latest)

        self.assertTrue(WebhookChannel.objects.get(pk=direct.pk).direct_webhook_config)
        upgraded = WebhookChannel.objects.get(pk=mixed.pk)
        self.assertFalse(upgraded.direct_webhook_config)
        self.assertEqual(upgraded.signing_secret_env, "LEGACY_SIGNING")
        upgraded_bot = WebhookChannel.objects.get(pk=telegram.pk)
        self.assertEqual(upgraded_bot.bot_token_env, "LEGACY_BOT")
        self.assertEqual(upgraded_bot.encrypted_bot_token, "")
