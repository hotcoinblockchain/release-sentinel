from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from sentinel.monitoring.credentials import encrypt_secret
from sentinel.monitoring.models import ReleaseSummary, UpdateEvent

from .llm import LLMError, ModelList
from .models import LLMProvider, ProxyServer


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class ModelDiscoveryAdminTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("discovery-admin")
        self.client.force_login(self.admin)
        self.add = reverse("admin:system_settings_llmprovider_add")
        self.discover = reverse("admin:system_settings_llmprovider_discover_models")

    def make_provider(self):
        return LLMProvider.objects.create(
            name="Fixture", alias="fixture", base_url="https://fixture.example/gateway/v1", model="manual-saved",
            encrypted_api_key=encrypt_secret("fixture-key"),
        )

    @patch("sentinel.system_settings.llm_discovery.get_model_list", return_value=ModelList(("model-a", "model-b"), 12))
    def test_unsaved_form_discovers_with_connections_only_and_get_only_renders(self, upstream):
        proxy = ProxyServer.objects.create(name="Local relay", alias="fixture-proxy", host="127.0.0.1", port=8080)
        response = self.client.get(self.add)
        self.assertContains(response, f'data-url="{self.discover}"')
        self.assertContains(response, "release_sentinel/llm-model-discovery.js")
        labels = [response.content.index(f'for="id_{name}"'.encode()) for name in ("base_url", "api_key", "proxy", "model")]
        self.assertEqual(labels, sorted(labels))
        upstream.assert_not_called()

        response = self.client.post(self.discover, {
            "base_url": "https://fixture.example/gateway/v1/", "api_key": "", "proxy": proxy.pk, "timeout_seconds": "12",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "models": [{"id": "model-a"}, {"id": "model-b"}], "elapsed_ms": 12})
        self.assertEqual(upstream.call_args.args, ("https://fixture.example/gateway/v1/",))
        received = upstream.call_args.kwargs
        self.assertEqual((received["api_key"], received["proxy"].host, received["timeout_seconds"]), ("", "127.0.0.1", 12))
        self.assertFalse(LLMProvider.objects.exists())
        self.assertFalse(ReleaseSummary.objects.exists())
        self.assertFalse(UpdateEvent.objects.exists())
        invalid = self.client.post(self.discover, {"base_url": "invalid", "timeout_seconds": "bad"})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(set(invalid.json()["errors"]), {"base_url", "timeout_seconds"})
        self.assertEqual(upstream.call_count, 1)

    @patch("sentinel.system_settings.llm_discovery.get_model_list")
    def test_edit_keeps_saved_and_manual_models_after_empty_or_failed_discovery(self, upstream):
        provider = self.make_provider()
        edit = reverse("admin:system_settings_llmprovider_change", args=[provider.pk])
        discover = reverse("admin:system_settings_llmprovider_models", args=[provider.pk])
        page = self.client.get(edit)
        self.assertContains(page, f'data-url="{discover}"')
        self.assertContains(page, 'value="manual-saved"')
        upstream.assert_not_called()

        upstream.return_value = ModelList((), 5)
        empty = self.client.post(discover)
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()["models"], [])
        self.assertEqual(upstream.call_args.kwargs["api_key"], "fixture-key")

        upstream.side_effect = LLMError("authorization", "模型服务认证失败（HTTP 401）。")
        failed = self.client.post(discover, {"api_key": "", "proxy": ""})
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.json()["category"], "authorization")
        self.assertNotContains(failed, "fixture-key", status_code=502)
        self.assertEqual(upstream.call_args.kwargs["api_key"], "")
        provider.refresh_from_db()
        self.assertEqual(provider.model, "manual-saved")

        saved = self.client.post(edit, {
            "name": provider.name, "alias": provider.alias, "base_url": provider.base_url,
            "api_key": "fixture-key", "model": "another-model-outside-list", "enabled": "on", "proxy": "",
            "timeout_seconds": 20, "wait_seconds": 30, "max_input_chars": 20000, "max_output_tokens": 800,
            "output_token_parameter": "max_tokens",
        })
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(LLMProvider.objects.get(pk=provider.pk).model, "another-model-outside-list")
        self.assertEqual(upstream.call_count, 2)

    @patch("sentinel.system_settings.llm_discovery.get_model_list", return_value=ModelList(("fixture",), 1))
    def test_discovery_uses_admin_permissions_and_csrf(self, upstream):
        provider = self.make_provider()
        edit = reverse("admin:system_settings_llmprovider_change", args=[provider.pk])
        discover_edit = reverse("admin:system_settings_llmprovider_models", args=[provider.pk])
        fixture = get_user_model().objects.create_user("discovery-permissions", is_staff=True)
        fixture.user_permissions.add(Permission.objects.get(codename="view_llmprovider"))
        verified = Client(enforce_csrf_checks=True)
        verified.force_login(fixture)
        self.assertNotContains(verified.get(edit), "llm-model-discovery.js")
        csrf = verified.cookies["csrftoken"].value
        for endpoint in (self.discover, discover_edit):
            self.assertEqual(verified.post(endpoint, {}, HTTP_X_CSRFTOKEN=csrf).status_code, 403)
        upstream.assert_not_called()

        fixture.user_permissions.add(Permission.objects.get(codename="add_llmprovider"))
        self.assertContains(verified.get(self.add), "llm-model-discovery.js")
        self.assertEqual(verified.get(self.discover).status_code, 405)
        self.assertEqual(verified.post(self.discover, {"base_url": provider.base_url}).status_code, 403)
        self.assertEqual(verified.post(discover_edit, {}, HTTP_X_CSRFTOKEN=csrf).status_code, 403)
        upstream.assert_not_called()

        self.assertEqual(verified.post(self.discover, {"base_url": provider.base_url}, HTTP_X_CSRFTOKEN=csrf).status_code, 200)
        fixture.user_permissions.add(Permission.objects.get(codename="change_llmprovider"))
        self.assertEqual(verified.post(discover_edit, {}, HTTP_X_CSRFTOKEN=csrf).status_code, 200)
        self.assertEqual(upstream.call_count, 2)
