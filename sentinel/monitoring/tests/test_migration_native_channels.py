from datetime import timedelta

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


class NativeChannelMigrationTests(TransactionTestCase):
    before = ("monitoring", "0016_github_rate_limits")
    after = ("monitoring", "0017_dingtalk_bark_channels")

    def test_upgrade_preserves_existing_targets_and_queued_snapshots(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([self.before])
        old_apps = executor.loader.project_state([self.before]).apps

        def old_model(name):
            return old_apps.get_model("monitoring", name)

        channel = old_model("WebhookChannel").objects.create(
            name="Team Lark", alias="team-lark", kind="lark", is_default=True, target_revision=3,
            direct_webhook_config=True, encrypted_webhook_url="existing-ciphertext",
        )
        task = old_model("MonitorTask").objects.create(name="Node", owner="team", repo="node")
        task.channels.add(channel)
        detection = old_model("Detection").objects.create(task=task, kind="release", initialized_at=timezone.now())
        event = old_model("UpdateEvent").objects.create(
            kind="release", event_type="release_published", detection=detection, task_name=task.name,
            repository="team/node", new_value="v2.0.0", discovered_at=timezone.now(),
        )
        old_model("Delivery").objects.create(
            event=event, channel=channel, payload={"event_id": str(event.pk), "new_value": "v2.0.0"},
            target_revision=3, status="retry", attempts=2, cycle_attempts=2,
            next_attempt_at=timezone.now() + timedelta(minutes=5), last_error="upstream: temporary error",
            response_status=503,
        )
        preserved = {
            name: old_model(name).objects.values().get()
            for name in ("WebhookChannel", "MonitorTask", "Detection", "UpdateEvent", "Delivery")
        }

        executor = MigrationExecutor(connection)
        executor.migrate([self.after])
        new_apps = executor.loader.project_state([self.after]).apps
        for name, row in preserved.items():
            with self.subTest(model=name):
                self.assertEqual(new_apps.get_model("monitoring", name).objects.values(*row).get(), row)
        migrated = new_apps.get_model("monitoring", "MonitorTask").objects.get(pk=task.pk)
        self.assertEqual(list(migrated.channels.values_list("pk", flat=True)), [channel.pk])
        delivery = new_apps.get_model("monitoring", "Delivery").objects.get()
        self.assertEqual((delivery.upstream_request_id, delivery.upstream_code), ("", ""))
