import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
from django.test import SimpleTestCase, override_settings

from ..models import UpdateEvent, WebhookChannel
from ..notifiers import Target, post_notification
from ..provider_notifications import (
    BARK_BODY_BYTES, BARK_TEST_URL, DINGTALK_CARD_URL, DINGTALK_TOKEN_HEADER, DINGTALK_TOKEN_URL,
    BarkConfig, DingTalkConfig,
)


class ProviderNotificationTests(SimpleTestCase):
    now = datetime(2026, 12, 10, 6, tzinfo=UTC)
    release = {
        "event_id": "release-fixture-id", "task_name": "Bitcoin Core", "source": "github", "detection_type": "release",
        "event_type": UpdateEvent.Type.RELEASE_PUBLISHED, "old_value": "v29.0", "new_value": "v30.0",
        "discovered_at": "2026-12-10T06:00:00Z", "upstream_at": "2026-12-10T05:59:00Z",
        "details_url": "https://github.com/bitcoin/bitcoin/releases/tag/v30.0",
        "details": {"title": "Version 30.0", "release_notes": "Original excerpt"},
        "release_summary": {"text": "AI content", "input_truncated": True},
    }

    def dingtalk(self):
        config = DingTalkConfig(self._testMethodName, "app-secret-fixture", "robot-code", "group-id", "StandardCard")
        return Target(WebhookChannel.Kind.DINGTALK, httpx.URL(DINGTALK_CARD_URL), "dingtalk", dingtalk=config)

    def bark(self):
        config = BarkConfig("device-key-fixture", "Node releases", "critical", "minuet", "https://icons.example/bark.png")
        return Target(WebhookChannel.Kind.BARK, httpx.URL("https://bark.example/subpath/push"), "bark", bark=config)

    @override_settings(SYSTEM_TIME_ZONE=ZoneInfo("Asia/Singapore"))
    def test_dingtalk_request_uses_native_card_layout_and_buttons(self):
        requests = []
        target = self.dingtalk()

        def receive(request):
            requests.append(request)
            if str(request.url) == DINGTALK_TOKEN_URL:
                self.assertEqual(json.loads(request.content), {"appKey": target.dingtalk.app_key, "appSecret": "app-secret-fixture"})
                self.assertNotIn(DINGTALK_TOKEN_HEADER, request.headers)
                return httpx.Response(200, json={"accessToken": "token-fixture", "expireIn": 7200})
            return httpx.Response(200, json={"processQueryKey": "accepted-card-id" if len(requests) == 2 else "token-fixture"})

        with httpx.Client(transport=httpx.MockTransport(receive)) as client:
            sent = post_notification(client, target, self.release, self.now, delivery_id=51)
            test_message = {"event_type": "test", "event_id": "test-fixture", "new_value": "unrelated version"}
            tested = post_notification(client, target, test_message, self.now, delivery_id=52)

        self.assertEqual(sent.error, "")
        self.assertEqual(sent.upstream_request_id, "accepted-card-id")
        self.assertEqual(tested.error, "")
        self.assertEqual((tested.upstream_request_id, tested.upstream_code), ("", "accepted"))
        self.assertEqual([str(request.url) for request in requests], [DINGTALK_TOKEN_URL, DINGTALK_CARD_URL, DINGTALK_CARD_URL])
        self.assertTrue(all(request.method == "POST" for request in requests))
        self.assertEqual(requests[1].headers[DINGTALK_TOKEN_HEADER], "token-fixture")
        posted = json.loads(requests[1].content)
        self.assertEqual(set(posted), {"cardTemplateId", "cardBizId", "openConversationId", "robotCode", "cardData", "pullStrategy"})
        self.assertIs(posted["pullStrategy"], False)
        self.assertEqual((posted["cardTemplateId"], posted["openConversationId"], posted["robotCode"]),
                         ("StandardCard", "group-id", "robot-code"))
        card = json.loads(posted["cardData"])
        self.assertEqual(card["header"]["title"], {"type": "text", "text": "Bitcoin Core · v30.0"})
        metadata, summary, notes, action = card["contents"]
        for line in ("类型：正式发布", "来源：Github · release", "变化：v29.0 → v30.0", "发生时间：2026-12-10 14:00:00+08:00",
                     "发布时间：2026-12-10 13:59:00+08:00"):
            self.assertIn(line, metadata["text"].splitlines())
        self.assertIn("AI 摘要（基于截断后的原文）\nAI content", summary["text"])
        self.assertEqual(notes["text"], "Release notes\nOriginal excerpt")
        button, = action["actions"]
        self.assertEqual((action["type"], button["type"], button["actionType"]), ("action", "button", "openLink"))
        self.assertEqual(button["label"]["text"], "查看发布详情")
        self.assertEqual(button["url"], {"all": self.release["details_url"]})
        self.assertNotIn(self.release["details_url"], metadata["text"])
        test_card = json.loads(json.loads(requests[2].content)["cardData"])
        self.assertEqual(test_card["header"]["title"]["text"], "Release Sentinel · 测试通知")
        self.assertEqual([component["type"] for component in test_card["contents"]], ["text"])

    def test_dingtalk_reuses_shared_token_and_refreshes_invalid_or_expired_credentials(self):
        credentials = []
        card_attempts = []
        target = self.dingtalk()
        same_app = replace(target, dingtalk=replace(target.dingtalk, open_conversation_id="another-group"))

        def receive(request):
            if str(request.url) == DINGTALK_TOKEN_URL:
                token = f"token-fixture-{len(credentials) + 1}"
                credentials.append(token)
                return httpx.Response(200, json={"accessToken": token, "expireIn": 100})
            card_attempts.append((request.headers[DINGTALK_TOKEN_HEADER], json.loads(request.content)))
            if len(card_attempts) == 3:
                return httpx.Response(400, json={"code": "InvalidAuthentication", "requestId": "expired-at-upstream"})
            return httpx.Response(200, json={"processQueryKey": "accepted-card-id"})

        with (httpx.Client(transport=httpx.MockTransport(receive)) as client,
              patch("sentinel.monitoring.provider_notifications.monotonic", return_value=1000) as clock):
            self.assertEqual(post_notification(client, target, self.release, self.now, delivery_id=51).error, "")
            self.assertEqual(post_notification(client, same_app, self.release, self.now, delivery_id=52).error, "")
            self.assertEqual(len(credentials), 1)
            self.assertEqual(post_notification(client, target, self.release, self.now, delivery_id=51).error, "")
            self.assertEqual(len(credentials), 2)
            clock.return_value = 1091
            self.assertEqual(post_notification(client, target, self.release, self.now, delivery_id=53).error, "")
            self.assertEqual(len(credentials), 3)

        self.assertEqual([token for token, _ in card_attempts], [credentials[i] for i in (0, 0, 0, 1, 2)])
        first, other_channel, rejected, refreshed, new_delivery = [card for _, card in card_attempts]
        self.assertEqual(first, rejected)
        self.assertEqual(rejected, refreshed)
        self.assertNotEqual(first["cardBizId"], other_channel["cardBizId"])
        self.assertNotEqual(first["cardBizId"], new_delivery["cardBizId"])

    def test_dingtalk_authentication_and_card_results_are_independent(self):
        secret = "app-secret-fixture"
        cases = (
            (400, {"code": "invalidClientIdOrSecret", "requestId": "req-token", "message": secret},
             None, "AppKey 或 AppSecret 无效", False, False, "invalidClientIdOrSecret", "req-token"),
            (200, {"accessToken": "not-expiring"}, None, "响应缺少", False, False, "", ""),
            (200, None, (200, {"message": "ok"}), "响应缺少", False, False, "", ""),
            (200, None, (400, {"code": "param.error", "requestId": "req-card"}), "请求参数无效", False, False, "param.error", "req-card"),
            (200, None, (403, {"code": "Forbidden.AccessDenied.AccessTokenPermissionDenied"}), "缺少企业内机器人发送消息权限",
             False, False, "Forbidden.AccessDenied.AccessTokenPermissionDenied", ""),
            (200, None, (403, {"code": "Forbidden.AccessDenied.QpsLimitForApi"}), "限流", True, True,
             "Forbidden.AccessDenied.QpsLimitForApi", ""),
            (200, None, (400, {"code": "system.error"}), "暂时失败", True, False, "system.error", ""),
        )
        for index, (status, token_result, card_result, message, temporary, limited, code, request_id) in enumerate(cases):
            with self.subTest(token_status=status, card_result=card_result):
                target = self.dingtalk()
                target = replace(target, dingtalk=replace(target.dingtalk, app_key=f"{target.dingtalk.app_key}-{index}"))

                def receive(request):
                    if str(request.url) == DINGTALK_TOKEN_URL:
                        data = {"accessToken": "mocked-app-token", "expireIn": 7200} if token_result is None else token_result
                        return httpx.Response(status, json=data)
                    self.assertIsNotNone(card_result)
                    return httpx.Response(card_result[0], json=card_result[1], headers={"Retry-After": "31"})

                with httpx.Client(transport=httpx.MockTransport(receive)) as client:
                    result = post_notification(client, target, self.release, self.now, delivery_id=51)
                self.assertIn(message, result.error)
                self.assertNotIn(secret, result.error)
                self.assertEqual((result.temporary, result.rate_limited), (temporary, limited))
                self.assertEqual((result.upstream_code, result.upstream_request_id), (code, request_id))
                if limited:
                    self.assertEqual(result.retry_after, "31")

    def test_bark_v2_request_uses_options_and_prefers_short_ai_preview(self):
        target = self.bark()
        posted = []

        def receive(request):
            self.assertEqual((request.method, str(request.url)), ("POST", "https://bark.example/subpath/push"))
            posted.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 200, "message": "success"})

        with httpx.Client(transport=httpx.MockTransport(receive)) as client:
            payload = {**self.release, "release_summary": {"text": "更新说明" * 500}}
            result = post_notification(client, target, payload, self.now)
            post_notification(client, target, {**self.release, "release_summary": {}}, self.now)
            post_notification(client, target, {"event_type": "test", "new_value": "garbage"}, self.now)
            post_notification(client, target, {
                "event_type": UpdateEvent.Type.SOURCE_FAILED, "task_name": "Bitcoin Core", "new_value": "ignored",
                "details_url": "javascript:invalid", "details": {"error": "upstream unreachable"},
            }, self.now)

        self.assertEqual((result.error, result.upstream_code), ("", "200"))
        body, fallback, test, failure = posted
        self.assertEqual({key: val for key, val in body.items() if key != "body"}, {
            "device_key": "device-key-fixture", "title": "Bitcoin Core · v30.0", "level": "critical",
            "sound": "minuet", "group": "Node releases", "icon": "https://icons.example/bark.png",
            "url": self.release["details_url"],
        })
        self.assertIn("变化：v29.0 → v30.0\nAI 摘要\n更新说明", body["body"])
        self.assertNotIn("Original excerpt", body["body"])
        self.assertTrue(body["body"].endswith("…"))
        self.assertLessEqual(len(body["body"].encode("utf-8")), BARK_BODY_BYTES)
        self.assertIn("Original excerpt", fallback["body"])
        self.assertEqual((test["title"], test["url"]), ("Release Sentinel · 测试通知", BARK_TEST_URL))
        self.assertEqual(failure["title"], "Bitcoin Core · 运行故障")
        self.assertIn("upstream unreachable", failure["body"])
        self.assertNotIn("url", failure)

    def test_bark_handles_transport_and_business_failures(self):
        cases = (
            (httpx.Response(200, json={"code": 400, "message": "invalid device key device-key-fixture"}),
             "Device Key 无效", False, False, "400"),
            (httpx.Response(403, json={"code": 403, "message": "unauthorized"}), "认证失败", False, False, "403"),
            (httpx.Response(429, json={"code": 429}, headers={"Retry-After": "91"}), "限流", True, True, "429"),
            (httpx.Response(200, json={"code": 429}, headers={"Retry-After": "91"}), "限流", True, True, "429"),
            (httpx.Response(503, json={"code": 200}), "暂时无法", True, False, "200"),
            (httpx.Response(200, json={"code": "200"}), "响应缺少", False, False, ""),
            (httpx.Response(200, text="<!DOCTYPE html>"), "响应缺少", False, False, ""),
            (httpx.Response(503, text="proxy down"), "HTTP 503", True, False, ""),
        )
        target = self.bark()
        for response, reason, temporary, limited, code in cases:
            with self.subTest(status=response.status_code, content=response.content):
                with httpx.Client(transport=httpx.MockTransport(lambda request: response)) as client:
                    result = post_notification(client, target, self.release, self.now)
                self.assertIn(reason, result.error)
                self.assertNotIn(target.bark.device_key, result.error)
                self.assertEqual((result.temporary, result.rate_limited, result.upstream_code), (temporary, limited, code))
                if limited:
                    self.assertEqual(result.retry_after, "91")

        def unreachable(request):
            raise httpx.ConnectError("device-key-fixture", request=request)

        with httpx.Client(transport=httpx.MockTransport(unreachable)) as client:
            result = post_notification(client, target, self.release, self.now)
        self.assertTrue(result.temporary)
        self.assertIn("network:", result.error)
        self.assertNotIn(target.bark.device_key, result.error)
