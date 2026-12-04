from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, override_settings

from sentinel.monitoring.credentials import encrypt_secret

from .llm import MAX_MODEL_LIST_BYTES, MAX_REPLY_BYTES, LLMError
from .llm_discovery import discover_provider_models
from .models import LLMProvider, ProxyServer


def intercepted_client(handler):
    client = httpx.AsyncClient

    def constructor(**options):
        # The transport fixture receives all requests, including calls configured to use a proxy.
        options.pop("proxy", None)
        return client(transport=httpx.MockTransport(handler), **options)

    return patch("sentinel.system_settings.llm.httpx.AsyncClient", side_effect=constructor)


class ModelDiscoveryTransportTests(SimpleTestCase):
    def test_get_uses_the_configured_path_without_a_body_or_default_auth(self):
        requests = []

        def handler(request):
            requests.append(request)
            self.assertEqual(request.method, "GET")
            self.assertFalse(request.content)
            self.assertNotIn("Authorization", request.headers)
            entries = [
                {"id": "vendor:latest"}, {"id": "Model-A"}, {"id": "model-z"}, {"id": "Model-A"},
                {"id": ""}, {"id": None}, {"id": 42}, {"id": "x" * 201}, {"id": " model-b "},
            ]
            return httpx.Response(200, json={"data": entries})

        with intercepted_client(handler) as transport:
            for base, expected in (
                ("https://models.example/v1", "/v1/models"),
                ("https://models.example/gateway/v1/", "/gateway/v1/models"),
                ("https://models.example/gateway/v1/chat/completions", "/gateway/v1/models"),
            ):
                with self.subTest(base=base):
                    result = discover_provider_models({"base_url": base})
                    self.assertEqual(requests[-1].url.path, expected)
                    self.assertEqual(result.models, ("Model-A", "model-z", "vendor:latest"))
            self.assertFalse(transport.call_args.kwargs["follow_redirects"])
            self.assertFalse(transport.call_args.kwargs["trust_env"])
            self.assertEqual(transport.call_args.kwargs["timeout"], 45)
        self.assertEqual(len(requests), 3)

    def test_discovers_large_catalog_with_model_metadata(self):
        model_ids = tuple(f"vendor/model-{index:03d}" for index in range(437))
        response = httpx.Response(200, json={
            "data": [{"id": model_id, "description": "x" * 1900} for model_id in model_ids],
        })
        self.assertGreater(len(response.content), MAX_REPLY_BYTES)
        with intercepted_client(lambda _: response):
            self.assertEqual(discover_provider_models({"base_url": "https://models.example/v1"}).models, model_ids)

    def test_catalog_limit_accepts_the_boundary_and_rejects_one_extra_byte(self):
        prefix, suffix = b'{"data":[{"id":"sample","description":"', b'"}]}'
        body = prefix + b"x" * (MAX_MODEL_LIST_BYTES - len(prefix) - len(suffix)) + suffix
        payload = {"base_url": "https://models.example/v1"}
        with intercepted_client(lambda _: httpx.Response(200, content=body)):
            self.assertEqual(discover_provider_models(payload).models, ("sample",))
        with intercepted_client(lambda _: httpx.Response(200, content=body + b" ")):
            with self.assertRaisesMessage(LLMError, "模型响应超出大小限制") as error:
                discover_provider_models(payload)
        self.assertEqual(error.exception.category, "invalid_response")

    def test_distinguishes_empty_invalid_and_rejected_lists_without_exposing_bodies(self):
        payload = {"base_url": "https://models.example/v1", "api_key": "very-secret-token"}
        cases = (
            (httpx.Response(401, text="upstream private error"), "authorization"),
            (httpx.Response(200, json={"data": "upstream private error"}), "invalid_response"),
        )
        with intercepted_client(lambda _: httpx.Response(200, json={"data": []})):
            self.assertEqual(discover_provider_models(payload).models, ())
        for response, category in cases:
            with self.subTest(category=category), intercepted_client(lambda _: response), self.assertRaises(LLMError) as error:
                discover_provider_models(payload)
            self.assertEqual(error.exception.category, category)
            self.assertNotIn("upstream private error", str(error.exception))
            self.assertNotIn(payload["api_key"], str(error.exception))

    def test_invalid_connection_fields_are_rejected_before_requesting(self):
        with intercepted_client(lambda _: self.fail("Invalid inputs must never reach the upstream service")) as transport:
            with self.assertRaises(ValidationError) as error:
                discover_provider_models({
                    "base_url": "file:///tmp/fake", "api_key": "one two", "timeout_seconds": True,
                    "proxy": 29, "model": "not-needed",
                })
            self.assertEqual(set(error.exception.message_dict), {"base_url", "api_key", "timeout_seconds", "proxy", "model"})
            transport.assert_not_called()


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class ModelDiscoveryProviderTests(TestCase):
    def test_saved_credentials_proxy_and_timeout_can_be_overridden_without_writing(self):
        proxy = ProxyServer.objects.create(
            alias="edge", name="Edge", scheme="socks5", host="proxy.example", port=1080,
            auth="password", username="test-user", encrypted_password=encrypt_secret("private-proxy-password"),
        )
        provider = LLMProvider.objects.create(
            name="Saved", alias="saved", base_url="https://models.example/v1", model="old-model",
            encrypted_api_key=encrypt_secret("private-api-key"), proxy=proxy, timeout_seconds=37,
        )
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"data": [
                {"id": "vendor-only"}, {"id": "echo-private-api-key"}, {"id": "echo-private-proxy-password"},
            ]})

        with intercepted_client(handler) as transport:
            result = discover_provider_models({}, provider=provider)
            self.assertEqual(requests[-1].headers["Authorization"], "Bearer private-api-key")
            self.assertEqual(transport.call_args.kwargs["proxy"].url.scheme, "socks5h")
            self.assertEqual(transport.call_args.kwargs["proxy"].auth, ("test-user", "private-proxy-password"))
            self.assertEqual(transport.call_args.kwargs["timeout"], 37)
            self.assertEqual(result.models, ("vendor-only",))

            discover_provider_models({"api_key": "", "proxy": None, "timeout_seconds": 5}, provider=provider)
            self.assertNotIn("Authorization", requests[-1].headers)
            self.assertNotIn("proxy", transport.call_args.kwargs)
            self.assertEqual(transport.call_args.kwargs["timeout"], 5)

            discover_provider_models({"base_url": "https://another.example/gateway", "proxy": "edge"})
            self.assertEqual(requests[-1].url.path, "/gateway/models")
            self.assertIn("proxy", transport.call_args.kwargs)

        self.assertEqual(LLMProvider.objects.count(), 1)
        stored = LLMProvider.objects.get(pk=provider.pk)
        self.assertEqual(stored.encrypted_api_key, provider.encrypted_api_key)
        self.assertEqual((stored.proxy_id, stored.timeout_seconds, stored.model), (proxy.pk, 37, "old-model"))

    def test_disabled_saved_proxy_never_falls_back_to_a_direct_request(self):
        proxy = ProxyServer.objects.create(alias="retired", name="Retired", host="proxy.example", port=1080, enabled=False)
        provider = LLMProvider(base_url="https://models.example/v1", proxy=proxy)
        with intercepted_client(lambda _: self.fail("A disabled proxy must never be bypassed")) as transport:
            with self.assertRaises(LLMError) as error:
                discover_provider_models({}, provider=provider)
            self.assertEqual(error.exception.category, "configuration")
            with self.assertRaises(ValidationError) as error:
                discover_provider_models({"base_url": provider.base_url, "proxy": proxy.alias})
            self.assertIn("proxy", error.exception.message_dict)
            transport.assert_not_called()
