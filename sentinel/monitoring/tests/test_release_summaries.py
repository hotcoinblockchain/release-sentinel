import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import Mock, patch

import httpx
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from sentinel.system_settings.llm import Completion, LLMError, save_provider
from sentinel.system_settings.models import LLMProvider

from ..checking import check_connection, check_task
from ..configuration import delete_monitor_task, queue_connection_tests, save_task_configuration
from ..delivery import process_due, retry_failed
from ..executor import run_cycle
from ..models import Delivery, Detection, GitHubRateLimit, MonitorTask, ReleaseSummary, RequestCache, UpdateEvent, WebhookChannel
from ..release_summaries import ReleaseSummaryWorker
from ..source_errors import SourceError
from ..sources import SourceClient


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
@patch.dict("os.environ", {
    "SUMMARY_HOOK": "https://webhook.example.test/summary",
    "SUMMARY_LARK": "https://lark.example.test/summary",
    "SUMMARY_BOT": "123:fixturebot",
})
class ReleaseSummaryTests(TransactionTestCase):
    rules = {Detection.Kind.RELEASE: {"include_prereleases": True, "notify_release_notes": False}}

    def setUp(self):
        self.provider = LLMProvider.objects.create(
            name="Fixture", alias="fixture", base_url="http://127.0.0.1:9999/v1", model="fixture-model",
            max_input_chars=500,
        )
        self.task = MonitorTask(
            name="Release task", owner="example", repo="project", release_summary_enabled=True,
            release_summary_provider=self.provider, notify_on_first_check=False,
        )
        save_task_configuration(self.task, self.rules)
        self.hook = WebhookChannel.objects.create(name="Webhook", url_env="SUMMARY_HOOK")
        self.task.channels.add(self.hook)
        self.collector = Mock()
        self.scan(1, "Baseline")
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.pool.shutdown)

    def scan(self, release_id, body, *, prerelease=False):
        url = f"https://github.com/example/project/releases/tag/v{release_id}"
        record = {
            "id": release_id, "tag": f"v{release_id}", "title": f"Release {release_id}",
            "draft": False, "prerelease": prerelease, "upstream_at": None,
            "url": url, "release_notes": (body or "legacy short excerpt")[:256],
        }
        if body is not None:
            record["_summary_body"] = body
        self.collector.scan.return_value = [record]
        check_task(self.task.pk, self.collector)

    def finish_worker(self, worker):
        worker.tick()
        worker.current[1].result(timeout=5)
        worker.tick()

    def test_one_async_result_reaches_all_channels_and_survives_retry_and_restart(self):
        telegram = WebhookChannel.objects.create(
            name="Telegram", kind="telegram", bot_token_env="SUMMARY_BOT", chat_id="123",
        )
        lark = WebhookChannel.objects.create(name="Lark", kind="lark", url_env="SUMMARY_LARK")
        self.task.channels.add(telegram, lark)
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(ReleaseSummary.objects.exists())
        queue_connection_tests([self.task.pk])
        check_connection(self.task.pk, self.collector)
        self.assertFalse(ReleaseSummary.objects.exists())

        body = "更新" * 149 + "摘要输入的 256 字符之后" + "修复" * 250
        self.scan(3, body, prerelease=True)
        update = UpdateEvent.objects.get(new_value="v3")
        self.assertEqual(update.event_type, UpdateEvent.Type.RELEASE_PRERELEASED)
        self.assertEqual(update.release_summary.input_body, body[:500])
        self.assertTrue(update.release_summary.input_truncated)
        self.assertEqual(update.details["release_notes"], body[:256])
        summary_text = "改善发布流程。\n" + "修复命令兼容性。" * 800
        contacted, unblock = Event(), Event()
        received = {}

        def generate(config, **options):
            self.assertFalse(connection.in_atomic_block)
            request = json.loads(options["user_message"])
            self.assertEqual((request["notes"], request["repository"], request["url"]), (body[:500], "example/project", update.url))
            self.assertTrue(request["input_truncated"])
            contacted.set()
            self.assertTrue(unblock.wait(5))
            return Completion(summary_text, "reported-model", 1)

        def receive(request):
            received[request.url.host] = json.loads(request.content)
            if request.url.host == "webhook.example.test" and not received[request.url.host].get("release_summary"):
                return httpx.Response(204)
            if request.url.host == "webhook.example.test" and model.call_count == 1 and first_send[0]:
                first_send[0] = False
                return httpx.Response(400)
            if request.url.host == "api.telegram.org":
                self.assertLessEqual(len(received[request.url.host]["text"].encode("utf-16-le")) // 2, 4096)
            if request.url.host == "lark.example.test":
                self.assertLessEqual(len(request.content), 20000)
            return httpx.Response(200, json={"code": 0, "ok": True})

        first_send = [True]
        with (
            patch("sentinel.monitoring.release_summaries.generate", side_effect=generate) as model,
            httpx.Client(transport=httpx.MockTransport(receive)) as notifications,
        ):
            worker = ReleaseSummaryWorker(self.pool, self.collector)
            worker.tick()
            try:
                self.assertTrue(contacted.wait(5))
                self.assertEqual(process_due(notifications, 10), 0)
                other = MonitorTask.objects.create(name="Other task", owner="example", repo="other")
                Detection.objects.create(task=other, kind=Detection.Kind.TAG, rules={})
                self.collector.scan.return_value = []
                Delivery.objects.create(channel=self.hook, payload={"event_type": "test"})
                run_cycle(self.collector, notifications)
                other.refresh_from_db()
                self.assertEqual(other.status, MonitorTask.Status.OK)
                self.assertEqual(received["webhook.example.test"]["event_type"], "test")
            finally:
                unblock.set()
            worker.current[1].result(timeout=5)
            worker.tick()
            summary = ReleaseSummary.objects.get(event=update)
            self.assertEqual((summary.status, summary.model_name, summary.text), ("succeeded", "reported-model", summary_text))
            self.assertEqual(process_due(notifications, 10), 3)
            webhook_payload = received["webhook.example.test"]
            self.assertEqual(webhook_payload["release_summary"]["text"], summary_text)
            self.assertNotIn("release_notes", webhook_payload["details"])
            self.assertNotIn("notes", webhook_payload["release_summary"])
            telegram = received["api.telegram.org"]
            self.assertIn("AI 摘要（基于截断后的原文）", telegram["text"])
            self.assertNotIn(update.url, telegram["text"])
            self.assertEqual(telegram["text"].splitlines()[0], "Release task · v3(Release Sentinel)")
            link, = [item for item in telegram["entities"] if item["type"] == "text_link"]
            self.assertEqual(link["url"], update.url)
            start = link["offset"] * 2
            label = telegram["text"].encode("utf-16-le")[start:start + link["length"] * 2].decode("utf-16-le")
            self.assertEqual(label, "查看发布详情")
            card = received["lark.example.test"]["card"]
            self.assertEqual(card["header"]["title"]["content"], "Release task · v3(Release Sentinel)")
            detail, = [item["extra"] for item in card["elements"] if "extra" in item]
            self.assertEqual(detail["url"], update.url)
            text = "\n".join(item["text"]["content"] for item in card["elements"])
            self.assertIn("AI 摘要", text)
            self.assertNotIn(update.url, text)
            self.assertNotIn("Release notes", text)
            failed = Delivery.objects.get(event=update, channel=self.hook)
            self.assertEqual(retry_failed([failed.pk]), 1)
            ReleaseSummaryWorker(self.pool, self.collector).tick()
            self.assertEqual(process_due(notifications, 10), 1)
            self.assertEqual(received["webhook.example.test"], webhook_payload)
            model.assert_called_once()

    def enable_backup_model(self):
        self.provider.fallback_model = "fixture/alternate:free"
        self.provider.save(update_fields=["fallback_model"])

    def test_fallback_uses_the_same_endpoint_and_notes_once_then_reuses_result(self):
        self.enable_backup_model()
        self.scan(2, None)
        self.collector.release_summary_body.return_value = ("Release Notes for both models", False)
        requests = []
        client = httpx.AsyncClient

        def receive(request):
            self.assertEqual(str(request.url), "http://127.0.0.1:9999/v1/chat/completions")
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return httpx.Response(429)
            return httpx.Response(200, json={"model": "actual:free", "choices": [{"message": {"content": "摘要"}}]})

        with patch("sentinel.system_settings.llm.httpx.AsyncClient", side_effect=lambda **options: client(
            transport=httpx.MockTransport(receive), **options,
        )):
            worker = ReleaseSummaryWorker(self.pool, self.collector)
            worker.tick()
            worker._io_job.result(timeout=5)
            worker.tick()
            worker._io_job.result(timeout=5)
            worker.tick()

        self.assertEqual([r["model"] for r in requests], ["fixture-model", "fixture/alternate:free"])
        self.assertEqual(requests[0]["messages"], requests[1]["messages"])
        self.collector.release_summary_body.assert_called_once()
        summary = ReleaseSummary.objects.get()
        self.assertEqual((summary.status, summary.model_name, summary.text), ("succeeded", "actual:free", "摘要"))
        self.assertEqual(Delivery.objects.get().payload["release_summary"]["model"], "actual:free")
        self.provider.refresh_from_db()
        self.assertEqual(self.provider.model, "fixture-model")

    def test_fallback_gives_earlier_deadline_priority_and_never_loops(self):
        self.enable_backup_model()
        self.scan(2, "first")
        with patch("sentinel.monitoring.release_summaries.generate", side_effect=[
            LLMError("empty_output", "empty"), Completion("ok", "fixture-model", 1), LLMError("timeout", "timeout"),
        ]) as model:
            worker = ReleaseSummaryWorker(self.pool, self.collector)
            worker.tick()
            worker._io_job.result(timeout=5)
            self.scan(3, "urgent")
            ReleaseSummary.objects.filter(event__new_value="v3").update(deadline_at=timezone.now() + timedelta(seconds=10))
            for _ in range(2):
                worker.tick()
                worker._io_job.result(timeout=5)
            worker.tick()
            self.assertIsNone(worker.current)
        self.assertEqual([call.args[0].model for call in model.call_args_list],
                         ["fixture-model", "fixture-model", "fixture/alternate:free"])
        self.assertEqual(model.call_args_list[0].kwargs["timeout_seconds"], 45)
        self.assertLessEqual(model.call_args_list[1].kwargs["timeout_seconds"], 10)
        self.assertEqual(ReleaseSummary.objects.get(event__new_value="v3").status, "succeeded")
        self.assertEqual(ReleaseSummary.objects.get(event__new_value="v2").status, "failed")
        self.assertNotIn("release_summary", Delivery.objects.get(event__new_value="v2").payload)

    def test_requeued_model_obeys_remaining_budget_and_configuration_after_restart(self):
        self.enable_backup_model()
        self.scan(2, "text")
        with patch("sentinel.monitoring.release_summaries.generate", side_effect=LLMError("timeout", "timeout")) as model:
            worker = ReleaseSummaryWorker(self.pool, self.collector)
            worker.tick()
            worker._io_job.result(timeout=5)
            worker._finish_current()
            summary = ReleaseSummary.objects.get()
            self.assertEqual((summary.status, summary.model_name), ("pending", self.provider.fallback_model))
            ReleaseSummary.objects.update(deadline_at=timezone.now() + timedelta(seconds=9))
            self.finish_worker(ReleaseSummaryWorker(self.pool, self.collector))
            self.assertEqual(model.call_count, 2)
            self.assertEqual(model.call_args.args[0].model, self.provider.fallback_model)
            self.assertLessEqual(model.call_args.kwargs["timeout_seconds"], 9)
            self.scan(3, "text")
            worker.tick()
            worker._io_job.result(timeout=5)
            worker._finish_current()
            self.provider.fallback_model = ""
            self.provider.save(update_fields=["fallback_model"])
            worker.tick()
            self.assertEqual(ReleaseSummary.objects.get(event__new_value="v3").status, "canceled")
            self.assertEqual(model.call_count, 3)

    def test_permanent_errors_and_retry_after_do_not_switch(self):
        self.enable_backup_model()
        worker = ReleaseSummaryWorker(self.pool, self.collector)
        errors = [
            LLMError("http", "bad request", status_code=400), LLMError("http", "missing", status_code=404),
            LLMError("authorization", "no access"), LLMError("rate_limited", "wait", retry_after="120"),
        ]
        with patch("sentinel.monitoring.release_summaries.generate", side_effect=errors) as model:
            for index, error in enumerate(errors, start=2):
                self.scan(index, "Notes")
                self.finish_worker(worker)
                summary = ReleaseSummary.objects.get(event__new_value=f"v{index}")
                self.assertEqual(summary.status, "failed")
                self.assertIn(error.category, summary.error)
        self.assertEqual(model.call_count, len(errors))

    def test_lark_gets_only_safe_failure_reason(self):
        self.task.channels.add(WebhookChannel.objects.create(name="Lark", kind="lark", url_env="SUMMARY_LARK"))
        self.scan(2, "body")
        with patch("sentinel.monitoring.release_summaries.generate", side_effect=LLMError("timeout", "private details")):
            self.finish_worker(ReleaseSummaryWorker(self.pool, self.collector))
        received = {}

        def receive(request):
            received[request.url.host] = json.loads(request.content)
            return httpx.Response(200, json={"code": 0})

        with httpx.Client(transport=httpx.MockTransport(receive)) as client:
            self.assertEqual(process_due(client, 10), 2)
        self.assertIn("生成失败：等待超时", str(received["lark.example.test"]))
        self.assertNotIn("private details", str(received))
        self.assertNotIn("release_summary", received["webhook.example.test"])
        self.assertTrue(all("release_summary" not in item.payload for item in Delivery.objects.all()))

    def test_old_excerpt_requires_targeted_fetch_and_failures_keep_detection_healthy(self):
        simulated = (
            LLMError("authorization", "模型服务认证失败。"),
            LLMError("timeout", "模型请求超时。"),
            LLMError("empty_output", "模型没有返回文本。"),
        )
        body = "Text beyond the old excerpt " * 17
        self.collector.release_summary_body.return_value = (body, False)
        with patch("sentinel.monitoring.release_summaries.generate", side_effect=simulated) as model:
            worker = ReleaseSummaryWorker(self.pool, self.collector)
            for release_id, error in enumerate(simulated, start=2):
                self.scan(release_id, None)
                summary = ReleaseSummary.objects.get(event__new_value=f"v{release_id}")
                self.assertIsNone(summary.input_body)
                self.finish_worker(worker)
                summary.refresh_from_db()
                self.assertEqual(summary.status, "failed")
                self.assertIn(error.category, summary.error)
                self.assertEqual(summary.input_body, body)
                self.assertNotIn("release_summary", Delivery.objects.get(event_id=summary.pk).payload)
                self.assertEqual(self.collector.release_summary_body.call_args.args[1], release_id)
                self.assertEqual(json.loads(model.call_args.kwargs["user_message"])["notes"], body)
            self.scan(5, " ")
            worker.tick()
            self.assertEqual(ReleaseSummary.objects.get(event__new_value="v5").status, "skipped")
            self.assertEqual(model.call_count, 3)
        self.assertEqual(self.task.detections.get().consecutive_failures, 0)
        self.assertFalse(UpdateEvent.objects.filter(event_type="source_failed").exists())
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(204))) as client:
            self.assertEqual(process_due(client, 10), 4)

    def test_failed_body_lookup_releases_original_notification(self):
        self.scan(2, None)
        self.collector.release_summary_body.side_effect = SourceError("network", "Fixture lookup failed")
        with patch("sentinel.monitoring.release_summaries.generate") as model:
            self.finish_worker(ReleaseSummaryWorker(self.pool, self.collector))
            model.assert_not_called()

        summary = ReleaseSummary.objects.get()
        self.assertEqual(summary.status, ReleaseSummary.Status.FAILED)
        self.assertIn("release_input_network", summary.error)
        self.assertEqual(self.task.detections.get().consecutive_failures, 0)

        def receive(request):
            payload = json.loads(request.content)
            self.assertEqual(payload["new_value"], "v2")
            self.assertNotIn("release_summary", payload)
            return httpx.Response(204)

        with httpx.Client(transport=httpx.MockTransport(receive)) as client:
            self.assertEqual(process_due(client, 10), 1)

    def test_github_body_lookup_waits_without_blocking_summaries_with_captured_notes(self):
        self.scan(2, None)
        self.scan(3, "正文已经随列表取得")
        waiting = ReleaseSummary.objects.get(event__new_value="v2")
        limit = GitHubRateLimit.objects.create(
            scope="anonymous:unknown", next_allowed_at=timezone.now() + timedelta(seconds=10),
        )
        self.collector.release_summary_body.return_value = ("冷却结束后取得的正文", False)
        with patch("sentinel.monitoring.release_summaries.generate", return_value=Completion("摘要", "fixture-model", 1)):
            worker = ReleaseSummaryWorker(self.pool, self.collector)
            self.finish_worker(worker)
            waiting.refresh_from_db()
            self.assertEqual(waiting.status, ReleaseSummary.Status.PENDING)
            self.assertEqual(ReleaseSummary.objects.get(event__new_value="v3").status, ReleaseSummary.Status.SUCCEEDED)
            self.collector.release_summary_body.assert_not_called()

            limit.delete()
            self.finish_worker(worker)

        waiting.refresh_from_db()
        self.collector.release_summary_body.assert_called_once()
        self.assertEqual((waiting.status, waiting.input_body), (ReleaseSummary.Status.SUCCEEDED, "冷却结束后取得的正文"))

    def test_restart_expiry_close_and_delete_cannot_revive_pending_or_running_summary(self):
        self.scan(2, "已发出的请求")
        ReleaseSummary.objects.update(status="running", started_at=timezone.now())
        self.scan(3, "到期的正文")
        ReleaseSummary.objects.filter(event__new_value="v3").update(deadline_at=timezone.now() - timedelta(seconds=1))
        self.scan(4, "停用前等待的正文")
        self.provider.enabled = False
        save_provider(self.provider)
        self.provider.enabled = True
        save_provider(self.provider)
        self.assertEqual(set(ReleaseSummary.objects.values_list("status", flat=True)), {"canceled"})

        self.scan(5, "等待中")
        ReleaseSummary.objects.filter(event__new_value="v5").update(status="running", started_at=timezone.now())
        self.scan(6, "期限已过")
        ReleaseSummary.objects.filter(event__new_value="v6").update(deadline_at=timezone.now() - timedelta(seconds=1))
        contacted, unblock = Event(), Event()

        def generate(*args, **kwargs):
            contacted.set()
            self.assertTrue(unblock.wait(5))
            return Completion("迟到摘要", "fixture-model", 1)

        with patch("sentinel.monitoring.release_summaries.generate", side_effect=generate) as model:
            worker = ReleaseSummaryWorker(self.pool, self.collector)
            worker.tick()
            self.assertIn("interrupted", ReleaseSummary.objects.get(event__new_value="v5").error)
            self.assertIn("timeout", ReleaseSummary.objects.get(event__new_value="v6").error)
            self.scan(7, "请求进行中")
            worker.tick()
            try:
                self.assertTrue(contacted.wait(5))
                baseline = self.task.detections.values_list("generation", "initialized_at", "revision").get()
                self.task.refresh_from_db()
                schedule = self.task.schedule_revision, self.task.next_check_at
                self.task.release_summary_enabled = False
                save_task_configuration(self.task, self.rules)
                self.task.refresh_from_db()
                self.assertEqual((self.task.schedule_revision, self.task.next_check_at), schedule)
                self.assertEqual(self.task.detections.values_list("generation", "initialized_at", "revision").get(), baseline)
                self.assertEqual(ReleaseSummary.objects.get(event__new_value="v7").status, "canceled")
            finally:
                unblock.set()
            worker.current[1].result(timeout=5)
            worker.tick()
            self.assertNotIn("release_summary", Delivery.objects.get(event__new_value="v7").payload)
            self.task.release_summary_enabled = True
            save_task_configuration(self.task, self.rules)
            self.scan(8, "删除前等待的正文")
            self.assertEqual(delete_monitor_task(self.task.pk), "deleted")
            worker.tick()
            self.assertEqual(ReleaseSummary.objects.get(event__new_value="v8").status, "canceled")
            self.assertEqual(Delivery.objects.get(event__new_value="v8").status, "canceled")
            model.assert_called_once()

    def test_wait_deadline_releases_original_payload_while_model_is_still_running(self):
        self.scan(2, "待摘要的内容")
        contacted, unblock = Event(), Event()

        def generate(*args, **kwargs):
            contacted.set()
            self.assertTrue(unblock.wait(5))
            return Completion("超时后返回的摘要", "fixture-model", 1)

        payloads = []

        def receive(request):
            payloads.append(json.loads(request.content))
            return httpx.Response(204)

        with (
            patch("sentinel.monitoring.release_summaries.generate", side_effect=generate),
            httpx.Client(transport=httpx.MockTransport(receive)) as client,
        ):
            worker = ReleaseSummaryWorker(self.pool, self.collector)
            worker.tick()
            try:
                self.assertTrue(contacted.wait(5))
                summary = ReleaseSummary.objects.get()
                ReleaseSummary.objects.update(deadline_at=timezone.now() - timedelta(seconds=1))
                worker.tick()
                self.assertFalse(worker.current[1].done())
                self.assertEqual(process_due(client, 10), 1)
                summary.refresh_from_db()
                self.assertEqual(summary.status, "failed")
                self.assertIn("timeout", summary.error)
            finally:
                unblock.set()
            worker.current[1].result(timeout=5)
            worker.tick()
            self.assertEqual(process_due(client, 10), 0)
        self.assertEqual(len(payloads), 1)
        self.assertNotIn("release_summary", payloads[0])


class ReleaseSummaryMigrationTests(TransactionTestCase):
    def test_upgrade_preserves_existing_release_state_and_defaults_to_disabled(self):
        before = ("monitoring", "0012_monitortask_deleted_at")
        after = ("monitoring", "0013_release_summaries")
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([before])
        old = executor.loader.project_state([before]).apps
        task = old.get_model("monitoring", "MonitorTask").objects.create(name="Legacy", owner="example", repo="project")
        value = {"count": 1, "sample": ["v1"]}
        now = timezone.now()
        detection = old.get_model("monitoring", "Detection").objects.create(
            task_id=task.pk, kind="release", generation=7, initialized_at=now, last_value=value,
        )
        event = old.get_model("monitoring", "UpdateEvent").objects.create(
            detection_id=detection.pk, task_name="Legacy", repository="example/project", kind="release",
            event_type="release_published", new_value="v1", discovered_at=now,
        )
        channel = old.get_model("monitoring", "WebhookChannel").objects.create(name="Legacy")
        payload = {"event_id": str(event.pk), "details": {"release_notes": "existing excerpt"}}
        delivery = old.get_model("monitoring", "Delivery").objects.create(
            event_id=event.pk, channel_id=channel.pk, payload=payload,
        )
        cache = old.get_model("monitoring", "RequestCache").objects.create(
            key="prior-conditional-cache", etag='"prior"', payload=[{"id": 1, "release_notes": "existing excerpt"}],
        )

        MigrationExecutor(connection).migrate([after])

        current = MonitorTask.objects.only("release_summary_enabled", "release_summary_provider", "config_id").get(pk=task.pk)
        self.assertFalse(current.release_summary_enabled)
        self.assertIsNone(current.release_summary_provider_id)
        self.assertEqual(current.config_id, task.config_id)
        item = Detection.objects.only("generation", "initialized_at", "last_value").get(pk=detection.pk)
        self.assertEqual((item.generation, item.initialized_at, item.last_value), (7, now, value))
        self.assertEqual(UpdateEvent.objects.get(pk=event.pk).summary_result()["status"], "not_generated")
        self.assertEqual(Delivery.objects.only("payload").get(pk=delivery.pk).payload, payload)
        entry = RequestCache.objects.get(pk=cache.pk)
        self.assertEqual((entry.etag, entry.payload), (cache.etag, cache.payload))


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
class CachedReleaseSummaryTests(TransactionTestCase):
    def test_connection_refresh_then_304_creates_summary_for_new_event(self):
        provider = LLMProvider.objects.create(
            name="Fixture", alias="fixture", base_url="http://127.0.0.1:9999/v1", model="fixture-model",
        )
        task = MonitorTask(
            name="Cached Releases", owner="example", repo="project", release_summary_enabled=True,
            release_summary_provider=provider, notify_on_first_check=False,
        )
        save_task_configuration(task, {Detection.Kind.RELEASE: {"include_prereleases": False}})
        old = {"id": 1, "tag_name": "v1", "draft": False, "prerelease": False, "body": "Baseline"}
        notes = "更新说明。" * 70 + "尾部修复说明。"
        new = {**old, "id": 2, "tag_name": "v2", "body": notes}
        releases = [old]
        calls = []

        def github(request):
            listing = "/repos/example/project/releases"
            if request.url.path == listing:
                etag = f'"v{len(releases)}"'
                if request.headers.get("If-None-Match") == etag:
                    calls.append(("list", 304))
                    return httpx.Response(304)
                calls.append(("list", 200))
                return httpx.Response(200, json=releases, headers={"ETag": etag})
            self.assertEqual(request.url.path, f"{listing}/2")
            calls.append(("detail", 200))
            return httpx.Response(200, json=new)

        with (
            httpx.Client(transport=httpx.MockTransport(github)) as source,
            ThreadPoolExecutor(max_workers=1) as pool,
            patch("sentinel.monitoring.release_summaries.generate", return_value=Completion("摘要", "fixture-model", 1)) as model,
        ):
            collector = SourceClient(source)
            check_task(task.pk, collector)
            self.assertFalse(UpdateEvent.objects.exists())
            self.assertFalse(ReleaseSummary.objects.exists())

            releases.insert(0, new)
            queue_connection_tests([task.pk])
            check_connection(task.pk, collector)
            self.assertEqual(calls, [("list", 200), ("list", 200)])
            self.assertIn('"v2"', RequestCache.objects.values_list("etag", flat=True))
            self.assertFalse(UpdateEvent.objects.exists())
            self.assertFalse(ReleaseSummary.objects.exists())
            model.assert_not_called()

            check_task(task.pk, collector)
            self.assertEqual(calls[-1], ("list", 304))
            update = UpdateEvent.objects.get()
            self.assertEqual(update.new_value, "v2")
            self.assertTrue(ReleaseSummary.objects.filter(event=update, status=ReleaseSummary.Status.PENDING).exists())
            self.assertIsNone(update.release_summary.input_body)

            worker = ReleaseSummaryWorker(pool, collector)
            worker.tick()
            worker.current[1].result(timeout=5)
            worker.tick()
            self.assertEqual(calls[-1], ("detail", 200))
            self.assertEqual(json.loads(model.call_args.kwargs["user_message"])["notes"], notes)
            self.assertEqual(ReleaseSummary.objects.get(event=update).status, ReleaseSummary.Status.SUCCEEDED)

            check_task(task.pk, collector)
            worker.tick()
            self.assertEqual(calls, [("list", 200), ("list", 200), ("list", 304), ("detail", 200), ("list", 304)])
            self.assertEqual(UpdateEvent.objects.count(), 1)
            model.assert_called_once()
