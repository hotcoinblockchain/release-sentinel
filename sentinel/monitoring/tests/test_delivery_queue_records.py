from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from django.test import TestCase

from sentinel.monitoring.configuration import cancel_alert_deliveries
from sentinel.monitoring.delivery import enqueue_test, process_due, retry_failed
from sentinel.monitoring.models import Delivery, Detection, MonitorTask, QueueRecord, UpdateEvent, WebhookChannel


class DeliveryQueueRecordTests(TestCase):
    now = datetime(2026, 11, 25, 8, tzinfo=UTC)

    @patch.dict("os.environ", {"QUEUE_WEBHOOK_URL": "https://receiver.example/hooks/secret-value"})
    def test_test_notification_and_manual_replay_keep_independent_results(self):
        channel = WebhookChannel.objects.create(name="Test receiver", url_env="QUEUE_WEBHOOK_URL")
        test_batch = uuid4()
        replay_batch = uuid4()
        with patch("sentinel.monitoring.delivery.timezone.now", return_value=self.now):
            delivery = enqueue_test(channel.pk, batch_id=test_batch)
        original = QueueRecord.objects.get(batch_id=test_batch)
        self.assertEqual(original.kind, QueueRecord.Kind.TEST_NOTIFICATION)
        self.assertEqual(original.status, QueueRecord.Status.PENDING)
        self.assertEqual(original.object_name, channel.name)
        self.assertEqual(original.delivery_id, delivery.pk)

        def temporary_failure(request):
            original.refresh_from_db()
            self.assertEqual(original.status, QueueRecord.Status.RUNNING)
            self.assertEqual(original.started_at, self.now)
            raise httpx.ReadTimeout(f"Timeout requesting {request.url}", request=request)

        self.deliver(self.now, temporary_failure)
        original.refresh_from_db()
        self.assertEqual(original.status, QueueRecord.Status.RETRY)
        self.assertIsNone(original.finished_at)
        self.assertNotIn("secret-value", original.error)
        failed_at = self.now + timedelta(minutes=1)
        self.deliver(failed_at, lambda request: httpx.Response(400))
        original.refresh_from_db()
        self.assertEqual(original.status, QueueRecord.Status.FAILED)
        self.assertEqual(original.finished_at, failed_at)
        self.assertIn("HTTP 400", original.error)

        replay_at = self.now + timedelta(minutes=2)
        with patch("sentinel.monitoring.delivery.timezone.now", return_value=replay_at):
            self.assertEqual(retry_failed([delivery.pk, delivery.pk], batch_id=replay_batch), 1)
        replay = QueueRecord.objects.get(batch_id=replay_batch)
        self.assertEqual(replay.kind, QueueRecord.Kind.RETRY_DELIVERY)
        self.assertEqual(replay.revision, 1)
        self.assertEqual(replay.status, QueueRecord.Status.PENDING)
        self.assertFalse(replay.error)
        self.deliver(replay_at, lambda request: httpx.Response(204))
        replay.refresh_from_db()
        original.refresh_from_db()
        self.assertEqual(replay.status, QueueRecord.Status.SUCCEEDED)
        self.assertIn("HTTP 204", replay.result)
        self.assertEqual(original.status, QueueRecord.Status.FAILED)
        self.assertEqual(original.finished_at, failed_at)

    def test_configuration_cancels_queued_fault_replay_for_its_record(self):
        task = MonitorTask.objects.create(name="Project", owner="org", repo="repo")
        detection = Detection.objects.create(task=task, kind=Detection.Kind.TAG)
        event = UpdateEvent.objects.create(
            detection=detection, task_name=task.name, repository=task.repository, kind=detection.kind,
            event_type=UpdateEvent.Type.SOURCE_FAILED, discovered_at=self.now,
        )
        deliveries = [
            Delivery.objects.create(
                event=event, channel=WebhookChannel.objects.create(name=name),
                status=Delivery.Status.FAILED, payload={},
            )
            for name in ("First receiver", "Second receiver")
        ]
        self.assertFalse(QueueRecord.objects.exists())
        batch = uuid4()
        self.assertEqual(retry_failed([delivery.pk for delivery in deliveries], batch_id=batch), 2)
        records = list(QueueRecord.objects.filter(batch_id=batch))
        self.assertEqual(len(records), 2)
        self.assertEqual({record.task_id for record in records}, {task.pk})

        cancel_alert_deliveries([detection.pk])

        for record in records:
            record.refresh_from_db()
            self.assertEqual(record.status, QueueRecord.Status.CANCELED)
            self.assertEqual(record.delivery.status, Delivery.Status.CANCELED)
            self.assertEqual(record.error, record.delivery.last_error)
            self.assertIsNotNone(record.finished_at)

    def deliver(self, now, responder):
        with (
            patch("sentinel.monitoring.delivery.timezone.now", return_value=now),
            httpx.Client(transport=httpx.MockTransport(responder)) as client,
        ):
            self.assertEqual(process_due(client, limit=10), 1)
