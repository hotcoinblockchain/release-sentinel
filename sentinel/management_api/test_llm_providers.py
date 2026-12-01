from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from sentinel.monitoring.credentials import decrypt_secret
from sentinel.monitoring.models import MonitorTask
from sentinel.system_settings.models import LLMProvider, ProxyServer

from .authentication import issue_key


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class LLMProviderAPITests(TestCase):
    path = "/api/v1/llm-providers/"
    setup_payload = {
        "name": "Local generator", "alias": "release-summary", "base_url": "http://localhost:9001/v1", "model": "sample",
    }

    def setUp(self):
        self.client = APIClient()
        self.admin = get_user_model().objects.create_superuser("provider-admin")
        self.authorize(self.admin)

    def authorize(self, user):
        _, token = issue_key(name="Provider test key", user=user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def create(self, **fields):
        response = self.client.post(self.path, {**self.setup_payload, **fields}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    @patch("sentinel.system_settings.llm.generate")
    def test_crud_exact_filters_write_only_key_and_reference_protection(self, generate):
        proxy = ProxyServer.objects.create(name="Proxy", alias="relay", host="localhost", port=1234)
        created = self.create(api_key="fixture-api-key", proxy=proxy.alias)
        provider = LLMProvider.objects.get(pk=created["id"])
        self.assertEqual(created["proxy"], proxy.alias)
        self.assertEqual(created["timeout_seconds"], 20)
        self.assertEqual(created["wait_seconds"], 30)
        self.assertNotIn("api_key", created)
        self.assertEqual(decrypt_secret(provider.encrypted_api_key), "fixture-api-key")
        matching = self.client.get(self.path, {"id": provider.pk, "alias": provider.alias, "enabled": "true"})
        self.assertEqual(matching.data["results"], [created])
        self.assertEqual(self.client.get(self.path, {"alias": provider.alias.upper()}).data["results"], [])
        self.assertEqual(self.client.get(self.path, {"enabled": "false"}).data["results"], [])
        self.assertEqual(self.client.get(self.path, {"id": "1.5"}).status_code, 400)
        self.assertEqual(self.client.get(self.path, {"alias": ""}).status_code, 400)

        detail = f"{self.path}{provider.pk}/"
        response = self.client.patch(detail, {"name": "Renamed", "proxy": None}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["proxy"])
        provider.refresh_from_db()
        self.assertEqual(decrypt_secret(provider.encrypted_api_key), "fixture-api-key")
        response = self.client.patch(detail, {"api_key": ""}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        provider.refresh_from_db()
        self.assertEqual(provider.encrypted_api_key, "")
        self.assertEqual(self.client.get(detail).data, response.data)

        task = MonitorTask.objects.create(name="Repository", release_summary_provider=provider)
        self.assertEqual(self.client.delete(detail).status_code, 409)
        task.release_summary_provider = None
        task.save(update_fields=("release_summary_provider",))
        self.assertEqual(self.client.delete(detail).status_code, 204)
        self.assertEqual(self.client.get(detail).status_code, 404)
        generate.assert_not_called()

    def test_validation_and_permissions(self):
        body = {
            **self.setup_payload, "base_url": "https://user:pass@example.test/v1", "wait_seconds": 301,
            "max_input_chars": 255, "max_output_tokens": 0, "timeout_seconds": True,
        }
        response = self.client.post(self.path, body, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("timeout_seconds", response.data)
        response = self.client.post(self.path, {**body, "timeout_seconds": 1}, format="json")
        self.assertEqual(response.status_code, 400)
        for name in ("base_url", "wait_seconds", "max_input_chars", "max_output_tokens"):
            self.assertIn(name, response.data)
        response = self.client.post(self.path, {**self.setup_payload, "proxy": "missing"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("proxy", response.data)

        created = self.create()
        test_path = f"{self.path}{created['id']}/test/"
        user = get_user_model().objects.create_user("provider-viewer")
        self.authorize(user)
        self.assertEqual(self.client.get(self.path).status_code, 403)
        user.user_permissions.add(Permission.objects.get(codename="view_llmprovider"))
        self.assertEqual(self.client.get(self.path).status_code, 200)
        self.assertEqual(self.client.post(self.path, self.setup_payload, format="json").status_code, 403)
        self.assertEqual(self.client.post(test_path).status_code, 403)

    def test_explicit_model_test_can_call_disabled_provider_and_distinguishes_authentication(self):
        created = self.create(enabled=False)
        test_path = f"{self.path}{created['id']}/test/"
        self.client.credentials()
        self.assertEqual(self.client.post(test_path).status_code, 401)
        self.authorize(self.admin)

        client = httpx.AsyncClient
        for status, payload, code in (
            (200, {"choices": [{"message": {"content": "示例响应"}}], "model": "actual"}, 200),
            (401, {"detail": "sensitive fixture"}, 502),
        ):
            with self.subTest(status=status):
                def handle(_request):
                    return httpx.Response(status, json=payload)

                with patch("sentinel.system_settings.llm.httpx.AsyncClient", side_effect=lambda **options: client(
                    transport=httpx.MockTransport(handle), **options,
                )) as constructor:
                    response = self.client.post(test_path)
                self.assertEqual(response.status_code, code)
                self.assertEqual(response.data["ok"], code == 200)
                self.assertIsInstance(response.data["elapsed_ms"], int)
                if code == 200:
                    self.assertEqual(response.data["text"], "示例响应")
                    self.assertEqual(response.data["model"], "actual")
                else:
                    self.assertEqual(response.data["category"], "authorization")
                    self.assertNotIn("sensitive fixture", response.data["message"])
                constructor.assert_called_once()
