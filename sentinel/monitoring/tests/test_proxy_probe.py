from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from django.test import SimpleTestCase, override_settings

from sentinel.system_settings.models import ProxyServer

from ..credentials import encrypt_secret
from ..proxy_probe import PROBE_URL, probe_proxy
from ..source_errors import SourceError


class UnreadBody(httpx.SyncByteStream):
    def __iter__(self):
        raise AssertionError("Probe consumed the response body")


class ProxyProbeTests(SimpleTestCase):
    def setUp(self):
        self.record = ProxyServer(host="localhost", port=8080, enabled=False)

    def mock_client(self, response=None, *, failure=None):
        client = httpx.Client
        self.requests = []

        def send(request):
            self.requests.append(request)
            if failure is not None:
                raise failure
            return response

        def create(**options):
            # Retain the options for assertions and keep the HTTP transport local.
            return client(transport=httpx.MockTransport(send), **{
                name: value for name, value in options.items() if name != "proxy"
            })

        return patch("sentinel.monitoring.proxy_probe.httpx.Client", side_effect=create)

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    def test_explicit_probe_checks_disabled_record_through_selected_protocol(self):
        self.record.auth = ProxyServer.Auth.PASSWORD
        self.record.username = "fixture-user"
        self.record.encrypted_password = encrypt_secret("fixture-password")

        for selected, actual in (("http", "http"), ("https", "https"), ("socks5", "socks5h")):
            self.record.scheme = selected
            with self.subTest(scheme=selected), self.mock_client(httpx.Response(204, stream=UnreadBody())) as constructor:
                with patch("sentinel.monitoring.proxy_probe.perf_counter", side_effect=(8.0, 8.125)):
                    self.assertEqual(probe_proxy(self.record), 125)

                constructor.assert_called_once()
                options = constructor.call_args.kwargs
                self.assertFalse(options["trust_env"])
                self.assertFalse(options["follow_redirects"])
                self.assertEqual(str(options["proxy"].url), f"{actual}://localhost:8080")
                self.assertEqual(options["proxy"].auth, ("fixture-user", "fixture-password"))
                self.assertEqual(len(self.requests), 1)
                request = self.requests[0]
                self.assertEqual((request.method, str(request.url)), ("GET", PROBE_URL))
                self.assertEqual(request.extensions["timeout"], {
                    "connect": 5.0, "read": 5.0, "write": 5.0, "pool": 5.0,
                })

    def test_non_204_is_an_error_and_does_not_follow_redirects_or_read_body(self):
        for status, category in ((200, "http"), (302, "redirect"), (407, "proxy"), (500, "http")):
            response = httpx.Response(status, headers={"Location": "https://secret.invalid/"}, stream=UnreadBody())
            with self.subTest(status=status), self.mock_client(response) as constructor:
                with self.assertRaises(SourceError) as error:
                    probe_proxy(self.record)
                self.assertEqual(error.exception.category, category)
                self.assertIn(str(status), str(error.exception))
                self.assertNotIn("secret.invalid", str(error.exception))
                self.assertEqual(len(self.requests), 1)
                constructor.assert_called_once()

    def test_transport_errors_are_sanitized_without_fallback(self):
        for error_type, category in (
            (httpx.ConnectTimeout, "timeout"), (httpx.ProxyError, "proxy"), (httpx.ConnectError, "network"),
        ):
            with self.subTest(category=category), self.mock_client(failure=error_type("raw fixture secret")) as constructor:
                with self.assertRaises(SourceError) as error:
                    probe_proxy(self.record)
                self.assertEqual(error.exception.category, category)
                self.assertNotIn("raw fixture secret", str(error.exception))
                self.assertEqual(len(self.requests), 1)
                constructor.assert_called_once()

    def test_missing_socks_dependency_is_a_configuration_error(self):
        self.record.scheme = "socks5"
        with patch("sentinel.monitoring.proxy_probe.httpx.Client", side_effect=ImportError("raw fixture secret")):
            with self.assertRaises(SourceError) as error:
                probe_proxy(self.record)
        self.assertEqual(error.exception.category, "configuration")
        self.assertIn("SOCKS5", str(error.exception))
        self.assertNotIn("raw fixture secret", str(error.exception))

    def test_invalid_proxy_is_rejected_before_network(self):
        self.record.host = "http://localhost"
        with patch("sentinel.monitoring.proxy_probe.httpx.Client") as constructor:
            with self.assertRaises(SourceError) as error:
                probe_proxy(self.record)
        self.assertEqual(error.exception.category, "configuration")
        constructor.assert_not_called()
