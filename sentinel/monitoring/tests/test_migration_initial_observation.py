from datetime import timedelta

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from ..models import Detection, MonitorTask


class InitialObservationMigrationTests(TransactionTestCase):
    def test_upgrade_consumes_first_check_eligibility_and_preserves_existing_state(self):
        before = ("monitoring", "0014_release_summary_provider_deletion")
        after = ("monitoring", "0015_initial_observation")
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([before])
        old = executor.loader.project_state([before]).apps

        now = timezone.now()
        task = old.get_model("monitoring", "MonitorTask").objects.create(
            name="Existing initialized task", owner="example", repo="project", status="ok",
            last_checked_at=now, check_requested_at=now, request_revision=3, schedule_revision=8,
        )
        waiting = old.get_model("monitoring", "MonitorTask").objects.create(
            name="Existing uninitialized task", owner="example", repo="waiting",
        )
        item = old.get_model("monitoring", "Detection").objects.create(
            task_id=task.pk, kind="release", generation=5, revision=2, initialized_at=now,
            last_checked_at=now, last_success_at=now, last_value={"count": 1, "sample": ["v1.2.0"]},
        )
        old.get_model("monitoring", "Detection").objects.create(task_id=waiting.pk, kind="release")
        old.get_model("monitoring", "ObservedObject").objects.create(
            detection_id=item.pk, generation=5, key="12", value="v1.2.0", details={"seen_phases": ["published"]},
            first_seen_at=now, last_seen_at=now,
        )
        old.get_model("monitoring", "RequestCache").objects.create(
            key="release-cache", etag='"saved-release"', last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
            payload=[{"id": 12, "tag": "v1.2.0"}], next_url="https://api.example.test/releases?page=2",
        )
        event = old.get_model("monitoring", "UpdateEvent").objects.create(
            detection_id=item.pk, task_name=task.name, repository="example/project", kind="release",
            event_type="release_published", new_value="v1.2.0", discovered_at=now, upstream_at=now,
        )
        channel = old.get_model("monitoring", "WebhookChannel").objects.create(
            name="Existing channel", alias="releases", target_revision=4, is_default=True,
        )
        task.channels.add(channel)
        old.get_model("monitoring", "Delivery").objects.create(
            event_id=event.pk, channel_id=channel.pk, status="retry", attempts=2, cycle_attempts=2,
            target_revision=4, payload={"event_id": str(event.pk), "new_value": "v1.2.0"},
            next_attempt_at=now + timedelta(minutes=5),
        )
        old.get_model("monitoring", "QueueRecord").objects.create(
            task_id=task.pk, kind="check", revision=3, object_name=task.name, queued_at=now,
        )
        rows = {
            name: list(old.get_model("monitoring", name).objects.order_by("pk").values())
            for name in (
                "MonitorTask", "Detection", "ObservedObject", "RequestCache", "UpdateEvent",
                "WebhookChannel", "Delivery", "QueueRecord",
            )
        }

        upgrade = MigrationExecutor(connection)
        upgrade.migrate([after])
        current = upgrade.loader.project_state([after]).apps
        for name, expected in rows.items():
            with self.subTest(model=name):
                records = current.get_model("monitoring", name).objects.order_by("pk")
                self.assertEqual(list(records.values(*expected[0])), expected)
        self.assertEqual(list(MonitorTask.objects.order_by("pk").values_list("notify_on_first_check", flat=True)),
                         [False, False])
        self.assertEqual(list(Detection.objects.order_by("pk").values_list("first_check_completed", flat=True)),
                         [True, True])
        self.assertEqual(list(MonitorTask.objects.get(pk=task.pk).channels.values_list("pk", flat=True)), [channel.pk])
        self.assertFalse(MonitorTask.objects.get(pk=waiting.pk).channels.exists())

        new_task = MonitorTask.objects.create(name="New task")
        new_item = Detection.objects.create(task=new_task, kind=Detection.Kind.RELEASE)
        new_task.refresh_from_db()
        new_item.refresh_from_db()
        self.assertTrue(new_task.notify_on_first_check)
        self.assertFalse(new_item.first_check_completed)
