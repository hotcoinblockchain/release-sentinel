import os
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
from django.test import TestCase

from sentinel.system_settings.models import LogRetentionSettings

from ..executor import run_cycle
from ..history_retention import cleanup_history
from ..models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel


class HistoryRetentionTests(TestCase):
    now = datetime(2026, 11, 26, 4, tzinfo=UTC)
    days = 7
    cutoff = now - timedelta(days=days)
    old = cutoff - timedelta(days=1)

    @classmethod
    def setUpTestData(cls):
        cls.task = MonitorTask.objects.create(name="History fixture", owner="fixture", repo="repo", enabled=False)
        cls.detection = Detection.objects.create(task=cls.task, kind=Detection.Kind.TAG, initialized_at=cls.old)
        cls.channel = WebhookChannel.objects.create(name="History fixture channel", url_env="TEST_RETENTION_WEBHOOK")

    def configure_finite(self):
        LogRetentionSettings.objects.update_or_create(pk=1, defaults={"retention_days": self.days})

    def event(self, discovered_at, *, detection=None, incident_id=None):
        detection = detection or self.detection
        return UpdateEvent.objects.create(
            detection=detection,
            task_name=self.task.name,
            repository=self.task.repository,
            kind=detection.kind,
            event_type=UpdateEvent.Type.SOURCE_FAILED if incident_id is not None else UpdateEvent.Type.TAG_CREATED,
            new_value="v1",
            discovered_at=discovered_at,
            incident_id=incident_id,
        )

    def delivery(self, event, status, updated_at):
        delivery = Delivery.objects.create(
            event=event, channel=self.channel, status=status, payload={"event_type": "test"}, next_attempt_at=updated_at,
        )
        Delivery.objects.filter(pk=delivery.pk).update(updated_at=updated_at)
        return delivery

    def cleanup_at(self, now):
        with patch("sentinel.monitoring.history_retention.timezone.now", return_value=now):
            cleanup_history()

    def test_permanent_policy_does_not_delete_or_record_cleanup(self):
        policy, _ = LogRetentionSettings.objects.get_or_create(pk=1)
        event = self.event(self.old)
        delivery = self.delivery(event, Delivery.Status.SENT, self.old)

        self.cleanup_at(self.now)

        self.assertTrue(UpdateEvent.objects.filter(pk=event.pk).exists())
        self.assertTrue(Delivery.objects.filter(pk=delivery.pk).exists())
        policy.refresh_from_db()
        self.assertIsNone(policy.retention_days)
        self.assertIsNone(policy.last_cleanup_at)

    def test_finite_policy_preserves_active_dependencies_and_baselines(self):
        self.configure_finite()
        baseline = ObservedObject.objects.create(
            detection=self.detection, generation=1, key="v1", value="sha", first_seen_at=self.old, last_seen_at=self.old,
        )
        self.event(self.old)
        self.delivery(self.event(self.old), Delivery.Status.SENT, self.old)
        self.delivery(None, Delivery.Status.FAILED, self.old)
        closed_failure = self.event(self.old, incident_id=uuid4())
        self.delivery(closed_failure, Delivery.Status.CANCELED, self.old)

        at_cutoff = self.event(self.cutoff)
        boundary = self.delivery(at_cutoff, Delivery.Status.SENT, self.cutoff)
        with_recent_delivery = self.event(self.old)
        recent = self.delivery(with_recent_delivery, Delivery.Status.SENT, self.now)
        with_pending = self.event(self.old)
        pending = self.delivery(with_pending, Delivery.Status.PENDING, self.old)
        with_retry = self.event(self.old)
        retry = self.delivery(with_retry, Delivery.Status.RETRY, self.old)
        incident = uuid4()
        active = Detection.objects.create(task=self.task, kind=Detection.Kind.RELEASE, incident_id=incident)
        active_failure = self.event(self.old, detection=active, incident_id=incident)
        active_sent = self.delivery(active_failure, Delivery.Status.SENT, self.old)

        self.cleanup_at(self.now)

        self.assertEqual(
            set(UpdateEvent.objects.values_list("pk", flat=True)),
            {at_cutoff.pk, with_recent_delivery.pk, with_pending.pk, with_retry.pk, active_failure.pk},
        )
        self.assertEqual(
            set(Delivery.objects.values_list("pk", flat=True)), {boundary.pk, recent.pk, pending.pk, retry.pk, active_sent.pk},
        )
        self.assertTrue(ObservedObject.objects.filter(pk=baseline.pk).exists())
        self.detection.refresh_from_db()
        self.assertEqual(self.detection.initialized_at, self.old)
        self.assertEqual(LogRetentionSettings.objects.get(pk=1).last_cleanup_at, self.now)

    @patch("sentinel.monitoring.history_retention.CLEANUP_BATCH_SIZE", 1)
    def test_one_batch_per_cycle_and_daily_interval_after_completed_sweep(self):
        self.configure_finite()
        for _ in range(3):
            self.delivery(self.event(self.old), Delivery.Status.FAILED, self.old)

        for remaining in (2, 1):
            self.cleanup_at(self.now)
            self.assertEqual(UpdateEvent.objects.count(), remaining)
            self.assertEqual(Delivery.objects.count(), remaining)
            self.assertIsNone(LogRetentionSettings.objects.get(pk=1).last_cleanup_at)

        self.cleanup_at(self.now)
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())
        self.assertEqual(LogRetentionSettings.objects.get(pk=1).last_cleanup_at, self.now)

        event = self.event(self.old)
        self.cleanup_at(self.now + timedelta(hours=23))
        self.assertTrue(UpdateEvent.objects.filter(pk=event.pk).exists())
        due = self.now + timedelta(days=1)
        self.cleanup_at(due)
        self.assertFalse(UpdateEvent.objects.filter(pk=event.pk).exists())
        self.assertEqual(LogRetentionSettings.objects.get(pk=1).last_cleanup_at, due)

    @patch.dict(os.environ, {"TEST_RETENTION_WEBHOOK": "https://receiver.example/retention"})
    def test_worker_runs_cleanup_after_delivering_with_no_due_task(self):
        self.configure_finite()
        expired_event = self.event(self.old)
        expired_delivery = self.delivery(expired_event, Delivery.Status.SENT, self.old)
        queued_event = self.event(self.old)
        queued = self.delivery(queued_event, Delivery.Status.PENDING, self.old)
        collector = Mock()

        def respond(request):
            self.assertEqual(request.method, "POST")
            self.assertTrue(Delivery.objects.filter(pk=expired_delivery.pk).exists())
            return httpx.Response(204)

        with (
            patch("sentinel.monitoring.history_retention.timezone.now", return_value=self.now),
            httpx.Client(transport=httpx.MockTransport(respond)) as client,
        ):
            run_cycle(collector, client)

        collector.scan.assert_not_called()
        self.assertFalse(UpdateEvent.objects.filter(pk=expired_event.pk).exists())
        queued.refresh_from_db()
        self.assertEqual((queued.status, queued.updated_at), (Delivery.Status.SENT, self.now))
        self.assertTrue(UpdateEvent.objects.filter(pk=queued_event.pk).exists())
