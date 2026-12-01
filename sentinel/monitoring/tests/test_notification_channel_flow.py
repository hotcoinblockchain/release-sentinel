import json
import os
from unittest.mock import Mock, patch

import httpx
from django.test import TestCase

from sentinel.monitoring.checking import check_task
from sentinel.monitoring.configuration import save_task_configuration, set_default_channel
from sentinel.monitoring.delivery import process_due
from sentinel.monitoring.models import Delivery, Detection, MonitorTask, UpdateEvent, WebhookChannel
from sentinel.monitoring.source_errors import SourceError


@patch.dict(os.environ, {
    "TEST_CHANNEL_TELEGRAM": "123456:fake_bot_token",
    "TEST_CHANNEL_FEISHU": "https://feishu.example/hooks/operations",
    "TEST_CHANNEL_LARK": "https://lark.example/hooks/releases",
    "TEST_CHANNEL_DEFAULT": "https://webhook.example/hooks/default",
})
class NotificationChannelFlowTests(TestCase):
    def setUp(self):
        self.task = MonitorTask(
            name="Project", owner="team", repo="project", failure_alerts_enabled=True, failure_threshold=1,
            notify_on_first_check=False,
        )
        save_task_configuration(self.task, {Detection.Kind.COMMIT: {"branch": "main"}})
        self.default = WebhookChannel.objects.create(name="Default", url_env="TEST_CHANNEL_DEFAULT")
        self.telegram = WebhookChannel.objects.create(
            name="Telegram", kind=WebhookChannel.Kind.TELEGRAM, bot_token_env="TEST_CHANNEL_TELEGRAM",
            chat_id="-10012345", message_thread_id=42,
        )
        self.feishu = WebhookChannel.objects.create(
            name="Robots", kind=WebhookChannel.Kind.LARK, url_env="TEST_CHANNEL_FEISHU",
        )
        self.lark = WebhookChannel.objects.create(
            name="Robots", kind=WebhookChannel.Kind.LARK, url_env="TEST_CHANNEL_LARK",
        )
        set_default_channel(self.default.pk)

    def check(self, result):
        scan = Mock()
        if isinstance(result, SourceError):
            scan.side_effect = result
        else:
            scan.return_value = {"sha": result * 40, "upstream_at": None, "url": "", "message": ""}
        check_task(self.task.pk, Mock(scan=scan))

    def consume_deliveries(self):
        requests = []

        def receive(request):
            requests.append(request)
            data = {"ok": True} if request.url.host == "api.telegram.org" else {"code": 0}
            return httpx.Response(200, json=data)

        with httpx.Client(transport=httpx.MockTransport(receive)) as http:
            self.assertEqual(process_due(http, 10), len(requests))
        self.assertTrue(all(request.method == "POST" for request in requests))
        return requests

    def test_version_event_fans_out_once_to_each_selected_channel_id(self):
        disabled = WebhookChannel.objects.create(name="Disabled", url_env="TEST_CHANNEL_DISABLED", enabled=False)
        self.task.channels.add(self.telegram, self.feishu, self.lark, self.feishu, disabled)
        self.check("a")
        self.assertTrue(self.task.detections.get().initialized_at)
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())

        self.check("b")
        self.check("b")
        event = UpdateEvent.objects.get(event_type=UpdateEvent.Type.COMMIT_HEAD_CHANGED)
        self.assertCountEqual(
            Delivery.objects.filter(event=event).values_list("channel_id", flat=True),
            [self.telegram.pk, self.feishu.pk, self.lark.pk],
        )

        requests = self.consume_deliveries()
        self.assertCountEqual(
            [(request.url.host, request.url.path) for request in requests],
            [
                ("api.telegram.org", "/bot123456:fake_bot_token/sendMessage"),
                ("feishu.example", "/hooks/operations"),
                ("lark.example", "/hooks/releases"),
            ],
        )
        telegram = next(json.loads(request.content) for request in requests if request.url.host == "api.telegram.org")
        self.assertEqual((telegram["chat_id"], telegram["message_thread_id"]), (-10012345, 42))
        self.assertEqual(Delivery.objects.filter(status=Delivery.Status.SENT).count(), 3)

    def test_empty_selection_retains_version_and_health_history_without_fallback(self):
        self.check("a")
        self.assertIsNotNone(self.task.detections.get().initialized_at)
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())

        self.check(SourceError("network", "Source unavailable"))
        self.check("b")
        self.assertCountEqual(UpdateEvent.objects.values_list("event_type", flat=True), [
            UpdateEvent.Type.COMMIT_HEAD_CHANGED, UpdateEvent.Type.SOURCE_FAILED, UpdateEvent.Type.SOURCE_RECOVERED,
        ])
        self.assertEqual(self.task.detections.get().last_value["sha"], "b" * 40)
        self.assertFalse(self.task.channels.exists())
        self.assertFalse(Delivery.objects.exists())
        self.assertEqual(self.consume_deliveries(), [])

    def test_previously_queued_delivery_survives_selection_and_default_changes(self):
        set_default_channel(self.feishu.pk)
        self.task.channels.set([self.feishu])
        self.check("a")
        self.check("b")
        queued = Delivery.objects.get()
        self.assertEqual(queued.channel_id, self.feishu.pk)
        self.assertEqual(queued.status, Delivery.Status.PENDING)
        original = Delivery.objects.values().get(pk=queued.pk)
        baseline = self.task.detections.values("initialized_at", "generation", "last_value").get()

        set_default_channel(self.lark.pk)
        self.task.channels.set([self.telegram])
        self.assertEqual(Delivery.objects.values().get(pk=queued.pk), original)
        self.assertEqual(self.task.detections.values("initialized_at", "generation", "last_value").get(), baseline)

        self.check("c")
        new = Delivery.objects.exclude(pk=queued.pk).get()
        self.assertEqual(new.channel_id, self.telegram.pk)
        self.assertCountEqual(
            [request.url.host for request in self.consume_deliveries()], ["feishu.example", "api.telegram.org"],
        )
        self.assertEqual(Delivery.objects.filter(status=Delivery.Status.SENT).count(), 2)
