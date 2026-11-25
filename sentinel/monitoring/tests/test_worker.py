import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from django.core.management import CommandError, call_command
from django.db import connections
from django.test import TestCase, override_settings
from django.utils import timezone

from sentinel.monitoring.delivery import enqueue_test
from sentinel.monitoring.executor import executor_lock, run_cycle
from sentinel.monitoring.github import GitHubClient
from sentinel.monitoring.models import Delivery, GitHubThrottle, MonitorTask, WebhookChannel, WorkerHeartbeat


class WorkerTests(TestCase):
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
