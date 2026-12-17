import json
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from sentinel.system_settings.models import ProxyServer

from ..configuration import queue_checks, save_channel_configuration, save_task_configuration, set_default_channel
from ..credentials import encrypt_secret
from ..delivery import enqueue_test
from ..executor import run_cycle
from ..models import Delivery, Detection, MonitorTask, QueueRecord, UpdateEvent, WebhookChannel
from ..sources import SourceClient


@override_settings(CREDENTIAL_KEY=Fernet.generate_key(), GITHUB_MIN_REQUEST_INTERVAL=0)
class NativeNotificationFlowTests(TestCase):
    def create_channel(self, name, kind, **config):
        channel = WebhookChannel(name=name, kind=kind, **config)
        save_channel_configuration(channel)
        return channel

    def test_worker_fans_out_release_and_retries_dingtalk_with_same_card_id(self):
        kinds = WebhookChannel.Kind
        proxy = ProxyServer.objects.create(name="Relay", alias="relay", host="relay.example", port=8080)
        dingtalk = self.create_channel(
            "DingTalk", kinds.DINGTALK, dingtalk_app_key="worker-fixture-app",
            encrypted_dingtalk_app_secret=encrypt_secret("fixture-app-secret"), dingtalk_robot_code="fixture-robot",
            dingtalk_open_conversation_id="fixture-group", proxy=proxy,
        )
        bark = self.create_channel(
            "Bark", kinds.BARK, bark_server_url="https://bark.example/prefix", bark_group="Node releases",
            bark_level=WebhookChannel.BarkLevel.TIME_SENSITIVE, encrypted_bark_device_key=encrypt_secret("fixture-device"),
        )
        telegram = self.create_channel(
            "Telegram", kinds.TELEGRAM, chat_id="-10012345", encrypted_bot_token=encrypt_secret("123:fixture_bot"),
        )
        lark = [self.create_channel(f"Lark {index}", kinds.LARK, encrypted_webhook_url=encrypt_secret(url))
                for index, url in enumerate(("https://lark.example/one", "https://lark.example/two"))]
        default = self.create_channel("Unselected default", kinds.WEBHOOK,
                                      encrypted_webhook_url=encrypt_secret("https://unused.example/hook"))
        set_default_channel(default.pk)
        channels = [dingtalk, bark, telegram, *lark]
        task = MonitorTask(name="Node", owner="team", repo="node", notify_on_first_check=False)
        save_task_configuration(task, {Detection.Kind.RELEASE: {}})
        task.channels.set(channels)

        releases = [{"id": 1, "tag_name": "v1.0.0", "draft": False, "prerelease": False}]
        release_url = "https://github.com/team/node/releases/tag/v2.0.0"
        direct_requests = []
        proxy_paths = []
        cards = []
        real_client = httpx.Client

        def source(request):
            self.assertEqual(request.url.path, "/repos/team/node/releases")
            return httpx.Response(200, json=releases)

        def direct(request):
            direct_requests.append((request.url.host, request.url.path))
            body = json.loads(request.content)
            if request.url.host == "bark.example":
                self.assertEqual(request.url.path, "/prefix/push")
                self.assertEqual(body["device_key"], "fixture-device")
                self.assertEqual(body["title"], "Node · v2.0.0")
                self.assertEqual(body["group"], "Node releases")
                self.assertEqual(body["level"], "timeSensitive")
                self.assertEqual(body["url"], release_url)
                return httpx.Response(200, json={"code": 200, "message": "success"})
            if request.url.host == "api.telegram.org":
                return httpx.Response(200, json={"ok": True})
            self.assertEqual(request.url.host, "lark.example")
            return httpx.Response(200, json={"code": 0})

        def proxied(request):
            self.assertEqual(request.url.host, "api.dingtalk.com")
            proxy_paths.append(request.url.path)
            if request.url.path == "/v1.0/oauth2/accessToken":
                self.assertEqual(json.loads(request.content), {
                    "appKey": "worker-fixture-app", "appSecret": "fixture-app-secret",
                })
                return httpx.Response(200, json={"accessToken": "fixture-app-token", "expireIn": 7200})
            self.assertEqual(request.url.path, "/v1.0/im/v1.0/robot/interactiveCards/send")
            self.assertEqual(request.headers["x-acs-dingtalk-access-token"], "fixture-app-token")
            cards.append(json.loads(request.content))
            if len(cards) == 1:
                return httpx.Response(503, json={"code": "serviceUnavailable"})
            return httpx.Response(200, json={"processQueryKey": "accepted-card"})

        def proxy_client(**options):
            self.assertFalse(options["trust_env"])
            self.assertEqual(str(options["proxy"].url), "http://relay.example:8080")
            return real_client(transport=httpx.MockTransport(proxied), trust_env=False)

        with (
            real_client(transport=httpx.MockTransport(source)) as upstream,
            real_client(transport=httpx.MockTransport(direct)) as notification_http,
            patch("sentinel.monitoring.notifiers.httpx.Client", side_effect=proxy_client),
        ):
            collector = SourceClient(upstream)
            run_cycle(collector, notification_http)
            self.assertFalse(Delivery.objects.exists())
            releases.insert(0, {
                "id": 2, "tag_name": "v2.0.0", "draft": False, "prerelease": False,
                "published_at": timezone.now().isoformat(), "html_url": release_url, "body": "Release details",
            })
            queue_checks([task.pk])
            run_cycle(collector, notification_http)
            event = UpdateEvent.objects.get(event_type=UpdateEvent.Type.RELEASE_PUBLISHED)
            self.assertCountEqual(event.delivery_set.values_list("channel_id", flat=True), [item.pk for item in channels])
            sent = event.delivery_set.exclude(channel=dingtalk)
            self.assertEqual(sent.filter(status=Delivery.Status.SENT).count(), 4)
            self.assertEqual(sent.get(channel=bark).upstream_code, "200")
            self.assertEqual(sent.get(channel=bark).get_status_display(), "接口已接受")
            queued = event.delivery_set.get(channel=dingtalk)
            self.assertEqual((queued.status, queued.response_status), (Delivery.Status.RETRY, 503))

            MonitorTask.objects.filter(pk=task.pk).update(name="Renamed after event")
            Delivery.objects.filter(pk=queued.pk).update(next_attempt_at=timezone.now())
            run_cycle(collector, notification_http)

        queued.refresh_from_db()
        self.assertEqual((queued.status, queued.attempts), (Delivery.Status.SENT, 2))
        self.assertEqual(queued.upstream_request_id, "accepted-card")
        self.assertEqual(cards[0], cards[1])
        self.assertTrue(cards[0]["cardBizId"])
        self.assertEqual(json.loads(cards[0]["cardData"])["header"]["title"]["text"], "Node · v2.0.0")
        self.assertCountEqual(direct_requests, [
            ("bark.example", "/prefix/push"), ("api.telegram.org", "/bot123:fixture_bot/sendMessage"),
            ("lark.example", "/one"), ("lark.example", "/two"),
        ])
        self.assertEqual(proxy_paths, ["/v1.0/oauth2/accessToken", "/v1.0/im/v1.0/robot/interactiveCards/send",
                                       "/v1.0/im/v1.0/robot/interactiveCards/send"])

    def test_explicit_native_test_reports_acceptance_without_version_event(self):
        channel = self.create_channel(
            "Bark device", WebhookChannel.Kind.BARK, enabled=False,
            encrypted_bark_device_key=encrypt_secret("fixture-test-device"),
        )
        delivery = enqueue_test(channel.pk)

        def receiver(request):
            self.assertEqual(str(request.url), "https://api.day.app/push")
            body = json.loads(request.content)
            self.assertIn("测试通知", body["title"])
            self.assertEqual(body["group"], "Release Sentinel")
            self.assertTrue(body["url"].startswith("https://"))
            return httpx.Response(200, json={"code": 200, "message": "success"})

        with httpx.Client(transport=httpx.MockTransport(receiver)) as http:
            run_cycle(SourceClient(), http)

        delivery.refresh_from_db()
        self.assertIsNone(delivery.event_id)
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertEqual(delivery.status, Delivery.Status.SENT)
        result = QueueRecord.objects.get(delivery=delivery)
        self.assertEqual(result.status, QueueRecord.Status.SUCCEEDED)
        self.assertIn("接口已接受", result.result)

    def test_pending_delivery_blocks_destination_change_for_both_native_channels(self):
        for kind, field in (
            (WebhookChannel.Kind.DINGTALK, "dingtalk_open_conversation_id"),
            (WebhookChannel.Kind.BARK, "encrypted_bark_device_key"),
        ):
            with self.subTest(kind=kind):
                channel = self.create_channel(kind.label, kind)
                delivery = enqueue_test(channel.pk)
                setattr(channel, field, "replacement")
                with self.assertRaisesMessage(ValidationError, "通道有待投递或重试记录"):
                    save_channel_configuration(channel)
                channel.refresh_from_db()
                self.assertEqual(channel.target_revision, delivery.target_revision)
                self.assertEqual(getattr(channel, field), "")

    def test_disabled_channel_proxy_never_falls_back_to_direct_sending(self):
        proxy = ProxyServer.objects.create(name="Disabled", alias="disabled", host="relay.example", port=8080, enabled=False)
        channel = self.create_channel(
            "Bark device", WebhookChannel.Kind.BARK, proxy=proxy,
            encrypted_bark_device_key=encrypt_secret("fixture-test-device"),
        )
        delivery = enqueue_test(channel.pk)

        def unexpected_request(request):
            self.fail("A disabled proxy must not cause a direct request")

        with httpx.Client(transport=httpx.MockTransport(unexpected_request)) as http:
            run_cycle(SourceClient(), http)

        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Delivery.Status.FAILED)
        self.assertIn("代理已停用", delivery.last_error)
