from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from ..models import Delivery, MonitorTask, QueueRecord, WebhookChannel


class QueueRecordMigrationTests(TransactionTestCase):
    before = ("monitoring", "0010_registry_sources")
    after = ("monitoring", "0013_release_summaries")

    def test_backfill_only_existing_unfinished_manual_requests(self):
        executor = MigrationExecutor(connection)
        self.addCleanup(lambda: MigrationExecutor(connection).migrate([self.after]))
        executor.migrate([self.before])
        old = executor.loader.project_state([self.before]).apps
        task_model = old.get_model("monitoring", "MonitorTask")
        channel_model = old.get_model("monitoring", "WebhookChannel")
        delivery_model = old.get_model("monitoring", "Delivery")
        now = timezone.now()
        task = task_model.objects.create(
            name="已有任务", enabled=False, check_requested_at=now, request_revision=4,
            connection_requested_at=now, connection_request_revision=5,
        )
        channel = channel_model.objects.create(name="已有通道")
        test = delivery_model.objects.create(channel=channel, payload={"event_type": "test"})
        retry = delivery_model.objects.create(
            channel=channel, payload={"event_type": "test"}, status="retry", manual_retries=2,
            cycle_attempts=1, last_manual_retry_at=now, last_error="HTTP 503",
        )
        delivery_model.objects.create(channel=channel, payload={"event_type": "test"}, status="sent")
        delivery_model.objects.create(channel=channel, payload={"event_type": "regular"})

        MigrationExecutor(connection).migrate([self.after])

        check, connection_test = QueueRecord.objects.filter(task_id=task.pk).order_by("revision")
        self.assertEqual((check.kind, check.status, check.revision, check.queued_at), ("check", "pending", 4, now))
        self.assertIn("已暂停", check.result)
        self.assertEqual((connection_test.kind, connection_test.revision), ("connection_test", 5))
        self.assertEqual(QueueRecord.objects.get(delivery_id=test.pk).kind, "test_notification")
        redelivery = QueueRecord.objects.get(delivery_id=retry.pk)
        self.assertEqual((redelivery.kind, redelivery.status, redelivery.error), ("retry_delivery", "retry", "HTTP 503"))
        self.assertEqual(QueueRecord.objects.count(), 4)
        self.assertEqual(Delivery.objects.count(), 4)
        self.assertEqual(MonitorTask.objects.get(pk=task.pk).connection_requested_at, now)


class QueueRecordDeletionTests(TestCase):
    def test_deleted_targets_cancel_only_unfinished_requests(self):
        task = MonitorTask.objects.create(name="任务")
        channel = WebhookChannel.objects.create(name="通道")
        delivery = Delivery.objects.create(channel=channel, payload={"event_type": "test"})
        check = QueueRecord.objects.create(kind=QueueRecord.Kind.CHECK, task=task, object_name=task.name)
        test = QueueRecord.objects.create(
            kind=QueueRecord.Kind.TEST_NOTIFICATION, delivery=delivery, object_name=channel.name,
            status=QueueRecord.Status.RETRY,
        )
        previous = QueueRecord.objects.create(
            kind=QueueRecord.Kind.CONNECTION_TEST, task=task, object_name=task.name,
            status=QueueRecord.Status.SUCCEEDED, result="连接成功",
        )

        MonitorTask.objects.filter(pk=task.pk).delete()
        Delivery.objects.filter(pk=delivery.pk).delete()

        for record in (check, test):
            record.refresh_from_db()
            self.assertEqual(record.status, QueueRecord.Status.CANCELED)
            self.assertIsNone(record.task_id)
            self.assertIsNone(record.delivery_id)
            self.assertIsNotNone(record.finished_at)
            self.assertIn("已删除", record.error)
        previous.refresh_from_db()
        self.assertEqual((previous.status, previous.result), (QueueRecord.Status.SUCCEEDED, "连接成功"))
