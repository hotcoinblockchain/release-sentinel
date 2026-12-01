from types import SimpleNamespace
from unittest.mock import Mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from ..checking import check_connection, check_task
from ..configuration import (
    delete_monitor_task, queue_checks, queue_connection_tests, rebaseline_detections, set_tasks_enabled,
)
from ..delivery import enqueue_test, retry_failed
from ..executor import run_cycle
from ..models import Delivery, Detection, MonitorTask, ObservedObject, QueueRecord, UpdateEvent, WebhookChannel


class TaskDeletionTests(TestCase):
    def setUp(self):
        now = timezone.now()
        self.task = MonitorTask.objects.create(name="Archived task", owner="org", repo="repo")
        self.detection = self.task.detections.create(
            kind=Detection.Kind.COMMIT, rules={"branch": "main"}, last_value={"sha": "previous"}, initialized_at=now,
        )
        self.observation = ObservedObject.objects.create(
            detection=self.detection, generation=self.detection.generation, key="previous", value="previous",
            first_seen_at=now, last_seen_at=now,
        )
        self.event = UpdateEvent.objects.create(
            detection=self.detection, task_name=self.task.name, repository=self.task.repository,
            kind=self.detection.kind, event_type=UpdateEvent.Type.COMMIT_HEAD_CHANGED, discovered_at=now,
        )

    def test_delete_cancels_unfinished_work_and_preserves_history(self):
        pending, retry, sent, failed = [
            Delivery.objects.create(
                event=self.event, channel=WebhookChannel.objects.create(name=status), payload={}, status=status,
            )
            for status in (Delivery.Status.PENDING, Delivery.Status.RETRY, Delivery.Status.SENT, Delivery.Status.FAILED)
        ]
        notification_test = enqueue_test(failed.channel_id)
        self.assertEqual(queue_checks([self.task.pk]), 1)
        self.assertEqual(queue_connection_tests([self.task.pk]), 1)
        self.assertEqual(delete_monitor_task(self.task.pk), "deleted")
        self.task.refresh_from_db()
        deleted_at = self.task.deleted_at
        self.assertIsNotNone(deleted_at)
        self.assertFalse(self.task.enabled)
        self.assertIsNone(self.task.check_requested_at)
        self.assertIsNone(self.task.connection_requested_at)
        self.assertEqual(self.task.schedule_revision, 1)
        self.assertEqual(delete_monitor_task(self.task.pk), "unchanged")
        self.task.refresh_from_db()
        self.assertEqual(self.task.deleted_at, deleted_at)
        self.assertEqual(self.task.schedule_revision, 1)
        self.assertEqual(
            list(QueueRecord.objects.filter(task=self.task).values_list("status", flat=True)),
            [QueueRecord.Status.CANCELED, QueueRecord.Status.CANCELED],
        )
        for delivery, status in (
            (pending, Delivery.Status.CANCELED), (retry, Delivery.Status.CANCELED), (sent, Delivery.Status.SENT),
            (failed, Delivery.Status.FAILED), (notification_test, Delivery.Status.PENDING),
        ):
            delivery.refresh_from_db()
            self.assertEqual(delivery.status, status)
        self.detection.refresh_from_db()
        self.assertEqual(self.detection.revision, 1)
        self.assertEqual(self.detection.last_value, {"sha": "previous"})
        self.assertTrue(UpdateEvent.objects.filter(pk=self.event.pk).exists())
        self.assertTrue(ObservedObject.objects.filter(pk=self.observation.pk).exists())
        self.assertEqual(retry_failed([failed.pk]), 0)
        self.assertEqual(set_tasks_enabled([self.task.pk], True), 0)
        self.assertEqual(queue_checks([self.task.pk]), 0)
        self.assertEqual(queue_connection_tests([self.task.pk]), 0)
        self.assertEqual(rebaseline_detections([self.detection.pk]), 0)

    def test_in_flight_result_cannot_write_updates_and_worker_skips_deleted_task(self):
        channel = WebhookChannel.objects.create(name="Channel")
        self.task.channels.add(channel)
        queue_checks([self.task.pk])
        queue_connection_tests([self.task.pk])

        def scan(task, _item):
            delete_monitor_task(task.pk)
            return {"sha": "new", "message": "", "url": "", "upstream_at": ""}

        check_task(self.task.pk, SimpleNamespace(scan=scan))
        self.assertEqual(UpdateEvent.objects.filter(detection=self.detection).count(), 1)
        self.assertFalse(Delivery.objects.exists())
        self.assertEqual(ObservedObject.objects.filter(detection=self.detection).count(), 1)
        self.task.refresh_from_db()
        self.assertIsNone(self.task.last_checked_at)
        self.assertIsNone(self.task.connection_checked_at)

        collector = Mock()
        run_cycle(collector, Mock())
        check_connection(self.task.pk, collector)
        collector.scan.assert_not_called()

    def test_admin_excludes_deleted_tasks_but_keeps_history(self):
        self.client.force_login(get_user_model().objects.create_superuser("owner"))
        self.assertEqual(delete_monitor_task(self.task.pk), "deleted")
        task_list = self.client.get(reverse("admin:monitoring_monitortask_changelist"))
        self.assertNotContains(task_list, self.task.name)
        overview = self.client.get(reverse("admin:monitoring_overview"))
        self.assertEqual(overview.context["task_counts"]["paused_count"], 0)
        self.assertFalse(overview.context["detections"])
        history = self.client.get(reverse("admin:monitoring_updateevent_changelist"), {"task": self.task.pk})
        self.assertContains(history, self.task.name)
