import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
from django.core.management import CommandError, call_command
from django.db import connections
from django.test import TestCase, override_settings
from django.utils import timezone

from sentinel.monitoring.configuration import queue_checks
from sentinel.monitoring.delivery import enqueue_test
from sentinel.monitoring.executor import executor_lock, run_cycle
from sentinel.monitoring.github import GitHubClient
from sentinel.monitoring.github_rate_limits import token_fingerprint
from sentinel.monitoring.models import (
    Delivery, Detection, GitHubRateLimit, GitHubThrottle, GitHubTokenAccount, MonitorTask, QueueRecord, WebhookChannel,
    WorkerHeartbeat,
)


class WorkerTests(TestCase):
    @override_settings(WORKER_BATCH_SIZE=2)
    @patch.dict(os.environ, {"FIRST_PAT": "first-token", "SECOND_PAT": "second-token", "OTHER_PAT": "other-token"})
    def test_worker_defers_queued_checks_by_account_and_resumes_original_requests(self):
        now = timezone.now()
        retry_at = now + timedelta(minutes=15)
        token_tasks = []
        for index, (env, token, account) in enumerate((
            ("FIRST_PAT", "first-token", 100), ("SECOND_PAT", "second-token", 100), ("OTHER_PAT", "other-token", 200),
            ("", "", None),
        )):
            task = MonitorTask.objects.create(name=f"Task {index}", owner="org", repo=f"repo-{index}", token_env=env)
            Detection.objects.create(task=task, kind=Detection.Kind.TAG)
            token_tasks.append(task)
            if token:
                GitHubTokenAccount.objects.create(fingerprint=token_fingerprint(token), account_id=account)
        GitHubRateLimit.objects.create(scope="account:100", next_allowed_at=retry_at)
        queue_checks([task.pk for task in token_tasks[:3]])
        collector = Mock(scan=Mock(return_value=[]))

        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(204))) as http:
            run_cycle(collector, http)
            self.assertEqual([call.args[0].pk for call in collector.scan.call_args_list],
                             [task.pk for task in token_tasks[2:]])
            deferred = list(QueueRecord.objects.filter(task__in=token_tasks[:2]).order_by("task_id"))
            self.assertEqual([record.available_at for record in deferred], [retry_at, retry_at])
            self.assertTrue(all(record.status == QueueRecord.Status.PENDING and record.started_at is None for record in deferred))
            self.assertTrue(all("额度" in record.result for record in deferred))
            self.assertFalse(Detection.objects.filter(task__in=token_tasks[:2], consecutive_failures__gt=0).exists())
            tickets = [record.pk for record in deferred]

            GitHubRateLimit.objects.filter(scope="account:100").update(next_allowed_at=now - timedelta(seconds=1))
            collector.scan.reset_mock()
            run_cycle(collector, http)
            self.assertEqual([call.args[0].pk for call in collector.scan.call_args_list],
                             [task.pk for task in token_tasks[:2]])
            self.assertEqual(QueueRecord.objects.filter(pk__in=tickets, status=QueueRecord.Status.SUCCEEDED,
                                                       available_at__isnull=True).count(), 2)

    def test_check_command_uses_worker_lock_and_resolves_sqlite_alias(self):
        task = MonitorTask.objects.create(name="Project", owner="org", repo="repo")
        database = connections["default"].settings_dict
        with TemporaryDirectory() as directory:
            database_path = Path(directory) / "db.sqlite3"
            database_path.touch()
            alias = Path(directory) / "alias.sqlite3"
            alias.symlink_to(database_path)
            with patch.dict(database, {"NAME": database_path}), executor_lock():
                with (
                    patch.dict(database, {"NAME": alias}),
                    patch("sentinel.monitoring.management.commands.check_monitor.check_task") as check,
                    self.assertRaisesMessage(CommandError, "An executor is already running"),
                ):
                    call_command("check_monitor", task_id=task.pk)
                check.assert_not_called()
            with patch.dict(database, {"NAME": alias}), executor_lock():
                pass

    @override_settings(WORKER_BATCH_SIZE=1, DELIVERY_BATCH_SIZE=1)
    @patch.dict(os.environ, {"TEST_WORKER_RECEIVER": "https://webhook.example/events"})
    def test_worker_delivers_during_global_throttle_and_prioritizes_queued_checks(self):
        now = timezone.now()
        MonitorTask.objects.create(name="Regular", owner="org", repo="repo", next_check_at=now)
        queued = MonitorTask.objects.create(
            name="Queued", owner="org", repo="repo", check_requested_at=now, next_check_at=now + timedelta(hours=1)
        )
        MonitorTask.objects.create(name="Paused", owner="org", repo="repo", enabled=False, check_requested_at=now)
        channel = WebhookChannel.objects.create(name="Receiver", url_env="TEST_WORKER_RECEIVER")
        first = enqueue_test(channel.pk)
        second = enqueue_test(channel.pk)
        throttle = GitHubThrottle.objects.create(pk=1, next_allowed_at=now + timedelta(minutes=1))

        with (
            httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(204))) as client,
            patch("sentinel.monitoring.executor.check_task") as check,
        ):
            github = GitHubClient(client)
            run_cycle(github, client)
            check.assert_not_called()
            first.refresh_from_db()
            second.refresh_from_db()
            self.assertEqual((first.status, second.status), (Delivery.Status.SENT, Delivery.Status.PENDING))

            throttle.delete()
            run_cycle(github, client)
            check.assert_called_once_with(queued.pk, github)
            second.refresh_from_db()
            self.assertEqual(second.status, Delivery.Status.SENT)
        heartbeat = WorkerHeartbeat.objects.get(pk=1)
        self.assertIsNotNone(heartbeat.last_seen_at)
        self.assertIsNotNone(heartbeat.last_check_at)
