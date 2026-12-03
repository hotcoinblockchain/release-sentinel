from datetime import timedelta
from unittest.mock import Mock, patch

import httpx
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from sentinel.monitoring.checking import check_connection, check_task
from sentinel.monitoring.configuration import save_task_configuration
from sentinel.monitoring.delivery import process_due
from sentinel.monitoring.models import Detection, MonitorTask, QueueRecord, WebhookChannel
from sentinel.monitoring.source_errors import SourceError

from .authentication import issue_key


class QueueCorrelationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("queue-api-admin")
        cls.task = cls.create_task("Project")

    @staticmethod
    def create_task(name, **options):
        task = MonitorTask(name=name, owner="example", repo="project", **options)
        save_task_configuration(task, {Detection.Kind.TAG: {}})
        return task

    def setUp(self):
        self.client = APIClient()
        self.authenticate(self.admin)

    def authenticate(self, user):
        _, token = issue_key(name="Queue API key", user=user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def queue_check(self):
        response = self.client.post(f"/api/v1/tasks/{self.task.pk}/check/")
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(response.data["items"][0]["id"], self.task.pk)
        return response.data

    def get_record(self, batch_id, receipt, **filters):
        response = self.client.get("/api/v1/queue-records/", {"batch_id": batch_id, **filters})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 1)
        record = response.data["results"][0]
        self.assertEqual(record["id"], receipt["queue_record_id"])
        self.assertEqual(record["queued_at"], receipt["queued_at"])
        self.assertEqual(record["revision"], receipt["revision"])
        return record

    def test_a_new_check_preserves_each_accepted_requests_actual_result(self):
        collector = Mock(scan=Mock(return_value=[]))
        check_task(self.task.pk, collector)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, MonitorTask.Status.OK)

        first = self.queue_check()
        first_receipt = first["items"][0]
        pending = self.get_record(first["batch_id"], first_receipt, task_id=self.task.pk)
        self.assertEqual(pending["status"], "pending")
        self.assertIsNone(pending["available_at"])
        self.assertIsNone(pending["started_at"])
        self.assertIsNone(pending["finished_at"])

        second = self.queue_check()
        second_receipt = second["items"][0]
        self.assertGreater(second_receipt["revision"], first_receipt["revision"])
        collector.scan.side_effect = SourceError("timeout", "Project scan timed out")
        check_task(self.task.pk, collector)

        third = self.queue_check()
        collector.scan.side_effect = None
        check_task(self.task.pk, collector)

        canceled = self.get_record(first["batch_id"], first_receipt)
        self.assertEqual(canceled["status"], "canceled")
        self.assertIn("新请求", canceled["error"])
        self.assertIsNotNone(canceled["finished_at"])
        failed = self.get_record(second["batch_id"], second_receipt)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("Project scan timed out", failed["error"])
        succeeded = self.get_record(third["batch_id"], third["items"][0])
        self.assertEqual(succeeded["status"], "succeeded")
        self.assertIsNotNone(succeeded["started_at"])
        self.assertIsNotNone(succeeded["finished_at"])

    def test_queue_deferral_exposes_earliest_start_time_and_waiting_reason(self):
        receipt = self.queue_check()
        available = timezone.now() + timedelta(minutes=10)
        reason = "GitHub 主要额度已用完"
        item = receipt["items"][0]
        QueueRecord.objects.filter(pk=item["queue_record_id"]).update(available_at=available, result=reason)

        record = self.get_record(receipt["batch_id"], item)
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["result"], reason)
        self.assertEqual(parse_datetime(record["available_at"]), available)
        self.assertIsNone(record["started_at"])
        self.assertEqual(record["error"], "")

        detail = self.client.get(f"/api/v1/queue-records/{record['id']}/")
        self.assertEqual(detail.data["available_at"], record["available_at"])
        schema = self.client.get("/api/v1/openapi.json").json()
        field = schema["components"]["schemas"]["QueueRecord"]["properties"]["available_at"]
        self.assertEqual(field["format"], "date-time")
        self.assertTrue(field["nullable"])

    def test_batch_includes_only_accepted_receipts_and_keeps_cancellation_queryable(self):
        other = self.create_task("Second Project")
        paused = self.create_task("Paused Project", enabled=False)
        path = "/api/v1/tasks/bulk-action/"
        response = self.client.post(path, {"ids": [other.pk, self.task.pk, paused.pk], "action": "check"}, format="json")
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(response.data["queued"], 2)
        first, second, rejected = response.data["items"]
        self.assertEqual(rejected["result"], "failed")
        self.assertNotIn("queue_record_id", rejected)
        batch_id = response.data["batch_id"]
        newest, older = sorted((first, second), key=lambda item: item["queue_record_id"], reverse=True)

        collector = Mock(scan=Mock(return_value=[]))
        check_task(newest["id"], collector)
        page = self.client.get("/api/v1/queue-records/", {"batch_id": batch_id, "page_size": 1})
        self.assertEqual(page.data["count"], 2)
        self.assertEqual(page.data["results"][0]["id"], newest["queue_record_id"])
        self.assertEqual(page.data["results"][0]["status"], "succeeded")
        next_page = self.client.get(page.data["next"])
        self.assertEqual(next_page.data["results"][0]["id"], older["queue_record_id"])
        self.assertEqual(next_page.data["results"][0]["status"], "pending")
        self.assertIsNone(next_page.data["next"])

        deletion = self.client.delete(f"/api/v1/tasks/{older['id']}/")
        self.assertEqual(deletion.status_code, 204, deletion.data)
        canceled = self.get_record(batch_id, older, task_id=older["id"])
        self.assertEqual(canceled["status"], "canceled")
        self.assertIsNotNone(canceled["finished_at"])

        response = self.client.post(path, {"ids": [older["id"], paused.pk], "action": "check"}, format="json")
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["queued"], 0)
        self.assertIsNone(response.data["batch_id"])
        self.assertEqual(QueueRecord.objects.count(), 2)

        connection = self.client.post(path, {"ids": [paused.pk], "action": "test-connection"}, format="json")
        self.assertEqual(connection.status_code, 202, connection.data)
        check_connection(paused.pk, collector)
        result = self.get_record(connection.data["batch_id"], connection.data["items"][0])
        self.assertEqual(result["kind"], "connection_test")
        self.assertEqual(result["status"], "succeeded")

    @patch.dict("os.environ", {"QUEUE_WEBHOOK_URL": "https://receiver.example.test/hooks"})
    def test_test_notification_and_retry_receipts_identify_independent_attempts(self):
        channel = WebhookChannel.objects.create(name="Test receiver", url_env="QUEUE_WEBHOOK_URL")
        test_response = self.client.post(f"/api/v1/channels/{channel.pk}/test/")
        self.assertEqual(test_response.status_code, 202, test_response.data)
        test_receipt = test_response.data
        self.assertEqual(test_receipt["channel_id"], channel.pk)
        original = self.get_record(test_receipt["batch_id"], test_receipt, channel_id=channel.pk)
        self.assertEqual(original["kind"], "test_notification")
        self.assertEqual(original["delivery_id"], test_receipt["delivery_id"])
        self.assertEqual(original["status"], "pending")
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(400))) as http:
            self.assertEqual(process_due(http, limit=1), 1)

        retry_response = self.client.post(f"/api/v1/deliveries/{original['delivery_id']}/retry/")
        self.assertEqual(retry_response.status_code, 202, retry_response.data)
        retry_receipt = retry_response.data
        self.assertEqual(retry_receipt["delivery_id"], test_receipt["delivery_id"])
        self.assertEqual(retry_receipt["channel_id"], test_receipt["channel_id"])
        self.assertGreater(retry_receipt["revision"], test_receipt["revision"])
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(204))) as http:
            self.assertEqual(process_due(http, limit=1), 1)

        replay = self.get_record(retry_receipt["batch_id"], retry_receipt)
        self.assertEqual(replay["kind"], "retry_delivery")
        self.assertEqual(replay["status"], "succeeded")
        self.assertIn("HTTP 204", replay["result"])
        original = self.get_record(test_receipt["batch_id"], test_receipt)
        self.assertEqual(original["status"], "failed")
        self.assertIn("HTTP 400", original["error"])

        channel_viewer = get_user_model().objects.create_user("queue-channel-viewer")
        channel_viewer.user_permissions.add(Permission.objects.get(codename="view_webhookchannel"))
        self.authenticate(channel_viewer)
        self.get_record(test_receipt["batch_id"], test_receipt)
        hidden = self.client.get("/api/v1/queue-records/", {"batch_id": retry_receipt["batch_id"]})
        self.assertEqual(hidden.status_code, 200, hidden.data)
        self.assertEqual(hidden.data["count"], 0)
