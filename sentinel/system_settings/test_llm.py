import asyncio
import json
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from sentinel.monitoring.credentials import decrypt_secret, encrypt_secret

from .llm import Completion, LLMError, generate, probe_provider, snapshot_provider
from .models import LLMProvider, ProxyServer


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class LLMClientTests(SimpleTestCase):
    def setUp(self):
        self.provider = LLMProvider(name="Local model", alias="local", base_url="http://localhost:9001/v1/", model="sample")

    def send(self, handler, **kwargs):
        client = httpx.AsyncClient
        with patch("sentinel.system_settings.llm.httpx.AsyncClient", side_effect=lambda **options: client(
            transport=httpx.MockTransport(handler), **options,
        )) as constructor:
            return generate(snapshot_provider(self.provider), system_message="指示", user_message="发布内容", **kwargs), constructor

    def test_snapshot_and_request_use_the_selected_model_protocol(self):
        self.provider.encrypted_api_key = encrypt_secret("test-token")
        calls = []

        def handle(request):
            calls.append(request)
            self.assertEqual(str(request.url), "http://localhost:9001/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer test-token")
            self.assertEqual(json.loads(request.content), {
                "model": "sample", "stream": False, "max_tokens": 800,
                "messages": [{"role": "system", "content": "指示"}, {"role": "user", "content": "发布内容"}],
            })
            return httpx.Response(200, json={
                "model": "sample-1", "choices": [{"message": {"content": " 发布摘要 test-token "}}],
            })

        result, client = self.send(handle)
        self.assertEqual((result.text, result.model), ("发布摘要 [已隐藏]", "sample-1"))
        self.assertEqual(len(calls), 1)
        self.assertFalse(client.call_args.kwargs["follow_redirects"])
        self.assertFalse(client.call_args.kwargs["trust_env"])

    def test_completion_token_parameter_applies_to_generation_and_model_test(self):
        self.provider.output_token_parameter = "max_completion_tokens"
        self.provider.max_output_tokens = 900
        payloads = []

        def handle(request):
            payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "发布摘要"}}]})

        self.send(handle)
        client = httpx.AsyncClient
        with patch("sentinel.system_settings.llm.httpx.AsyncClient", side_effect=lambda **options: client(
            transport=httpx.MockTransport(handle), **options,
        )):
            probe_provider(self.provider)

        self.assertEqual(len(payloads), 2)
        for payload in payloads:
            self.assertEqual(payload.get("max_completion_tokens"), 900)
            self.assertNotIn("max_tokens", payload)
            self.assertFalse(payload["stream"])

    def test_generation_rejects_responses_above_512_kib(self):
        def handle(_request):
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "发布摘要"}}],
                "extra": "x" * (512 * 1024),
            })

        with self.assertRaisesMessage(LLMError, "模型响应超出大小限制") as error:
            self.send(handle)
        self.assertEqual(error.exception.category, "invalid_response")

    def test_model_rejections_and_invalid_responses_are_single_safe_attempts(self):
        self.provider.output_token_parameter = "max_completion_tokens"
        for status, payload, category in (
            (400, {}, "http"),
            (401, {"error": "never surface upstream error body"}, "authorization"),
            (429, {}, "rate_limited"),
            (302, {}, "redirect"),
            (200, {"choices": [{"message": {"content": "  "}}]}, "empty_output"),
            (200, {"unknown": "fixture value"}, "invalid_response"),
        ):
            with self.subTest(category=category):
                calls = []

                def handle(request):
                    calls.append(request)
                    self.assertNotIn("Authorization", request.headers)
                    body = json.loads(request.content)
                    self.assertEqual(body["max_completion_tokens"], 800)
                    self.assertNotIn("max_tokens", body)
                    return httpx.Response(status, json=payload, headers={"Location": "http://other.local"})

                with self.assertRaises(LLMError) as raised:
                    self.send(handle)
                self.assertEqual(raised.exception.category, category)
                self.assertNotIn("never surface", str(raised.exception))
                self.assertEqual(len(calls), 1)

    def test_switch_policy_distinguishes_transient_status_and_explicit_backpressure(self):
        for status, headers, allowed in (
            (400, {}, False), (401, {}, False), (404, {}, False), (422, {}, False), (408, {}, True),
            (429, {}, True), (503, {}, True), (503, {"Retry-After": "60"}, False),
        ):
            with self.subTest(status=status, headers=headers), self.assertRaises(LLMError) as error:
                self.send(lambda _: httpx.Response(status, headers=headers))
            self.assertEqual(error.exception.allows_model_switch, allowed)

    def test_total_timeout_and_disabled_proxy_fail_closed(self):
        async def slow(_request):
            await asyncio.sleep(0.1)
            return httpx.Response(200, json={})

        with self.assertRaises(LLMError) as raised:
            self.send(slow, timeout_seconds=0.01)
        self.assertEqual(raised.exception.category, "timeout")

        self.provider.proxy = ProxyServer(id=42, host="proxy.example.test", port=8080, enabled=False)
        with self.assertRaisesMessage(LLMError, "代理不存在或已停用"):
            snapshot_provider(self.provider)
        self.provider.proxy.enabled = True
        self.assertEqual(snapshot_provider(self.provider).proxy.host, "proxy.example.test")


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class LLMProviderAdminTests(TestCase):
    @patch("sentinel.system_settings.admin.probe_provider", return_value=Completion("测试文本", "local:actual", 12))
    def test_edit_round_trip_and_explicit_test_of_disabled_provider(self, probe):
        user = get_user_model().objects.create_superuser("llm-admin")
        self.client.force_login(user)
        add = reverse("admin:system_settings_llmprovider_add")
        listing = reverse("admin:system_settings_llmprovider_changelist")
        fields = {
            "name": "Local model", "alias": "local", "base_url": "http://localhost:8080/v1", "model": "local",
            "fallback_model": "local:free",
            "api_key": "probe-secret", "timeout_seconds": 20, "wait_seconds": 30, "max_input_chars": 20000,
            "max_output_tokens": 800, "output_token_parameter": "max_completion_tokens",
        }
        response = self.client.post(add, fields)
        self.assertRedirects(response, listing)
        provider = LLMProvider.objects.get()
        self.assertFalse(provider.enabled)
        self.assertEqual(provider.output_token_parameter, "max_completion_tokens")
        self.assertEqual(decrypt_secret(provider.encrypted_api_key), "probe-secret")
        self.assertNotIn("probe-secret", provider.encrypted_api_key)
        edit = reverse("admin:system_settings_llmprovider_change", args=[provider.pk])
        page = self.client.get(edit)
        self.assertContains(page, 'value="probe-secret"')
        self.assertContains(page, 'value="local:free"')
        self.assertEqual(provider.fallback_model, "local:free")
        self.assertContains(page, "输出上限参数")
        self.assertContains(page, 'value="max_completion_tokens" selected')
        self.assertContains(self.client.get(listing), 'data-bulk-action="test_model"')
        probe.assert_not_called()

        response = self.client.post(listing, {
            "action": "test_model", "_selected_action": [provider.pk], "index": 0,
        }, follow=True)
        self.assertContains(response, "测试文本")
        self.assertContains(response, "12 ms")
        probe.assert_called_once_with(provider)

        viewer = get_user_model().objects.create_user("llm-viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_llmprovider"))
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(edit), "probe-secret")
        self.assertNotContains(self.client.get(listing), 'data-bulk-action="test_model"')


class LLMOutputParameterMigrationTests(TransactionTestCase):
    def test_legacy_provider_uses_max_tokens_with_its_existing_budget(self):
        before = [("system_settings", "0004_llm_provider")]
        executor = MigrationExecutor(connection)
        current = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(current))
        executor.migrate(before)
        old_provider = executor.loader.project_state(before).apps.get_model("system_settings", "LLMProvider")
        record = old_provider.objects.create(
            name="Legacy model", alias="legacy", base_url="http://localhost:9001/v1", model="sample",
            max_output_tokens=937,
        )

        MigrationExecutor(connection).migrate(current)

        config = snapshot_provider(LLMProvider.objects.get(pk=record.pk))
        self.assertEqual((config.output_token_parameter, config.max_output_tokens), ("max_tokens", 937))
        self.assertEqual(config.fallback_model, "")
