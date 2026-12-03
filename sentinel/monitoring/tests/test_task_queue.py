from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from sentinel.monitoring.checking import check_connection, check_task
from sentinel.monitoring.configuration import (
    queue_checks, queue_connection_tests, save_task_configuration, set_tasks_enabled,
)
from sentinel.monitoring.models import Detection, MonitorTask, QueueRecord
from sentinel.monitoring.source_errors import SourceError


class TaskQueueTests(TestCase):
    rules = {Detection.Kind.RELEASE: {"include_prereleases": False}, Detection.Kind.TAG: {}}

    def setUp(self):
        self.task = MonitorTask(name="Repository", owner="org", repo="repository")
        save_task_configuration(self.task, self.rules)

    def test_manual_check_reports_start_partial_failure_and_terminal_snapshot(self):
        batch = uuid4()
        self.assertEqual(queue_checks([self.task.pk, self.task.pk], batch_id=batch), 1)
        record = QueueRecord.objects.get(batch_id=batch)
        self.assertEqual(record.status, QueueRecord.Status.PENDING)

        def scan(task, detection):
            record.refresh_from_db()
            self.assertEqual(record.status, QueueRecord.Status.RUNNING)
            self.assertIsNotNone(record.started_at)
            if detection.kind == Detection.Kind.TAG:
                raise SourceError("authorization", "Access denied")
            return []

        check_task(self.task.pk, SimpleNamespace(scan=scan))
        record.refresh_from_db()
        self.assertEqual(record.status, QueueRecord.Status.FAILED)
        self.assertEqual(record.error, "Tag [authorization] Access denied")
        self.assertIn("成功 1 项", record.result)
        self.assertIsNotNone(record.finished_at)
        self.task.refresh_from_db()
        self.assertIsNone(self.task.check_requested_at)
        check_task(self.task.pk, Mock(scan=Mock(return_value=[])))
        record.refresh_from_db()
        self.assertEqual(record.status, QueueRecord.Status.FAILED)
        self.assertEqual(QueueRecord.objects.count(), 1)

    def test_paused_task_retains_its_check_and_accepts_connection_tests(self):
        self.assertEqual(queue_checks([self.task.pk]), 1)
        set_tasks_enabled([self.task.pk], False)
        self.assertEqual(queue_checks([self.task.pk]), 0)
        self.assertEqual(queue_connection_tests([self.task.pk]), 1)
        check = QueueRecord.objects.get(kind=QueueRecord.Kind.CHECK)
        connection = QueueRecord.objects.get(kind=QueueRecord.Kind.CONNECTION_TEST)
        self.assertEqual(check.status, QueueRecord.Status.PENDING)
        self.assertIn("已暂停", check.result)
        collector = Mock(scan=Mock(side_effect=SourceError("timeout", "Request timed out")))
        check_connection(self.task.pk, collector)
        connection.refresh_from_db()
        self.assertEqual(connection.status, QueueRecord.Status.FAILED)
        self.assertIn("Request timed out", connection.error)
        set_tasks_enabled([self.task.pk], True)
        check_task(self.task.pk, Mock(scan=Mock(return_value=[])))
        check.refresh_from_db()
        self.assertEqual(check.status, QueueRecord.Status.SUCCEEDED)

    def test_requeued_connection_supersedes_old_request_without_overwriting_new_row(self):
        queue_connection_tests([self.task.pk])
        original = QueueRecord.objects.get()
        batch = uuid4()

        def requeue(task, detection):
            if detection.kind == Detection.Kind.TAG:
                queue_connection_tests([self.task.pk], batch_id=batch)
            return []

        check_connection(self.task.pk, Mock(scan=Mock(side_effect=SourceError("timeout", "Timed out"))))
        original.refresh_from_db()
        self.assertEqual(original.status, QueueRecord.Status.FAILED)
        queue_connection_tests([self.task.pk])
        request = QueueRecord.objects.latest("id")
        check_connection(self.task.pk, Mock(scan=Mock(side_effect=requeue)))
        request.refresh_from_db()
        self.assertEqual(request.status, QueueRecord.Status.CANCELED)
        self.assertIn("新请求", request.error)
        replacement = QueueRecord.objects.latest("id")
        self.assertEqual(replacement.batch_id, batch)
        self.assertEqual(replacement.status, QueueRecord.Status.PENDING)
        check_connection(self.task.pk, Mock(scan=Mock(return_value=[])))
        replacement.refresh_from_db()
        self.assertEqual(replacement.status, QueueRecord.Status.SUCCEEDED)
        original.refresh_from_db()
        self.assertEqual(original.status, QueueRecord.Status.FAILED)

    def test_github_connection_wait_keeps_previous_result_and_resumes_same_record(self):
        queue_connection_tests([self.task.pk])
        check_connection(self.task.pk, Mock(scan=Mock(return_value=[])))
        self.task.refresh_from_db()
        previous_checked = self.task.connection_checked_at
        retry_at = timezone.now() + timedelta(minutes=5)
        queue_connection_tests([self.task.pk])
        record = QueueRecord.objects.latest("id")
        check_connection(self.task.pk, Mock(scan=Mock(side_effect=SourceError("rate_limit", "正在冷却", retry_at))))
        self.task.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual(record.status, QueueRecord.Status.PENDING)
        self.assertEqual(record.available_at, retry_at)
        self.assertEqual(self.task.connection_checked_at, previous_checked)
        self.assertEqual(self.task.connection_status, MonitorTask.ConnectionStatus.OK)
        self.assertIsNotNone(self.task.connection_requested_at)

        check_connection(self.task.pk, Mock(scan=Mock(return_value=[])))
        record.refresh_from_db()
        self.assertEqual(record.status, QueueRecord.Status.SUCCEEDED)
        self.assertIsNone(record.available_at)

    def test_running_check_defers_if_configuration_changes(self):
        queue_checks([self.task.pk])
        record = QueueRecord.objects.get()

        def reconfigure(*unused):
            self.task.repo = "moved"
            save_task_configuration(self.task, self.rules)
            return []

        check_task(self.task.pk, Mock(scan=Mock(side_effect=reconfigure)))
        record.refresh_from_db()
        self.assertEqual(record.status, QueueRecord.Status.PENDING)
        self.assertIn("配置已更新", record.result)
        self.assertIsNone(record.finished_at)
        check_task(self.task.pk, Mock(scan=Mock(return_value=[])))
        record.refresh_from_db()
        self.assertEqual(record.status, QueueRecord.Status.SUCCEEDED)
