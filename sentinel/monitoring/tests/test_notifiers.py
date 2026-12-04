import base64
import hmac
import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from cryptography.fernet import Fernet
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from ..credentials import encrypt_secret
from ..delivery import enqueue_test, process_due, retry_failed
from ..models import CredentialReference, Delivery, DeliveryCooldown, Detection, MonitorTask, UpdateEvent, WebhookChannel
from ..notifiers import (
    LARK_MAX_BYTES, TELEGRAM_MAX_CHARACTERS, Target, _display_time, normalize_telegram_chat_id, post_notification,
)


class NotificationTimeDisplayTests(SimpleTestCase):
    @override_settings(SYSTEM_TIME_ZONE=ZoneInfo("America/New_York"))
    def test_valid_times_localize_and_malformed_or_naive_times_remain_safe(self):
        self.assertEqual(_display_time("2026-07-02T01:20:30Z"), "2026-07-01 21:20:30-04:00")
        self.assertEqual(_display_time("2026-11-25T08:00:00+00:00"), "2026-11-25 03:00:00-05:00")
        self.assertEqual(_display_time("2026-02-31T08:00:00+00:00"), "2026-02-31T08:00:00+00:00")
        self.assertEqual(_display_time("2026-11-25T08:00:00"), "2026-11-25T08:00:00")
        self.assertEqual(_display_time("旧记录\n<时间>"), "旧记录 ＜时间＞")
        self.assertEqual(_display_time(None), "")


class NotificationPresentationTests(SimpleTestCase):
    def render(self, payload, prefix=""):
        bodies = []

        def receive(request):
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 0, "ok": True})

        with httpx.Client(transport=httpx.MockTransport(receive)) as client:
            for kind in (WebhookChannel.Kind.LARK, WebhookChannel.Kind.TELEGRAM):
                target = Target(kind, httpx.URL("https://receiver.example/hook"), kind, chat_id="123", prefix=prefix)
                result = post_notification(client, target, payload, datetime(2026, 11, 25, 8, tzinfo=UTC))
                self.assertEqual(result.error, "")
        return bodies

    @override_settings(SYSTEM_TIME_ZONE=ZoneInfo("Asia/Singapore"))
    def test_release_notifications_show_publication_time_and_discovery_time(self):
        cases = (
            ({"event_type": "release_published"}, "2026-12-04T03:11:17Z"),
            ({"event_type": "release_prereleased", "source": "github"}, "2026-12-04T03:11:17Z"),
            ({"event_type": "release_published", "source": "gitlab"}, "2026-12-04T03:11:17Z"),
            ({"event_type": "release_published"}, None),
            ({"event_type": "tag_created"}, "2026-12-04T03:11:17Z"),
        )
        for event, upstream_at in cases:
            with self.subTest(event=event, upstream_at=upstream_at):
                lark, telegram = self.render({
                    "task_name": "示例节点", "new_value": "v2.0",
                    "discovered_at": "2026-12-04T03:20:00Z", "upstream_at": upstream_at,
                    **event,
                })
                lark_text, = [item["text"]["content"] for item in lark["card"]["elements"]]
                for message in (lark_text, telegram["text"]):
                    self.assertIn("发生时间：2026-12-04 11:20:00+08:00", message.splitlines())
                    if upstream_at and event["event_type"] != "tag_created":
                        self.assertIn("发布时间：2026-12-04 11:11:17+08:00", message.splitlines())
                    else:
                        self.assertNotIn("发布时间：", message)

    def test_release_title_and_links_keep_special_characters_and_utf16_offsets(self):
        task_name = "钱包 & <冷链> (香港) 🚀"
        url = "https://releases.example/发布(v1.8.0)?ref=(最新)&from=飞书#说明"
        title = f"{task_name} · v1.8.0(Release Sentinel)"
        prefix = "发布🔔"
        lark, telegram = self.render({
            "task_name": task_name, "repository": "org/repo", "event_type": "release_published",
            "new_value": "v1.8.0", "details_url": url, "details": {"title": "上游 Release 标题"},
        }, prefix)

        self.assertEqual(lark["card"]["header"]["title"], {"tag": "plain_text", "content": title})
        summary, = [item["text"]["content"] for item in lark["card"]["elements"] if "extra" not in item]
        detail, = [item for item in lark["card"]["elements"] if "extra" in item]
        self.assertEqual(detail["tag"], "div")
        self.assertEqual(detail["text"]["content"], "详情：")
        self.assertEqual(detail["extra"]["tag"], "button")
        self.assertEqual(detail["extra"]["text"]["content"], "查看发布详情")
        self.assertEqual(detail["extra"]["url"], url)
        self.assertTrue(summary.startswith(f"{prefix}\n"))
        self.assertIn("类型：正式发布", summary)
        self.assertIn("上游 Release 标题", summary)
        self.assertNotIn(url, summary)

        text = telegram["text"]
        self.assertTrue(text.startswith(f"{title}\n{prefix}\n"))
        self.assertTrue(text.endswith("详情：查看发布详情"))
        self.assertIn("类型：正式发布", text)
        self.assertIn("上游 Release 标题", text)
        self.assertNotIn("parse_mode", telegram)
        self.assertNotIn(url, text)
        bold, link = telegram["entities"]
        self.assertEqual(bold, {"type": "bold", "offset": 0, "length": len(title.encode("utf-16-le")) // 2})
        self.assertEqual(link, {
            "type": "text_link", "url": url,
            "offset": len(text.removesuffix("查看发布详情").encode("utf-16-le")) // 2,
            "length": len("查看发布详情"),
        })

    def test_repository_release_emphasis_colors_lark_header_and_marks_telegram_heading(self):
        cases = (
            ("initial_observation", "red", ["强制升级", "主网硬分叉", "网络升级"], "🚨 [强制升级 · 主网硬分叉]"),
            ("release_prereleased", "orange", ["兼容性变更"], "⚠️ [兼容性变更]"),
            ("release_published", "blue", [], "🔄"),
        )
        url = "https://releases.example/v2"
        for source in ("github", "gitlab", None):
            for event_type, severity, labels, marker in cases:
                with self.subTest(source=source, severity=severity):
                    payload = {
                        "task_name": "示例节点 🚀", "repository": "org/repo",
                        "detection_type": "release", "event_type": event_type, "new_value": "v2.0",
                        "details_url": url, "details": {"release_emphasis": {"severity": severity, "labels": labels}},
                    }
                    if source is not None:
                        payload["source"] = source
                    lark, telegram = self.render(payload)
                    heading = f"{marker} 示例节点 🚀 · v2.0(Release Sentinel)"
                    self.assertEqual(lark["card"]["header"], {
                        "template": severity, "title": {"tag": "plain_text", "content": heading},
                    })
                    self.assertEqual(telegram["text"].splitlines()[0], heading)
                    encoded = telegram["text"].encode("utf-16-le")
                    bold, link = telegram["entities"]
                    self.assertEqual(bold, {"type": "bold", "offset": 0, "length": len(heading.encode("utf-16-le")) // 2})
                    start = 2 * link["offset"]
                    self.assertEqual(encoded[start:start + 2 * link["length"]].decode("utf-16-le"), "查看发布详情")
                    self.assertEqual(link["url"], url)

    def test_release_emphasis_stays_scoped_to_github_and_gitlab_release_payloads(self):
        cases = (
            ("git", "release_published", {"severity": "red", "labels": ["严重安全漏洞"]}),
            ("github", "version_changed", {"severity": "red", "labels": ["严重安全漏洞"]}),
            ("github", "release_published", {"severity": ["red"], "labels": ["严重安全漏洞"]}),
            ("gitlab", "release_published", None),
        )
        for source, event_type, emphasis in cases:
            with self.subTest(source=source, event_type=event_type, emphasis=emphasis):
                lark, telegram = self.render({
                    "task_name": "示例项目", "source": source, "event_type": event_type,
                    "new_value": "v2.0", "details": {"release_emphasis": emphasis},
                })
                heading = "示例项目 · v2.0(Release Sentinel)"
                self.assertEqual(lark["card"]["header"], {
                    "template": "blue", "title": {"tag": "plain_text", "content": heading},
                })
                self.assertEqual(telegram["text"].splitlines()[0], heading)

    def test_gitlab_release_notes_and_ai_summary_share_the_release_layout(self):
        notes = "版本说明：<tag> 🚀\n" + "变" * 300
        excerpt = notes[:256] + "…"
        summary = "AI 摘要（基于截断后的原文）\n解决同步问题。"
        lark, telegram = self.render({
            "source": "gitlab", "event_type": "release_published", "detection_type": "release",
            "task_name": "示例节点", "new_value": "v2.0", "details": {"release_notes": notes},
            "release_summary": {"text": "解决同步问题。", "input_truncated": True},
            "details_url": "https://gitlab.example/org/repo/-/releases/v2.0",
        })

        metadata, ai, label, lark_excerpt, _ = lark["card"]["elements"]
        self.assertIn("类型：正式发布", metadata["text"]["content"])
        self.assertEqual(ai["text"]["content"], summary)
        self.assertEqual(label["text"]["content"], "Release notes")
        self.assertEqual(lark_excerpt["text"]["content"], excerpt)
        self.assertIn(f"\n{summary}\nRelease notes\n{excerpt.replace('<tag>', '＜tag＞')}\n", telegram["text"])
        self.assertTrue(telegram["text"].endswith("详情：查看发布详情"))

    def test_headings_for_other_versions_and_events_without_url(self):
        cases = (
            ("tag_created", "payroll", "0123456789abcdef", {"tag": "v4.2"}, "payroll · v4.2(Release Sentinel)"),
            ("tag_target_changed", "payroll", "0123456789abcdef", {"tag": "v4.2"}, "payroll · v4.2(Release Sentinel)"),
            ("commit_head_changed", "payroll", "0123456789abcdef", {}, "payroll · 01234567(Release Sentinel)"),
            ("version_discovered", None, "v4.3", {}, "org/repo · v4.3(Release Sentinel)"),
            ("source_failed", "payroll", None, {}, "Release Sentinel · 运行故障"),
            ("source_recovered", "payroll", None, {}, "Release Sentinel · 运行恢复"),
            ("test", None, None, {}, "Release Sentinel · 测试通知"),
        )
        for kind, task_name, new_value, details, expected in cases:
            with self.subTest(event_type=kind):
                lark, telegram = self.render({
                    "task_name": task_name, "event_type": kind, "new_value": new_value,
                    "details": details, "repository": "org/repo" if kind != "test" else None,
                })
                self.assertEqual(lark["card"]["header"]["title"]["content"], expected)
                self.assertEqual(telegram["text"].splitlines()[0], expected)
                self.assertNotIn("查看详情", telegram["text"])
                self.assertFalse(any(item["type"] == "text_link" for item in telegram.get("entities", ())))
                self.assertTrue(all("extra" not in item for item in lark["card"]["elements"]))
                self.assertNotIn("None", telegram["text"])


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

    def lark_contents(self, body):
        self.assertEqual(body["msg_type"], "interactive")
        self.assertNotIn("content", body)
        card = body["card"]
        self.assertEqual(card["header"]["title"]["tag"], "plain_text")
        for element in card["elements"]:
            self.assertEqual((element["tag"], element["text"]["tag"]), ("div", "plain_text"))
        return [element["text"]["content"] for element in card["elements"] if "extra" not in element]

    @override_settings(SYSTEM_TIME_ZONE=ZoneInfo("Asia/Singapore"))
    @patch.dict(os.environ, {
        "TEST_TIME_GENERIC_URL": "https://generic.example/hook",
        "TEST_TIME_LARK_URL": "https://lark.example/hook",
        "TEST_TIME_TELEGRAM_TOKEN": "123:FIXTURE_TOKEN",
    })
    def test_human_notification_times_localize_but_generic_webhook_payload_is_unchanged(self):
        event = self.event(UpdateEvent.Type.SOURCE_FAILED, incident_id=uuid4())
        event.details = {"first_failed_at": "2026-11-25T05:30:00-02:00", "consecutive_failures": 3}
        event.save(update_fields=["details"])
        channels = (
            WebhookChannel.objects.create(name="Generic", url_env="TEST_TIME_GENERIC_URL"),
            WebhookChannel.objects.create(name="Lark", kind=WebhookChannel.Kind.LARK, url_env="TEST_TIME_LARK_URL"),
            WebhookChannel.objects.create(
                name="Telegram", kind=WebhookChannel.Kind.TELEGRAM, bot_token_env="TEST_TIME_TELEGRAM_TOKEN",
                chat_id="-10012345",
            ),
        )
        deliveries = [self.queue(event, channel) for channel in channels]

        def post(request):
            body = json.loads(request.content)
            if request.url.host == "generic.example":
                self.assertEqual(body, event.webhook_payload())
                self.assertEqual(body["discovered_at"], "2026-11-25T08:00:00+00:00")
                self.assertEqual(body["details"]["first_failed_at"], "2026-11-25T05:30:00-02:00")
                return httpx.Response(204)
            is_lark = request.url.host == "lark.example"
            text = self.lark_contents(body)[0] if is_lark else body["text"]
            self.assertIn("发生时间：2026-11-25 16:00:00+08:00", text)
            self.assertIn("首次失败：2026-11-25 15:30:00+08:00", text)
            return httpx.Response(200, json={"code": 0} if is_lark else {"ok": True})

        self.assertEqual(self.tick(self.now, post), 3)
        for delivery in deliveries:
            delivery.refresh_from_db()
            self.assertEqual(delivery.status, Delivery.Status.SENT)
            self.assertEqual(delivery.payload, event.webhook_payload())

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    @patch.dict(os.environ, {"TEST_STORED_HOOK_FALLBACK": "https://fallback.example/hook"})
    def test_stored_webhook_address_wins_over_environment_fallback(self):
        channel = WebhookChannel.objects.create(
            name="Stored Webhook", url_env="TEST_STORED_HOOK_FALLBACK",
            encrypted_webhook_url=encrypt_secret(" https://stored.example/hook?key=fixture#unused "),
        )
        delivery = self.queue_test(channel)

        def webhook(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "https://stored.example/hook?key=fixture")
            self.assertEqual(json.loads(request.content), delivery.payload)
            return httpx.Response(204)

        self.assertEqual(self.tick(self.now, webhook), 1)
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.response_status), (Delivery.Status.SENT, 204))

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    @patch.dict(os.environ, {"TEST_STORED_SIGN_FALLBACK": "fixture-fallback"})
    def test_lark_signs_with_the_stored_secret(self):
        secret = "fixture-direct-signing-secret"
        fallback = CredentialReference.objects.create(
            alias="fallback-signing", kind=CredentialReference.Kind.SIGNING_SECRET, env_name="TEST_STORED_SIGN_FALLBACK",
        )
        channel = WebhookChannel.objects.create(
            name="Stored Lark", kind=WebhookChannel.Kind.LARK, signing_credential=fallback,
            encrypted_webhook_url=encrypt_secret("https://stored.example/lark"),
            encrypted_signing_secret=encrypt_secret(secret),
        )
        delivery = self.queue_test(channel)

        def lark(request):
            self.assertEqual(str(request.url), "https://stored.example/lark")
            body = json.loads(request.content)
            self.assertEqual(len(self.lark_contents(body)), 1)
            self.assertEqual(body["timestamp"], str(int(self.now.timestamp())))
            key = f"{body['timestamp']}\n{secret}".encode()
            self.assertEqual(body["sign"], base64.b64encode(hmac.digest(key, b"", "sha256")).decode())
            self.assertNotIn(secret.encode(), request.content)
            return httpx.Response(200, json={"code": 0})

        self.assertEqual(self.tick(self.now, lark), 1)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, Delivery.Status.SENT)

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    @patch.dict(os.environ, {
        "TEST_DIRECT_LARK_URL_FALLBACK": "https://fallback.example/lark",
        "TEST_DIRECT_LARK_SIGN_FALLBACK": "fixture-signing-legacy",
    })
    def test_direct_lark_configuration_can_explicitly_omit_a_signer(self):
        channel = WebhookChannel.objects.create(
            name="Lark", kind=WebhookChannel.Kind.LARK, url_env="TEST_DIRECT_LARK_URL_FALLBACK",
            encrypted_webhook_url=encrypt_secret("https://stored.example/lark"),
            signing_secret_env="TEST_DIRECT_LARK_SIGN_FALLBACK",
        )

        def lark(request):
            self.assertEqual(str(request.url), "https://stored.example/lark")
            body = json.loads(request.content)
            self.assertEqual(body["card"]["header"]["title"]["content"], "Release Sentinel · 测试通知")
            self.assertEqual(len(self.lark_contents(body)), 1)
            if channel.direct_webhook_config:
                self.assertNotIn("timestamp", body)
                self.assertNotIn("sign", body)
            else:
                self.assertIn("sign", body)
            return httpx.Response(200, json={"code": 0})

        first = self.queue_test(channel)
        self.assertEqual(self.tick(self.now, lark), 1)
        channel.direct_webhook_config = True
        channel.save(update_fields=["direct_webhook_config"])
        second = self.queue_test(channel)
        self.assertEqual(self.tick(self.now, lark), 1)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), (Delivery.Status.SENT, Delivery.Status.SENT))

        channel.encrypted_webhook_url = ""
        channel.save(update_fields=["encrypted_webhook_url"])
        incomplete = self.queue_test(channel)
        self.assertEqual(self.tick(self.now, lambda _: self.fail("direct Webhook used legacy fallback")), 1)
        incomplete.refresh_from_db()
        self.assertEqual(incomplete.status, Delivery.Status.FAILED)
        self.assertIn("configuration:", incomplete.last_error)

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    @patch.dict(os.environ, {"TEST_STORED_TELEGRAM_FALLBACK": "123:LEGACY_FALLBACK"})
    def test_telegram_uses_the_stored_token_and_observes_rotation(self):
        channel = WebhookChannel.objects.create(
            name="Stored Telegram", kind=WebhookChannel.Kind.TELEGRAM, chat_id="-10012345", message_thread_id=2,
            bot_token_env="TEST_STORED_TELEGRAM_FALLBACK", encrypted_bot_token=encrypt_secret("123:STORED_FIRST"),
        )
        seen_paths = []

        def telegram(request):
            self.assertEqual((request.method, request.url.host), ("POST", "api.telegram.org"))
            body = json.loads(request.content)
            self.assertEqual((body["chat_id"], body["message_thread_id"]), (-10012345, 2))
            seen_paths.append(request.url.path)
            return httpx.Response(200, json={"ok": True})

        first = self.queue_test(channel)
        self.assertEqual(self.tick(self.now, telegram), 1)
        channel.encrypted_bot_token = encrypt_secret("123:STORED_ROTATED")
        channel.save(update_fields=["encrypted_bot_token"])
        second = self.queue_test(channel)
        self.assertEqual(self.tick(self.now, telegram), 1)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), (Delivery.Status.SENT, Delivery.Status.SENT))
        self.assertEqual(seen_paths, ["/bot123:STORED_FIRST/sendMessage", "/bot123:STORED_ROTATED/sendMessage"])

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    @patch.dict(os.environ, {
        "TEST_STORED_HOOK_FALLBACK": "https://fallback.example/hook",
        "TEST_STORED_SIGN_FALLBACK": "fixture-fallback",
        "TEST_STORED_TELEGRAM_FALLBACK": "123:LEGACY_FALLBACK",
    })
    def test_unreadable_stored_values_fail_without_request_or_fallback(self):
        address = "https://stored.example/private-hook-token"
        secret = "private-signing-secret"
        token = "123:PRIVATE_STORED_TELEGRAM"
        with override_settings(CREDENTIAL_KEY=Fernet.generate_key()):
            url_ciphertext = encrypt_secret(address)
            signing_ciphertext = encrypt_secret(secret)
            token_ciphertext = encrypt_secret(token)
        webhook = WebhookChannel.objects.create(
            name="Unreadable Hook", url_env="TEST_STORED_HOOK_FALLBACK", encrypted_webhook_url=url_ciphertext,
        )
        lark = WebhookChannel.objects.create(
            name="Unreadable Signature", kind=WebhookChannel.Kind.LARK, url_env="TEST_STORED_HOOK_FALLBACK",
            signing_secret_env="TEST_STORED_SIGN_FALLBACK", encrypted_signing_secret=signing_ciphertext,
        )
        telegram = WebhookChannel.objects.create(
            name="Unreadable Telegram", kind=WebhookChannel.Kind.TELEGRAM, chat_id="-10012345",
            bot_token_env="TEST_STORED_TELEGRAM_FALLBACK", encrypted_bot_token=token_ciphertext,
        )
        deliveries = [self.queue_test(channel) for channel in (webhook, lark, telegram)]

        with self.assertLogs("sentinel.monitoring.delivery", "WARNING") as output:
            self.assertEqual(self.tick(self.now, lambda _: self.fail("unreadable stored credentials sent a request")), 3)
        for delivery in deliveries:
            delivery.refresh_from_db()
            self.assertEqual((delivery.status, delivery.response_status), (Delivery.Status.FAILED, None))
            self.assertIn("configuration:", delivery.last_error)
            for sensitive in (address, secret, token, url_ciphertext, signing_ciphertext, token_ciphertext):
                self.assertNotIn(sensitive, delivery.last_error + " ".join(output.output))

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
            timestamp = body["timestamp"]
            key = f"{timestamp}\ntest-sign".encode()
            expected = base64.b64encode(hmac.digest(key, b"", "sha256")).decode()
            self.assertEqual(body["sign"], expected)
            signatures.append((timestamp, body["sign"]))
            message, = self.lark_contents(body)
            self.assertTrue(message.startswith("发布  监控\n"))
            for essential in (str(event.pk), "2.0 → 1.9"):
                self.assertIn(essential, message)
            detail, = [item["extra"] for item in body["card"]["elements"] if "extra" in item]
            self.assertEqual(detail["text"]["content"], "查看详情")
            self.assertEqual(detail["url"], event.url)
            self.assertNotIn(event.url, message)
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

    @patch.dict(os.environ, {"TEST_LARK_RELEASE_URL": "https://lark.example/hook/release-fixture"})
    def test_lark_release_card_keeps_line_breaks_and_bounds_release_notes(self):
        channel = WebhookChannel.objects.create(
            name="Releases", kind=WebhookChannel.Kind.LARK, url_env="TEST_LARK_RELEASE_URL",
        )
        short = "# 更新\n- **修复**\n<at id=all>literal</at>"
        long = "更新内容\n" + "🐦" * 256
        cases = (
            (UpdateEvent.Type.RELEASE_PUBLISHED, short, short),
            (UpdateEvent.Type.RELEASE_PRERELEASED, long, long[:256] + "…"),
            (UpdateEvent.Type.RELEASE_PUBLISHED, "\ud800bad UTF-8", "?bad UTF-8"),
            (UpdateEvent.Type.RELEASE_PUBLISHED, " \n\t ", ""),
            (UpdateEvent.Type.VERSION_CHANGED, "仅用于发布事件", ""),
        )
        expected = {}
        for kind, notes, excerpt in cases:
            event = self.event(kind)
            event.details["release_notes"] = notes
            event.save(update_fields=["details"])
            self.queue(event, channel)
            expected[str(event.pk)] = excerpt

        def lark(request):
            self.assertLessEqual(len(request.content), LARK_MAX_BYTES)
            body = json.loads(request.content)
            self.assertNotIn("sign", body)
            self.assertNotIn("timestamp", body)
            summary, *notes = self.lark_contents(body)
            event_id = next(line.removeprefix("事件 ID：") for line in summary.splitlines() if line.startswith("事件 ID："))
            excerpt = expected.pop(event_id)
            self.assertEqual(notes, ["Release notes", excerpt] if excerpt else [])
            detail, = [item["extra"] for item in body["card"]["elements"] if "extra" in item]
            self.assertEqual(detail["url"], "https://releases.example/v1.9")
            self.assertNotIn(detail["url"], summary)
            return httpx.Response(200, json={"code": 0})

        self.assertEqual(self.tick(self.now, lark), len(cases))
        self.assertEqual(expected, {})
        self.assertEqual(Delivery.objects.filter(status=Delivery.Status.SENT).count(), len(cases))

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
        MonitorTask.objects.filter(id=event.detection.task_id).update(name="Later renamed task")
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
            self.assertNotIn("<at", body["text"].partition("\n")[2])
            self.assertNotIn("Later renamed task", body["text"])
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
