from datetime import timedelta

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


class DefaultChannelMigrationTests(TransactionTestCase):
    before = ("monitoring", "0004_operations")
    after = ("monitoring", "0005_default_notification_channel")

    def test_upgrade_leaves_channels_unmarked_and_preserves_bindings_state_and_outbox(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([self.before])
        original = executor.loader.project_state([self.before]).apps

        def model(name):
            return original.get_model("monitoring", name)

        now = timezone.now()
        sha = "a" * 40
        credential = model("CredentialReference").objects.create(
            alias="support-secret", kind="webhook", env_name="TEST_SUPPORT_HOOK",
        )
        lark = model("WebhookChannel").objects.create(
            name="Support", alias="support", kind="lark", url_credential=credential, target_revision=5,
        )
        telegram = model("WebhookChannel").objects.create(
            name="Releases", alias="releases", kind="telegram", bot_token_env="TEST_RELEASE_BOT",
            chat_id="-10012345", target_revision=2,
        )
        disabled = model("WebhookChannel").objects.create(
            name="Disabled", alias="disabled", kind="webhook", url_env="TEST_DISABLED_HOOK", enabled=False,
        )
        task = model("MonitorTask").objects.create(
            name="Existing project", owner="team", repo="project", status="ok",
            check_requested_at=now, request_revision=3, last_checked_at=now, failure_alerts_enabled=True,
        )
        task.channels.add(lark, telegram, disabled)
        unbound = model("MonitorTask").objects.create(name="No notifications", owner="team", repo="unbound")
        detection = model("Detection").objects.create(
            task=task, kind="commit", rules={"branch": "main"}, initialized_at=now,
            generation=2, revision=6, last_success_at=now, last_value={"sha": sha},
        )
        model("ObservedObject").objects.create(
            detection=detection, generation=2, key=sha, value=sha, first_seen_at=now, last_seen_at=now,
        )
        model("RequestCache").objects.create(key="c" * 64, etag='"saved"', payload={"sha": sha})
        event = model("UpdateEvent").objects.create(
            detection=detection, kind="commit", event_type="commit_head_changed", task_name=task.name,
            repository="team/project", old_value="b" * 40, new_value=sha, discovered_at=now,
        )
        for channel, status, attempts in [(lark, "retry", 2), (telegram, "pending", 0), (disabled, "sent", 1)]:
            model("Delivery").objects.create(
                event=event, channel=channel, status=status, attempts=attempts, cycle_attempts=attempts,
                target_revision=channel.target_revision, payload={"event_id": str(event.pk), "new_value": sha},
                next_attempt_at=now + timedelta(minutes=5) if status != "sent" else None,
            )
        preserved = {
            name: list(model(name).objects.order_by("pk").values())
            for name in (
                "WebhookChannel", "MonitorTask", "Detection", "ObservedObject", "RequestCache", "UpdateEvent",
                "Delivery", "CredentialReference",
            )
        }

        upgraded = MigrationExecutor(connection)
        upgraded.migrate([self.after])
        current = upgraded.loader.project_state([self.after]).apps
        for name, rows in preserved.items():
            with self.subTest(model=name):
                records = current.get_model("monitoring", name).objects.order_by("pk")
                self.assertEqual(list(records.values(*rows[0].keys())), rows)
        channels = current.get_model("monitoring", "WebhookChannel").objects
        self.assertEqual(list(channels.values_list("is_default", flat=True)), [False, False, False])
        tasks = current.get_model("monitoring", "MonitorTask").objects
        self.assertCountEqual(
            tasks.get(pk=task.pk).channels.values_list("pk", flat=True), [lark.pk, telegram.pk, disabled.pk],
        )
        self.assertFalse(tasks.get(pk=unbound.pk).channels.exists())
