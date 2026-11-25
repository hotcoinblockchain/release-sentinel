import base64
import hmac
import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from django.test import TransactionTestCase

from ..delivery import enqueue_test, process_due, retry_failed
from ..models import CredentialReference, Delivery, DeliveryCooldown, Detection, MonitorTask, UpdateEvent, WebhookChannel
from ..notifiers import LARK_MAX_BYTES, TELEGRAM_MAX_CHARACTERS, normalize_telegram_chat_id


class NotificationTests(TransactionTestCase):
    now = datetime(2026, 11, 25, 8, tzinfo=UTC)

    def tick(self, now, handler):
        with (
            patch("sentinel.monitoring.delivery.timezone.now", return_value=now),
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
        ):
            return process_due(client, limit=20)

    def queue_test(self, channel):
        with patch("sentinel.monitoring.delivery.timezone.now", return_value=self.now):
            return enqueue_test(channel.pk)

    def event(self, event_type=UpdateEvent.Type.VERSION_CHANGED, *, incident_id=None, detection=None):
        if detection is None:
            task = MonitorTask.objects.create(name="上游 <at user_id=\"all\">Project</at>", owner="org", repo="repo")
            detection = Detection.objects.create(task=task, kind=Detection.Kind.VERSION)
        return UpdateEvent.objects.create(
            detection=detection, source=detection.task.source, task_name=detection.task.name,
            repository=detection.task.repository, kind=detection.kind, event_type=event_type,
            old_value="2.0", new_value="1.9", url="https://releases.example/v1.9",
            details={"title": "任意 <at user_id=\"all\">名称</at>", "message": "🐦" * 20_000},
            discovered_at=self.now, incident_id=incident_id,
        )

    def queue(self, event, channel, **kwargs):
        return Delivery.objects.create(
            event=event, channel=channel, payload=event.webhook_payload(), next_attempt_at=self.now, **kwargs,
        )

    @patch.dict(os.environ, {"TEST_LARK_URL": "https://lark.example/hook/test-webhook-key", "TEST_LARK_SIGN": "test-sign"})
    def test_lark_signs_each_attempt_and_bounds_serialized_body(self):
        signing = CredentialReference.objects.create(
            alias="signing", kind=CredentialReference.Kind.SIGNING_SECRET, env_name="TEST_LARK_SIGN",
        )
        channel = WebhookChannel.objects.create(
            name="Lark", kind=WebhookChannel.Kind.LARK, url_env="TEST_LARK_URL",
            signing_credential=signing, message_prefix="发布  监控",
        )
        event = self.event()
        delivery = self.queue(event, channel)
        signatures = []

        def lark(request):
            self.assertEqual(request.url.path, "/hook/test-webhook-key")
            self.assertLessEqual(len(request.content), LARK_MAX_BYTES)
            body = json.loads(request.content)
            self.assertEqual(body["msg_type"], "text")
            timestamp = body["timestamp"]
            key = f"{timestamp}\ntest-sign".encode()
            expected = base64.b64encode(hmac.digest(key, b"", "sha256")).decode()
            self.assertEqual(body["sign"], expected)
            signatures.append((timestamp, body["sign"]))
            message = body["content"]["text"]
            self.assertTrue(message.startswith("发布  监控\n"))
            for essential in (str(event.pk), "2.0 → 1.9", "https://releases.example/v1.9"):
                self.assertIn(essential, message)
            self.assertNotIn("<at", message)
            self.assertTrue(message.endswith("…"))
            return httpx.Response(200, json={"code": 11232 if len(signatures) == 1 else 0})

        self.assertEqual(self.tick(self.now, lark), 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Delivery.Status.RETRY)
        self.assertEqual(self.tick(self.now + timedelta(minutes=1), lark), 1)
        self.assertNotEqual(*signatures)
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.attempts), (Delivery.Status.SENT, 2))
        event.refresh_from_db()
        self.assertEqual(len(event.details["message"]), 20_000)

    @patch.dict(os.environ, {"TEST_LARK_URL": "https://lark.example/hook/hidden-key"})
    def test_lark_business_failure_is_terminal_and_legacy_success_remains_valid(self):
        channel = WebhookChannel.objects.create(
            name="Feishu", kind=WebhookChannel.Kind.LARK, url_env="TEST_LARK_URL",
        )
        first = self.queue_test(channel)
        second = self.queue_test(channel)
        replies = iter([
            {"code": 19024, "msg": "echo hidden-key"},
            {"StatusCode": 0, "StatusMessage": "success"},
        ])

        def lark(request):
            self.assertNotIn("sign", json.loads(request.content))
            return httpx.Response(200, json=next(replies))

        with self.assertLogs("sentinel.monitoring.delivery", "WARNING") as output:
            self.assertEqual(self.tick(self.now, lark), 2)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIn("关键词", first.last_error)
        self.assertNotIn("hidden-key", first.last_error + " ".join(output.output))
        self.assertEqual((first.status, first.response_status), (Delivery.Status.FAILED, 200))
        self.assertEqual(second.status, Delivery.Status.SENT)

    @patch.dict(os.environ, {
        "TEST_BOT_TOKEN": "123:LOCAL_TEST_TOKEN", "TEST_BOT_ALIAS": "123:LOCAL_TEST_TOKEN",
        "TEST_WEBHOOK": "https://webhook.example/sibling",
    })
    def test_telegram_rate_limit_defers_same_bot_but_not_other_channel_and_recovers_after_restart(self):
        first = WebhookChannel.objects.create(
            name="First chat", kind=WebhookChannel.Kind.TELEGRAM, bot_token_env="TEST_BOT_TOKEN",
            chat_id="-10012345", message_thread_id=42,
        )
        second = WebhookChannel.objects.create(
            name="Second chat", kind=WebhookChannel.Kind.TELEGRAM, bot_token_env="TEST_BOT_ALIAS",
            chat_id="@project_news",
        )
        third = WebhookChannel.objects.create(name="Generic", url_env="TEST_WEBHOOK")
        event = self.event()
        sent_later = self.queue(event, first)
        held = self.queue(event, second)
        unrelated = self.queue(event, third)
        calls = []

        def post(request):
            body = json.loads(request.content)
            if request.url.host == "webhook.example":
                self.assertEqual(body, event.webhook_payload())
                calls.append("generic")
                return httpx.Response(204)
            self.assertEqual(request.url.path, "/bot123:LOCAL_TEST_TOKEN/sendMessage")
            self.assertNotIn("parse_mode", body)
            self.assertLessEqual(len(body["text"].encode("utf-16-le")) // 2, TELEGRAM_MAX_CHARACTERS)
            self.assertNotIn("<at", body["text"])
            self.assertIn(str(event.pk), body["text"])
            self.assertIn("1.9", body["text"])
            chat = body["chat_id"]
            calls.append(chat)
            if chat == -10012345:
                self.assertEqual(body["message_thread_id"], 42)
                if calls.count(chat) == 1:
                    return httpx.Response(429, headers={"Retry-After": "30"}, json={
                        "ok": False, "error_code": 429, "parameters": {"retry_after": 420},
                    })
            elif chat == "@project_news":
                self.assertNotIn("message_thread_id", body)
            return httpx.Response(200, json={"ok": True})

        self.assertEqual(self.tick(self.now, post), 2)
        self.assertEqual(calls, [-10012345, "generic"])
        for row in (sent_later, held, unrelated):
            row.refresh_from_db()
        next_time = self.now + timedelta(minutes=7)
        self.assertEqual((sent_later.status, sent_later.next_attempt_at), (Delivery.Status.RETRY, next_time))
        self.assertEqual((held.status, held.next_attempt_at, held.attempts), (Delivery.Status.PENDING, next_time, 0))
        self.assertEqual(unrelated.status, Delivery.Status.SENT)
        self.assertEqual(DeliveryCooldown.objects.get().next_allowed_at, next_time)
        self.assertEqual(self.tick(self.now + timedelta(minutes=2), post), 0)
        self.assertEqual(self.tick(next_time, post), 2)
        self.assertEqual(calls, [-10012345, "generic", -10012345, "@project_news"])
        self.assertEqual(Delivery.objects.filter(status=Delivery.Status.SENT).count(), 3)

    @patch.dict(os.environ, {"TEST_BOT_TOKEN": "123:LOCAL_SECRET"})
    def test_telegram_api_error_and_timeout_redact_token(self):
        channel = WebhookChannel.objects.create(
            name="Telegram", kind=WebhookChannel.Kind.TELEGRAM,
            bot_token_env="TEST_BOT_TOKEN", chat_id="-10099",
        )
        first = self.queue_test(channel)
        second = self.queue_test(channel)
        responses = iter(("error", "timeout"))

        def failure(request):
            if next(responses) == "error":
                return httpx.Response(200, json={
                    "ok": False, "error_code": 400, "description": f"Bad Request: chat not found ({request.url})",
                })
            raise httpx.ReadTimeout(f"error at {request.url}", request=request)

        with self.assertLogs("sentinel.monitoring.delivery", "WARNING") as output:
            self.assertEqual(self.tick(self.now, failure), 2)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, first.response_status), (Delivery.Status.FAILED, 200))
        self.assertIn("目标会话不存在", first.last_error)
        self.assertEqual(second.status, Delivery.Status.RETRY)
        self.assertNotIn("LOCAL_SECRET", first.last_error + second.last_error + " ".join(output.output))
        self.assertEqual(normalize_telegram_chat_id("-123"), "-123")
        self.assertEqual(normalize_telegram_chat_id("@channel_name"), "@channel_name")
        with self.assertRaises(ValueError):
            normalize_telegram_chat_id("https://example.com/chat")

    @patch.dict(os.environ, {"A_WEBHOOK": "https://sinks.example/a", "B_WEBHOOK": "https://sinks.example/b"})
    def test_recovery_waits_for_its_own_fault_and_replay_marks_history(self):
        fault = self.event(UpdateEvent.Type.SOURCE_FAILED, incident_id=uuid4())
        recovery = self.event(
            UpdateEvent.Type.SOURCE_RECOVERED, incident_id=fault.incident_id, detection=fault.detection,
        )
        channel_a = WebhookChannel.objects.create(name="A", url_env="A_WEBHOOK")
        channel_b = WebhookChannel.objects.create(name="B", url_env="B_WEBHOOK")
        recovery_a = self.queue(recovery, channel_a)
        self.queue(recovery, channel_b)
        fault_a = self.queue(fault, channel_a)
        self.queue(fault, channel_b)
        calls = []

        def post(request):
            body = json.loads(request.content)
            key = (request.url.path, body["event_type"])
            calls.append(key)
            if key == ("/a", "source_failed"):
                if calls.count(key) == 1:
                    return httpx.Response(503)
                if calls.count(key) == 2:
                    return httpx.Response(403)
                self.assertTrue(body["delivery_context"]["historical_replay"])
                self.assertFalse(body["delivery_context"]["incident_active"])
                self.assertEqual(body["discovered_at"], fault.discovered_at.isoformat())
            return httpx.Response(204)

        self.assertEqual(self.tick(self.now, post), 2)
        self.assertEqual(calls, [("/a", "source_failed"), ("/b", "source_failed")])
        self.assertEqual(self.tick(self.now, post), 1)
        self.assertEqual(calls[-1], ("/b", "source_recovered"))
        after_retry = self.now + timedelta(minutes=1)
        self.assertEqual(self.tick(after_retry, post), 1)
        fault_a.refresh_from_db()
        self.assertEqual(fault_a.status, Delivery.Status.FAILED)
        with patch("sentinel.monitoring.delivery.timezone.now", return_value=after_retry):
            self.assertEqual(retry_failed([fault_a.pk]), 1)
        self.assertEqual(self.tick(after_retry, post), 2)
        self.assertEqual(calls[-2:], [("/a", "source_recovered"), ("/a", "source_failed")])
        recovery_a.refresh_from_db()
        self.assertEqual(recovery_a.status, Delivery.Status.SENT)
        fault_a.refresh_from_db()
        self.assertNotIn("delivery_context", fault_a.payload)

    @patch.dict(os.environ, {"TEST_RECEIVER": "https://mock.example/webhook"})
    def test_edited_target_rejects_stale_replay_and_canceled_delivery_does_not_revive(self):
        channel = WebhookChannel.objects.create(name="Target", url_env="TEST_RECEIVER")
        old = self.queue_test(channel)
        pending = self.queue_test(channel)
        Delivery.objects.filter(pk=old.pk).update(status=Delivery.Status.FAILED)
        WebhookChannel.objects.filter(pk=channel.pk).update(target_revision=1)
        self.assertEqual(retry_failed([old.pk]), 0)
        self.assertEqual(self.tick(self.now, lambda _: self.fail("stale target requested")), 0)
        pending.refresh_from_db()
        self.assertEqual(pending.status, Delivery.Status.CANCELED)

        active = self.queue_test(channel)

        def close_in_flight(_):
            Delivery.objects.filter(pk=active.pk).update(status=Delivery.Status.CANCELED)
            return httpx.Response(503)

        self.assertEqual(self.tick(self.now, close_in_flight), 1)
        active.refresh_from_db()
        self.assertEqual(active.status, Delivery.Status.CANCELED)
