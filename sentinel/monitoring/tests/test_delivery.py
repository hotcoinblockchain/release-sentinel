import json
import os
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import patch

import httpx
from django.db import connection
from django.test import TransactionTestCase

from sentinel.monitoring.delivery import enqueue_test, process_due, retry_failed
from sentinel.monitoring.models import Delivery, Detection, MonitorTask, UpdateEvent, WebhookChannel


class WebhookDeliveryTests(TransactionTestCase):
    now = datetime(2026, 11, 25, 8, tzinfo=UTC)

    @patch.dict(os.environ, {"TEST_RECEIVER_A": "https://webhook.example/a", "TEST_RECEIVER_B": "https://webhook.example/b"})
    def test_event_deliveries_are_independent_and_resume_persistent_retry(self):
        task = MonitorTask.objects.create(name="Project", owner="org", repo="repo")
        detection = Detection.objects.create(task=task, kind=Detection.Kind.TAG)
        event = UpdateEvent.objects.create(
            detection=detection,
            task_name=task.name,
            repository=task.repository,
            kind=detection.kind,
            event_type=UpdateEvent.Type.TAG_CREATED,
            new_value="v1",
            discovered_at=self.now,
        )
        first = WebhookChannel.objects.create(name="A", url_env="TEST_RECEIVER_A")
        second = WebhookChannel.objects.create(name="B", url_env="TEST_RECEIVER_B")
        sent = Delivery.objects.create(event=event, channel=first, payload=event.webhook_payload(), next_attempt_at=self.now)
        retry = Delivery.objects.create(event=event, channel=second, payload=event.webhook_payload(), next_attempt_at=self.now)
        calls = []
        server_retry = self.now + timedelta(minutes=7)

        def post(request):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(request.method, "POST")
            self.assertEqual(json.loads(request.content), event.webhook_payload())
            calls.append(request.url.path)
            if request.url.path == "/b" and calls.count("/b") == 1:
                return httpx.Response(429, headers={"Retry-After": format_datetime(server_retry, usegmt=True)})
            return httpx.Response(204)

        self.assertEqual(self._tick(self.now, post), 2)
        sent.refresh_from_db()
        retry.refresh_from_db()
        self.assertEqual((sent.status, sent.attempts), (Delivery.Status.SENT, 1))
        self.assertEqual((retry.status, retry.attempts, retry.next_attempt_at), (Delivery.Status.RETRY, 1, server_retry))

        self.assertEqual(self._tick(self.now + timedelta(minutes=1), post), 0)
        self.assertEqual(self._tick(server_retry, post), 1)
        self.assertEqual(self._tick(server_retry + timedelta(hours=1), post), 0)
        retry.refresh_from_db()
        self.assertEqual((retry.status, retry.attempts, retry.next_attempt_at), (Delivery.Status.SENT, 2, None))
        self.assertEqual(calls, ["/a", "/b", "/b"])
        self.assertEqual(UpdateEvent.objects.count(), 1)

    @patch.dict(os.environ, {"TEST_RECEIVER_A": "https://webhook.example/invalid?token=sample-secret"})
    def test_exhausted_attempts_and_manual_resend_preserve_history(self):
        channel = WebhookChannel.objects.create(name="A", url_env="TEST_RECEIVER_A")
        with patch("sentinel.monitoring.delivery.timezone.now", return_value=self.now):
            delivery = enqueue_test(channel.pk)
        self.assertEqual(delivery.payload["event_type"], "test")
        self.assertTrue(delivery.payload["event_id"].startswith("test-"))
        self.assertIsNone(delivery.event)

        def timeout(request):
            raise httpx.ReadTimeout(f"timeout on {request.url}", request=request)

        for minutes, next_minutes in [(0, 1), (1, 6), (6, 21), (21, None)]:
            with self.assertLogs("sentinel.monitoring.delivery", "WARNING") as logs:
                self.assertEqual(self._tick(self.now + timedelta(minutes=minutes), timeout), 1)
            delivery.refresh_from_db()
            self.assertNotIn("sample-secret", delivery.last_error + " ".join(logs.output))
            if next_minutes is not None:
                self.assertEqual(delivery.status, Delivery.Status.RETRY)
                self.assertEqual(delivery.next_attempt_at, self.now + timedelta(minutes=next_minutes))
        self.assertEqual((delivery.status, delivery.attempts), (Delivery.Status.FAILED, 4))
        self.assertIsNone(delivery.next_attempt_at)

        retry_now = self.now + timedelta(minutes=22)
        with patch("sentinel.monitoring.delivery.timezone.now", return_value=retry_now):
            self.assertEqual(retry_failed([delivery.pk]), 1)
            self.assertEqual(retry_failed([delivery.pk]), 0)
        self.assertEqual(self._tick(retry_now, lambda request: httpx.Response(202)), 1)
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.attempts, delivery.cycle_attempts), (Delivery.Status.SENT, 5, 1))
        self.assertEqual((delivery.manual_retries, delivery.last_manual_retry_at), (1, retry_now))
        self.assertEqual(Delivery.objects.count(), 1)

    @patch.dict(os.environ, {"TEST_RECEIVER_A": "https://webhook.example/events"})
    def test_disabled_channel_stays_queued_and_redirect_is_not_success(self):
        channel = WebhookChannel.objects.create(name="A", url_env="TEST_RECEIVER_A")
        with patch("sentinel.monitoring.delivery.timezone.now", return_value=self.now):
            delivery = enqueue_test(channel.pk)
        WebhookChannel.objects.filter(pk=channel.pk).update(enabled=False)

        requests = []

        def redirect(request):
            requests.append(request.url.path)
            return httpx.Response(302, headers={"Location": "/other"})

        self.assertEqual(self._tick(self.now, redirect), 0)
        with patch("sentinel.monitoring.delivery.timezone.now", return_value=self.now):
            explicit = enqueue_test(channel.pk)
        self.assertTrue(explicit.allow_disabled)
        self.assertEqual(self._tick(self.now, redirect), 1)
        explicit.refresh_from_db()
        channel.refresh_from_db()
        self.assertEqual(explicit.status, Delivery.Status.FAILED)
        self.assertFalse(channel.enabled)
        WebhookChannel.objects.filter(pk=channel.pk).update(enabled=True)
        self.assertEqual(self._tick(self.now, redirect), 1)
        delivery.refresh_from_db()
        self.assertEqual(requests, ["/events", "/events"])
        self.assertEqual((delivery.status, delivery.response_status), (Delivery.Status.FAILED, 302))

    def _tick(self, now, handler):
        with (
            patch("sentinel.monitoring.delivery.timezone.now", return_value=now),
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
        ):
            return process_due(client, limit=10)
