import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import httpx
from django.test import TransactionTestCase
from django.utils import timezone

from sentinel.system_settings.llm import Completion
from sentinel.system_settings.models import LLMProvider

from ..checking import check_task
from ..configuration import save_task_configuration
from ..delivery import process_due
from ..models import Delivery, Detection, MonitorTask, ReleaseSummary, RequestCache, UpdateEvent, WebhookChannel
from ..release_summaries import ReleaseSummaryWorker
from ..sources import SourceClient


@patch.dict("os.environ", {"GITLAB_TEST_LARK_URL": "https://lark.example.test/bot", "GITLAB_TEST_BOT": "123:fixturebot"})
class GitLabReleaseFlowTests(TransactionTestCase):
    def test_initial_and_scheduled_release_share_emphasis_and_summary_flow(self):
        now = timezone.now()
        provider = LLMProvider.objects.create(
            name="Fixture", alias="fixture", base_url="http://127.0.0.1:9999/v1", model="fixture-model",
            max_input_chars=1000, wait_seconds=120,
        )
        task = MonitorTask(
            name="示例节点", source=MonitorTask.Source.GITLAB,
            gitlab_api_url="https://gitlab.example.test/forge/api/v4", gitlab_project="team/node",
            release_summary_enabled=True, release_summary_provider=provider, notify_on_first_check=True,
        )
        save_task_configuration(task, {Detection.Kind.RELEASE: {
            "emphasis_enabled": True,
            "emphasis_keywords": {"mandatory_upgrade": ["update before checkpoint"]},
        }})
        task.channels.add(
            WebhookChannel.objects.create(name="Lark", kind="lark", url_env="GITLAB_TEST_LARK_URL"),
            WebhookChannel.objects.create(name="Telegram", kind="telegram", bot_token_env="GITLAB_TEST_BOT", chat_id="123"),
        )

        def release(tag, published_at, notes):
            return {
                "tag_name": tag, "released_at": published_at.isoformat(), "name": f"Release {tag}",
                "description": notes, "_links": {"self": f"https://gitlab.example.test/team/node/-/releases/{tag}"},
            }

        current_notes = "Routine improvements.\n" * 60 + "\nUPDATE BEFORE CHECKPOINT\n\nCRITICAL VULNERABILITY"
        scheduled_notes = "Minor improvements.\n" * 20 + "\nBREAKING CHANGE"
        scheduled = release("candidate/v2", now - timedelta(seconds=1), scheduled_notes)
        records = [
            scheduled, release("v1", now - timedelta(days=1), current_notes),
            release("v0", now - timedelta(days=2), "Historical release"),
        ]
        requests = []

        def gitlab(request):
            path = request.url.raw_path
            requests.append((path, request.headers.get("If-None-Match")))
            list_path = b"/forge/api/v4/projects/team%2Fnode/releases?per_page=100"
            if path == list_path:
                if request.headers.get("If-None-Match") == '"list-1"':
                    return httpx.Response(304)
                return httpx.Response(200, json=records, headers={"ETag": '"list-1"'})
            self.assertEqual(path, b"/forge/api/v4/projects/team%2Fnode/releases/candidate%2Fv2")
            return httpx.Response(200, json=scheduled)

        received = {}

        def notify(request):
            received[request.url.host] = json.loads(request.content)
            return httpx.Response(200, json={"code": 0, "ok": True})

        with (
            httpx.Client(transport=httpx.MockTransport(gitlab)) as upstream,
            httpx.Client(transport=httpx.MockTransport(notify)) as notifications,
            ThreadPoolExecutor(max_workers=1) as executor,
            patch("sentinel.monitoring.release_summaries.generate", return_value=Completion("改进稳定性。", "fixture-model", 1)) as model,
        ):
            collector = SourceClient(upstream)
            worker = ReleaseSummaryWorker(executor, collector)
            with patch("sentinel.monitoring.checking.timezone.now", return_value=now - timedelta(minutes=1)):
                check_task(task.pk, collector)

            initial = UpdateEvent.objects.get()
            self.assertEqual((initial.new_value, initial.event_type), ("v1", UpdateEvent.Type.INITIAL_OBSERVATION))
            self.assertEqual(initial.details["release_emphasis"], {
                "severity": "red", "labels": ["强制升级", "严重安全漏洞"],
            })
            self.assertEqual(initial.release_summary.input_body, current_notes[:1000])
            self.assertTrue(initial.release_summary.input_truncated)
            self.assertNotIn("UPDATE BEFORE CHECKPOINT", json.dumps(RequestCache.objects.get().payload))
            self.assertEqual(process_due(notifications, 10), 0)
            worker.tick()
            worker.current[1].result(timeout=5)
            worker.tick()
            self.assertEqual(json.loads(model.call_args.kwargs["user_message"])["notes"], current_notes[:1000])
            self.assertEqual(process_due(notifications, 10), 2)
            self.assertEqual(received["lark.example.test"]["card"]["header"]["template"], "red")
            self.assertIn("🚨 [强制升级 · 严重安全漏洞]", received["api.telegram.org"]["text"])
            self.assertIn("AI 摘要", received["api.telegram.org"]["text"])
            self.assertIn(f"Release notes\n{current_notes[:256]}…", received["api.telegram.org"]["text"])

            check_task(task.pk, collector)
            release_event = UpdateEvent.objects.exclude(pk=initial.pk).get()
            self.assertEqual((release_event.new_value, release_event.event_type), (
                "candidate/v2", UpdateEvent.Type.RELEASE_PUBLISHED,
            ))
            self.assertIsNone(release_event.release_summary.input_body)
            self.assertEqual(release_event.details["release_emphasis"], {
                "severity": "orange", "labels": ["兼容性变更"],
            })
            self.assertEqual(requests[1][1], '"list-1"')
            worker.tick()
            worker.current[1].result(timeout=5)
            worker.tick()
            self.assertEqual(json.loads(model.call_args.kwargs["user_message"])["notes"], scheduled_notes)
            self.assertEqual(ReleaseSummary.objects.get(event=release_event).status, ReleaseSummary.Status.SUCCEEDED)
            self.assertEqual(process_due(notifications, 10), 2)
            self.assertEqual(received["lark.example.test"]["card"]["header"]["template"], "orange")

            check_task(task.pk, collector)
            self.assertEqual(UpdateEvent.objects.count(), 2)
            self.assertEqual(Delivery.objects.filter(status=Delivery.Status.SENT).count(), 4)
            self.assertEqual(model.call_count, 2)
