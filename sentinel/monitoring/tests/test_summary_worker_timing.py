from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from io import StringIO
from threading import Event
from unittest.mock import Mock, patch

import httpx
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from sentinel.system_settings.llm import Completion
from sentinel.system_settings.models import LLMProvider

from .. import release_summaries
from ..checking import check_task
from ..configuration import save_task_configuration
from ..models import Delivery, Detection, MonitorTask, ReleaseSummary, WebhookChannel


class SummaryWorkerTimingTests(TransactionTestCase):
    def setUp(self):
        provider = LLMProvider.objects.create(
            name="Test model", alias="timing", base_url="http://127.0.0.1:9000/v1", model="fixture",
        )
        self.task = MonitorTask(
            name="Release", owner="org", repo="project", release_summary_enabled=True,
            release_summary_provider=provider,
        )
        save_task_configuration(self.task, {Detection.Kind.RELEASE: {"include_prereleases": False}})
        self.task.channels.add(WebhookChannel.objects.create(name="Receiver", url_env="TIMING_WEBHOOK"))
        self.collector = Mock(scan=Mock(return_value=[self.release(1)]))
        check_task(self.task.pk, self.collector)

    @staticmethod
    def release(release_id):
        return {
            "id": release_id, "tag": f"v{release_id}", "title": "Release", "draft": False,
            "prerelease": False, "upstream_at": None, "url": f"https://github.com/org/project/releases/tag/v{release_id}",
            "release_notes": "Notes", "_summary_body": "Release Notes",
        }

    def test_worker_starts_and_saves_summary_during_another_source_check(self):
        now = timezone.now()
        MonitorTask.objects.filter(pk=self.task.pk).update(next_check_at=now - timedelta(seconds=1))
        slow_task = MonitorTask.objects.create(name="Slow GitLab", source=MonitorTask.Source.GITLAB, next_check_at=now)
        Detection.objects.create(task=slow_task, kind=Detection.Kind.TAG, rules={})
        slow_scan_started = Event()
        saved = Event()
        tick = release_summaries.ReleaseSummaryWorker.tick

        def tick_during_slow_scan(worker):
            # Shared-memory SQLite can reject overlapping writers instead of waiting.
            if slow_scan_started.is_set() and not saved.is_set():
                tick(worker)
                if ReleaseSummary.objects.filter(status=ReleaseSummary.Status.SUCCEEDED).exists():
                    saved.set()

        def scan(task, detection):
            if task.pk == self.task.pk:
                return [self.release(1), self.release(2)]
            slow_scan_started.set()
            release_summaries.wake_release_summaries()
            self.assertTrue(saved.wait(3), "摘要仍在等待慢数据源完成")
            self.assertEqual(ReleaseSummary.objects.get().status, ReleaseSummary.Status.SUCCEEDED)
            self.assertEqual(Delivery.objects.get().payload["release_summary"]["text"], "摘要")
            return []

        def generate(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            return Completion("摘要", "fixture", 1)

        self.collector.scan.side_effect = scan
        command = "sentinel.monitoring.management.commands.monitor_worker"
        webhook = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(204)))
        with (
            patch.dict("os.environ", {"TIMING_WEBHOOK": "http://127.0.0.1:9000/notify"}),
            patch(f"{command}.SourceClient", return_value=self.collector),
            patch(f"{command}.executor_lock", side_effect=nullcontext),
            patch(f"{command}.httpx.Client", return_value=webhook),
            patch(f"{command}.time.sleep", side_effect=KeyboardInterrupt),
            patch.object(release_summaries, "generate", side_effect=generate) as model,
            patch.object(release_summaries.ReleaseSummaryWorker, "tick", tick_during_slow_scan),
        ):
            call_command("monitor_worker", stdout=StringIO())
            model.assert_called_once()
        self.assertEqual(Delivery.objects.get().status, Delivery.Status.SENT)

    def test_timely_result_survives_storage_after_deadline(self):
        self.collector.scan.return_value = [self.release(1), self.release(2)]
        check_task(self.task.pk, self.collector)
        summary = ReleaseSummary.objects.get()
        before_deadline = summary.deadline_at - timedelta(seconds=1)
        after_deadline = summary.deadline_at + timedelta(seconds=1)
        closing, allow_close = Event(), Event()
        close_connections = release_summaries.connections.close_all

        def close():
            closing.set()
            allow_close.wait(3)
            close_connections()

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(release_summaries, "generate", return_value=Completion("摘要", "fixture", 1)),
            patch.object(release_summaries.connections, "close_all", side_effect=close),
        ):
            worker = release_summaries.ReleaseSummaryWorker(pool, self.collector)
            try:
                with patch.object(timezone, "now", return_value=before_deadline):
                    worker.tick()
                    self.assertTrue(closing.wait(3))
                with patch.object(timezone, "now", return_value=after_deadline):
                    worker.tick()
                summary.refresh_from_db()
                self.assertEqual((summary.status, summary.finished_at), (ReleaseSummary.Status.SUCCEEDED, before_deadline))
            finally:
                allow_close.set()
        self.assertEqual(Delivery.objects.get().payload["release_summary"]["generated_at"], before_deadline.isoformat())

    def test_result_completed_after_deadline_falls_back_even_before_timeout_sweep(self):
        self.collector.scan.return_value = [self.release(1), self.release(2)]
        check_task(self.task.pk, self.collector)
        summary = ReleaseSummary.objects.get()
        current_time = summary.deadline_at - timedelta(seconds=1)
        late = summary.deadline_at + timedelta(seconds=1)

        def complete(*args, **kwargs):
            nonlocal current_time
            current_time = late
            return Completion("迟到的摘要", "fixture", 1)

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(release_summaries, "generate", side_effect=complete),
            patch.object(timezone, "now", side_effect=lambda: current_time),
        ):
            worker = release_summaries.ReleaseSummaryWorker(pool, self.collector)
            worker.tick()
            worker.current[1].result(timeout=3)
            worker.tick()
        summary.refresh_from_db()
        self.assertEqual((summary.status, summary.error, summary.finished_at), (
            ReleaseSummary.Status.FAILED, release_summaries.WAIT_EXPIRED, late,
        ))
        self.assertNotIn("release_summary", Delivery.objects.get().payload)
