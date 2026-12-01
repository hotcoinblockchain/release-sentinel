import asyncio
import json
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from sentinel.monitoring.credentials import decrypt_secret, encrypt_secret

from .llm import Completion, LLMError, generate, snapshot_provider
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

    def test_model_rejections_and_invalid_responses_are_single_safe_attempts(self):
        for status, payload, category in (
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
                    return httpx.Response(status, json=payload, headers={"Location": "http://other.local"})

                with self.assertRaises(LLMError) as raised:
                    self.send(handle)
                self.assertEqual(raised.exception.category, category)
                self.assertNotIn("never surface", str(raised.exception))
                self.assertEqual(len(calls), 1)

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
            "api_key": "probe-secret", "timeout_seconds": 20, "wait_seconds": 30, "max_input_chars": 20000,
            "max_output_tokens": 800,
        }
        response = self.client.post(add, fields)
        self.assertRedirects(response, listing)
        provider = LLMProvider.objects.get()
        self.assertFalse(provider.enabled)
        self.assertEqual(decrypt_secret(provider.encrypted_api_key), "probe-secret")
        self.assertNotIn("probe-secret", provider.encrypted_api_key)
        edit = reverse("admin:system_settings_llmprovider_change", args=[provider.pk])
        self.assertContains(self.client.get(edit), 'value="probe-secret"')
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
