import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import httpx
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from sentinel.system_settings.llm import Completion, LLMError
from sentinel.system_settings.models import LLMProvider

from ..checking import check_connection, check_task
from ..configuration import queue_connection_tests, rebaseline_detections, save_task_configuration, set_tasks_enabled
from ..delivery import process_due
from ..models import Delivery, Detection, MonitorTask, ObservedObject, ReleaseSummary, UpdateEvent, WebhookChannel
from ..release_summaries import ReleaseSummaryWorker
from ..source_errors import SourceError
from ..sources import SourceClient


RELEASE = Detection.Kind.RELEASE
COMMIT = Detection.Kind.COMMIT
INITIAL = UpdateEvent.Type.INITIAL_OBSERVATION
LIST_PATH = "/repos/example/project/releases"


def release(release_id, *, body="A release with notes"):
    tag = f"v{release_id}"
    return {
        "id": release_id, "tag_name": tag, "name": tag, "draft": False, "prerelease": False,
        "published_at": f"2025-01-{release_id:02d}T12:00:00Z", "body": body,
        "html_url": f"https://github.com/example/project/releases/tag/{tag}",
    }


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
class InitialObservationTests(TransactionTestCase):
    def task(self, *, rules=None, **configuration):
        task = MonitorTask(name="Project 🚀", owner="example", repo="project", **configuration)
        save_task_configuration(task, rules if rules is not None else {RELEASE: {"include_prereleases": False}})
        return task

    @patch.dict("os.environ", {
        "INITIAL_LARK": "https://lark.example.test/hook",
        "INITIAL_BOT": "123:fixturebot",
    })
    def test_preview_cache_latest_and_summary_for_only_one_release_on_two_channels(self):
        provider = LLMProvider.objects.create(name="Model", alias="model", base_url="https://llm.example.test", model="test")
        task = self.task(release_summary_enabled=True, release_summary_provider=provider)
        lark = WebhookChannel.objects.create(name="Lark", kind="lark", url_env="INITIAL_LARK")
        telegram = WebhookChannel.objects.create(name="Telegram", kind="telegram", bot_token_env="INITIAL_BOT", chat_id="1")
        task.channels.add(lark, telegram)
        selected = release(2, body="Full notes " * 40)
        requests, notifications = [], {}

        def github(request):
            path = request.url.path
            requests.append((path, request.headers.get("If-None-Match")))
            if path == LIST_PATH:
                if request.headers.get("If-None-Match") == '"releases"':
                    return httpx.Response(304)
                return httpx.Response(200, json=[release(3), selected, release(1)], headers={"ETag": '"releases"'})
            self.assertIn(path, (f"{LIST_PATH}/latest", f"{LIST_PATH}/2"))
            return httpx.Response(200, json=selected)

        def receive(request):
            notifications[request.url.host] = json.loads(request.content)
            return httpx.Response(200, json={"code": 0, "ok": True})

        with (
            httpx.Client(transport=httpx.MockTransport(github)) as source,
            httpx.Client(transport=httpx.MockTransport(receive)) as sender,
            ThreadPoolExecutor(max_workers=1) as pool,
            patch("sentinel.monitoring.release_summaries.generate", return_value=Completion("摘要", "test", 1)) as model,
        ):
            queue_connection_tests([task.pk])
            check_connection(task.pk, SourceClient(source))
            self.assertFalse(task.detections.get().first_check_completed)
            self.assertFalse(ObservedObject.objects.exists())

            check_task(task.pk, SourceClient(source))
            observation = UpdateEvent.objects.get()
            self.assertEqual((observation.event_type, observation.old_value, observation.new_value), (INITIAL, "", "v2"))
            self.assertEqual(observation.url, selected["html_url"])
            self.assertNotEqual(observation.upstream_at, observation.discovered_at)
            self.assertEqual(observation.webhook_payload()["source"], "github")
            self.assertTrue(task.detections.get().first_check_completed)
            self.assertCountEqual(ObservedObject.objects.values_list("value", flat=True), ["v1", "v2", "v3"])
            self.assertEqual(ReleaseSummary.objects.get().status, "pending")
            self.assertEqual(Delivery.objects.filter(event=observation).count(), 2)
            self.assertEqual(process_due(sender, 10), 0)

            worker = ReleaseSummaryWorker(pool, SourceClient(source))
            worker.tick()
            worker.current[1].result(timeout=5)
            worker.tick()
            self.assertEqual(json.loads(model.call_args.kwargs["user_message"])["notes"], selected["body"].strip())
            self.assertEqual(process_due(sender, 10), 2)
            check_task(task.pk, SourceClient(source))
            self.assertEqual(UpdateEvent.objects.count(), 1)
            self.assertEqual(ReleaseSummary.objects.get().status, "succeeded")
            model.assert_called_once()

        self.assertEqual(requests, [(LIST_PATH, None), (LIST_PATH, '"releases"'), (f"{LIST_PATH}/latest", None),
                                    (f"{LIST_PATH}/2", None), (LIST_PATH, '"releases"')])
        card = notifications["lark.example.test"]["card"]
        self.assertEqual(card["header"]["title"]["content"], "Project 🚀 · v2(Release Sentinel)")
        self.assertIn("类型：首次观测", card["elements"][0]["text"]["content"])
        self.assertIn("发布时间：", card["elements"][0]["text"]["content"])
        self.assertIn("Release notes", [element["text"]["content"] for element in card["elements"]])
        self.assertEqual(card["elements"][-1]["extra"]["url"], observation.url)
        message = notifications["api.telegram.org"]
        self.assertIn("AI 摘要\n摘要", message["text"])
        self.assertIn("Release notes", message["text"])
        self.assertEqual(message["entities"][-1]["url"], observation.url)

    def test_incomplete_list_retries_before_consuming_first_check_and_empty_list_enables_regular_event(self):
        task = self.task()
        second_page_fails = True
        releases = [release(2)]
        page_two = f"https://api.github.com{LIST_PATH}?page=2&per_page=100"

        def github(request):
            if request.url.path.endswith("/latest"):
                return httpx.Response(200, json=release(2))
            if request.url.params.get("page") == "2":
                return httpx.Response(502) if second_page_fails else httpx.Response(200, json=[release(1)])
            if releases:
                return httpx.Response(200, json=releases, headers={"Link": f'<{page_two}>; rel="next"'})
            return httpx.Response(200, json=[])

        with httpx.Client(transport=httpx.MockTransport(github)) as http:
            source = SourceClient(http)
            check_task(task.pk, source)
            self.assertFalse(task.detections.get().first_check_completed)
            self.assertFalse(ObservedObject.objects.exists())
            self.assertFalse(UpdateEvent.objects.exists())
            second_page_fails = False
            check_task(task.pk, source)
            self.assertEqual(ObservedObject.objects.filter(detection__task=task).count(), 2)
            self.assertEqual(UpdateEvent.objects.get().event_type, INITIAL)
            self.assertFalse(Delivery.objects.exists())

            empty_task = self.task()
            releases.clear()
            check_task(empty_task.pk, source)
            self.assertTrue(empty_task.detections.get().first_check_completed)
            self.assertFalse(UpdateEvent.objects.filter(detection__task=empty_task).exists())
            releases.append({**release(2), "published_at": timezone.now().isoformat()})
            check_task(empty_task.pk, source)
            event = UpdateEvent.objects.get(detection__task=empty_task)
            self.assertEqual((event.event_type, event.new_value), (UpdateEvent.Type.RELEASE_PUBLISHED, "v2"))
            self.assertCountEqual(
                ObservedObject.objects.filter(detection__task=empty_task).values_list("value", flat=True), ["v1", "v2"],
            )

    def test_pause_rule_edit_and_rebaseline_preserve_independent_eligibility(self):
        rules = {COMMIT: {"branch": "main"}, RELEASE: {"include_prereleases": False}}
        task = self.task(rules=rules, enabled=False)
        collector = Mock()
        sha = "1" * 40

        def scan(_task, item):
            if item.kind == COMMIT:
                raise SourceError("network", "fixture outage")
            return [{"id": 2, "tag": "v2", "title": "", "draft": False, "prerelease": False,
                     "url": "", "upstream_at": "2025-01-01T00:00:00Z"}]

        collector.scan.side_effect = scan
        check_task(task.pk, collector)
        collector.scan.assert_not_called()
        set_tasks_enabled([task.pk], True)
        check_task(task.pk, collector)
        self.assertEqual(UpdateEvent.objects.get().kind, RELEASE)
        self.assertFalse(task.detections.get(kind=COMMIT).first_check_completed)

        task.refresh_from_db()
        save_task_configuration(task, {COMMIT: {"branch": "main"}})
        save_task_configuration(task, {COMMIT: {"branch": "other"}, RELEASE: {"include_prereleases": True}})
        rebaseline_detections([task.detections.get(kind=COMMIT).pk])
        collector.scan.side_effect = lambda current, item: (
            {"sha": sha, "message": "", "url": "", "upstream_at": None} if item.kind == COMMIT else scan(current, item)
        )
        check_task(task.pk, collector)
        check_task(task.pk, collector)
        self.assertEqual(UpdateEvent.objects.count(), 1)
        self.assertTrue(all(task.detections.values_list("first_check_completed", flat=True)))

    def test_turning_on_switch_after_silent_first_check_only_applies_to_new_detection(self):
        rules = {COMMIT: {"branch": "main"}, RELEASE: {"include_prereleases": False}}
        task = self.task(rules={COMMIT: rules[COMMIT]}, notify_on_first_check=False)
        collector = Mock()
        collector.scan.side_effect = lambda _task, item: (
            {"sha": "1" * 40, "message": "", "url": "", "upstream_at": None} if item.kind == COMMIT else
            [{"id": 1, "tag": "v1", "title": "", "draft": False, "prerelease": False,
              "url": "", "upstream_at": "2025-01-01T00:00:00Z"}]
        )
        check_task(task.pk, collector)
        self.assertFalse(UpdateEvent.objects.exists())
        commit = task.detections.get()
        self.assertTrue(commit.first_check_completed)

        task.refresh_from_db()
        task.notify_on_first_check = True
        save_task_configuration(task, rules)
        self.assertFalse(UpdateEvent.objects.exists())
        check_task(task.pk, collector)
        self.assertEqual(UpdateEvent.objects.get().kind, RELEASE)
        self.assertEqual(task.detections.get(kind=COMMIT).initialized_at, commit.initialized_at)

    @patch.dict("os.environ", {"INITIAL_HOOK": "https://webhook.example.test/hook"})
    def test_summary_failure_falls_back_and_delivery_failure_never_creates_a_new_event(self):
        provider = LLMProvider.objects.create(name="Model", alias="model", base_url="https://llm.example.test", model="test")
        task = self.task(release_summary_enabled=True, release_summary_provider=provider)
        task.channels.add(WebhookChannel.objects.create(name="Webhook", url_env="INITIAL_HOOK"))
        collector = Mock()
        collector.scan.return_value = [{"id": 2, "tag": "v2", "title": "", "draft": False, "prerelease": False,
                                        "url": "", "upstream_at": "2025-01-01T00:00:00Z",
                                        "release_notes": "Original", "_summary_body": "Original"}]
        received = []

        def reject(request):
            received.append(json.loads(request.content))
            return httpx.Response(400)

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            httpx.Client(transport=httpx.MockTransport(reject)) as sender,
            patch("sentinel.monitoring.release_summaries.generate", side_effect=LLMError("authentication", "fixture")),
        ):
            check_task(task.pk, collector)
            worker = ReleaseSummaryWorker(pool, collector)
            worker.tick()
            worker.current[1].result(timeout=5)
            worker.tick()
            self.assertEqual(process_due(sender, 10), 1)
            self.assertEqual(Delivery.objects.get().status, Delivery.Status.FAILED)
            check_task(task.pk, collector)

        self.assertEqual(UpdateEvent.objects.get().event_type, INITIAL)
        self.assertEqual(ReleaseSummary.objects.get().status, "failed")
        self.assertEqual(received[0]["details"]["release_notes"], "Original")
        self.assertNotIn("release_summary", received[0])
