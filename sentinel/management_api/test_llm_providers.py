from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from sentinel.monitoring.credentials import decrypt_secret
from sentinel.monitoring.models import Delivery, MonitorTask, ReleaseSummary, UpdateEvent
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

    def discovery_transport(self, handler, connection_options=None):
        client = httpx.AsyncClient

        def connect(**options):
            proxy = options.pop("proxy", None)
            if connection_options is not None:
                connection_options.append((proxy, options.get("timeout")))
            return client(transport=httpx.MockTransport(handler), **options)

        return patch("sentinel.system_settings.llm.httpx.AsyncClient", side_effect=connect)

    @patch("sentinel.system_settings.llm.generate")
    def test_crud_exact_filters_write_only_key_and_reference_protection(self, generate):
        proxy = ProxyServer.objects.create(name="Proxy", alias="relay", host="localhost", port=1234)
        created = self.create(api_key="fixture-api-key", proxy=proxy.alias)
        provider = LLMProvider.objects.get(pk=created["id"])
        self.assertEqual(created["proxy"], proxy.alias)
        self.assertEqual(created["timeout_seconds"], 45)
        self.assertEqual(created["wait_seconds"], 75)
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

    def test_optional_fallback_model_is_preserved_validated_and_clearable(self):
        created = self.create()
        self.assertEqual(created["fallback_model"], "")
        detail = f"{self.path}{created['id']}/"
        for invalid in ("sample", "bad\nmodel", "x" * 201, 42, None):
            response = self.client.patch(detail, {"fallback_model": invalid}, format="json")
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn("fallback_model", response.data)
        updated = self.client.patch(detail, {"fallback_model": "vendor/backup:free"}, format="json")
        self.assertEqual(updated.data["fallback_model"], "vendor/backup:free")
        renamed = self.client.patch(detail, {"name": "Renamed"}, format="json")
        self.assertEqual(renamed.data["fallback_model"], "vendor/backup:free")
        self.assertEqual(self.client.patch(detail, {"model": "vendor/backup:free"}, format="json").status_code, 400)
        cleared = self.client.patch(detail, {"fallback_model": ""}, format="json")
        self.assertEqual(cleared.data["fallback_model"], "")
        schema = self.client.get("/api/v1/openapi.json").json()["components"]["schemas"]
        self.assertEqual(schema["LLMProviderCreate"]["properties"]["fallback_model"]["default"], "")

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

    def test_output_token_parameter_api_round_trip(self):
        created = self.create()
        self.assertEqual(created.get("output_token_parameter"), "max_tokens")
        other = self.create(alias="another-model", output_token_parameter="max_completion_tokens")
        self.assertEqual(other["output_token_parameter"], "max_completion_tokens")
        detail = f"{self.path}{created['id']}/"
        response = self.client.patch(detail, {"output_token_parameter": "max_completion_tokens"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        response = self.client.patch(detail, {"max_output_tokens": 700}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["output_token_parameter"], "max_completion_tokens")
        self.assertEqual(self.client.get(detail).data, response.data)

        invalid = {"output_token_parameter": "max_total_tokens"}
        for response in (
            self.client.post(self.path, {**self.setup_payload, "alias": "invalid-model", **invalid}, format="json"),
            self.client.patch(detail, invalid, format="json"),
        ):
            self.assertEqual(response.status_code, 400)
            self.assertIn("output_token_parameter", response.data)
        self.assertEqual(self.client.get(detail).data["output_token_parameter"], "max_completion_tokens")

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

    def test_discover_models_only_needs_connection_fields_and_writes_no_records(self):
        def models(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(str(request.url), "http://localhost:9001/gateway/v1/models")
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(200, json={"data": [{"id": "a"}, {"id": "a"}, {"id": "b"}]})

        with self.discovery_transport(models) as constructor, patch("sentinel.system_settings.llm.generate") as generate:
            response = self.client.post(
                f"{self.path}discover-models/",
                {"base_url": "http://localhost:9001/gateway/v1/chat/completions"},
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(set(response.data), {"ok", "models", "elapsed_ms"})
        self.assertTrue(response.data["ok"])
        self.assertEqual(response.data["models"], [{"id": "a"}, {"id": "b"}])
        self.assertIsInstance(response.data["elapsed_ms"], int)
        constructor.assert_called_once()
        generate.assert_not_called()
        for model in (LLMProvider, MonitorTask, ReleaseSummary, UpdateEvent, Delivery):
            self.assertFalse(model.objects.exists())

    def test_saved_discovery_uses_connection_and_applies_request_only_overrides(self):
        proxy = ProxyServer.objects.create(name="Proxy", alias="relay", host="localhost", port=4321)
        created = self.create(api_key="model-fixture", proxy=proxy.alias, enabled=False, timeout_seconds=15)
        models_path = f"{self.path}{created['id']}/models/"
        provider = LLMProvider.objects.filter(pk=created["id"])
        original = provider.values().get()
        requested = []
        connection_options = []

        def models(request):
            requested.append((str(request.url), request.headers.get("Authorization")))
            self.assertEqual(request.method, "GET")
            return httpx.Response(200, json={"data": []})

        with self.discovery_transport(models, connection_options):
            saved = self.client.post(models_path)
            overridden = self.client.post(models_path, {
                "base_url": "http://localhost:9002/gateway/v1/", "api_key": "", "proxy": None, "timeout_seconds": 8,
            }, format="json")
            explicit = self.client.post(models_path, {
                "api_key": "override-fixture", "proxy": proxy.alias,
            }, format="json")

        for response in (saved, overridden, explicit):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["models"], [])
        self.assertEqual(requested, [
            ("http://localhost:9001/v1/models", "Bearer model-fixture"),
            ("http://localhost:9002/gateway/v1/models", None),
            ("http://localhost:9001/v1/models", "Bearer override-fixture"),
        ])
        self.assertEqual([timeout for _, timeout in connection_options], [15, 8, 15])
        self.assertEqual(str(connection_options[0][0].url), "http://localhost:4321")
        self.assertIsNone(connection_options[1][0])
        self.assertEqual(str(connection_options[2][0].url), "http://localhost:4321")
        self.assertEqual(provider.values().get(), original)

    def test_discovery_permissions_and_connection_errors_are_distinct(self):
        created = self.create()
        models_path = f"{self.path}{created['id']}/models/"
        discover = f"{self.path}discover-models/"
        connection = {"base_url": "http://localhost:9001/v1"}
        user = get_user_model().objects.create_user("discovery-permissions")
        with self.discovery_transport(lambda _: httpx.Response(200, json={"data": []})) as constructor:
            self.client.credentials()
            for path in (discover, models_path):
                self.assertEqual(self.client.post(path, connection, format="json").status_code, 401)
            self.authorize(user)
            for path in (discover, models_path):
                self.assertEqual(self.client.post(path, connection, format="json").status_code, 403)
            self.authorize(self.admin)
            for body, field in (
                ({}, "base_url"),
                ({**connection, "model": "not-a-connection-field"}, "model"),
                ({**connection, "timeout_seconds": True}, "timeout_seconds"),
                ({**connection, "timeout_seconds": 121}, "timeout_seconds"),
                ({**connection, "proxy": "unavailable"}, "proxy"),
                ({**connection, "api_key": "a\nb"}, "api_key"),
                ({"base_url": "https://user:pass@example.test/v1"}, "base_url"),
                ([], "body"),
            ):
                with self.subTest(field=field, body=body):
                    response = self.client.post(discover, body, format="json")
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertIn(field, response.data)
            self.assertEqual(self.client.post(f"{self.path}12345/models/").status_code, 404)
            constructor.assert_not_called()

            user.user_permissions.add(Permission.objects.get(codename="add_llmprovider"))
            self.authorize(user)
            self.assertEqual(self.client.post(discover, connection, format="json").status_code, 200)
            self.assertEqual(self.client.post(models_path).status_code, 403)
            user.user_permissions.set([Permission.objects.get(codename="change_llmprovider")])
            self.assertEqual(self.client.post(discover, connection, format="json").status_code, 403)
            self.assertEqual(self.client.post(models_path).status_code, 200)

    def test_discovery_sanitizes_upstream_authentication_and_timeout_errors(self):
        discover = f"{self.path}discover-models/"
        connection = {"base_url": "http://localhost:9001/v1", "api_key": "model-fixture"}
        rejected = httpx.Response(401, json={"message": "model-fixture upstream body"})

        def timed_out(request):
            raise httpx.ReadTimeout("internal upstream timeout details", request=request)

        for handler, code, category in ((lambda _: rejected, 502, "authorization"), (timed_out, 504, "timeout")):
            with self.subTest(status=code), self.discovery_transport(handler) as constructor:
                response = self.client.post(discover, connection, format="json")
                self.assertEqual(response.status_code, code, response.data)
                self.assertFalse(response.data["ok"])
                self.assertEqual(response.data["category"], category)
                self.assertIsInstance(response.data["elapsed_ms"], int)
                self.assertNotIn("model-fixture", response.data["message"])
                self.assertNotIn("upstream", response.data["message"])
                constructor.assert_called_once()
