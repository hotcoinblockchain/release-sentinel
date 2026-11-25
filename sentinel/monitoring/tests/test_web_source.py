import asyncio
import gzip
from types import SimpleNamespace

import httpx
from django.test import TestCase, override_settings

from ..models import RequestCache
from ..source_errors import SourceError
from ..web_source import WebSourceClient


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks, delay=0):
        self.chunks = chunks
        self.delay = delay

    async def __aiter__(self):
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield chunk


class WebSourceTests(TestCase):
    def setUp(self):
        self.task = SimpleNamespace(source="web", web_url="http://static.example.test/index")
        self.detection = SimpleNamespace(rules={"pattern": r"Version (?P<version>[0-9.]+)", "strategy": "single"})

    def make_client(self, *responses):
        responses = iter(responses)
        requests = []

        async def handle(request):
            requests.append(request)
            response = next(responses, None)
            if response is None:
                self.fail(f"Unexpected web request {request.url}")
            return response

        return WebSourceClient(transport=httpx.MockTransport(handle)), requests

    def test_persistent_rules_key_cache_and_parse_failure(self):
        client, requests = self.make_client(httpx.Response(200, text="Version 1.9", headers={"ETag": '"old"'}))
        first = client.scan(self.task, self.detection)
        self.assertEqual(first["versions"][0]["version"], "1.9")
        self.assertNotIn("If-None-Match", requests[0].headers)

        client, requests = self.make_client(
            httpx.Response(304),
            httpx.Response(200, text="Login page", headers={"ETag": '"not-a-version"'}),
            httpx.Response(200, text="Version 1.10", headers={"ETag": '"new"'}),
        )
        self.assertEqual(client.scan(self.task, self.detection), first)
        with self.assertRaises(SourceError) as error:
            client.scan(self.task, self.detection)
        self.assertEqual(error.exception.category, "parse")
        self.assertTrue(error.exception.preview["request_ok"])
        self.assertEqual(error.exception.preview["matches"], 0)
        self.assertEqual(RequestCache.objects.get().etag, '"old"')
        self.assertEqual(client.scan(self.task, self.detection)["versions"][0]["version"], "1.10")
        self.assertEqual([request.headers.get("If-None-Match") for request in requests], ['"old"'] * 3)

        self.detection.rules["pattern"] = r"New (?P<version>[0-9.]+)"
        client, requests = self.make_client(
            httpx.Response(304),
            httpx.Response(200, text="New 2.0", headers={"ETag": '"new-rule"'}),
        )
        self.assertEqual(client.scan(self.task, self.detection)["versions"][0]["version"], "2.0")
        self.assertEqual(RequestCache.objects.count(), 2)
        self.assertTrue(all("If-None-Match" not in request.headers for request in requests))

    def test_corrupt_cache_304_retries_unconditionally_and_preview_never_caches(self):
        modified = "Wed, 25 Nov 2026 08:00:00 GMT"
        client, _ = self.make_client(httpx.Response(200, text="Version 1", headers={"Last-Modified": modified}))
        client.scan(self.task, self.detection)
        before = RequestCache.objects.get()
        RequestCache.objects.update(payload={"final_url": self.task.web_url})
        client, requests = self.make_client(
            httpx.Response(304),
            httpx.Response(200, text="Version 2", headers={"ETag": '"from-second"'}),
            httpx.Response(200, text="Version 3", headers={"ETag": '"preview"'}),
            httpx.Response(304),
        )
        self.assertEqual(client.scan(self.task, self.detection)["versions"][0]["version"], "2")
        self.assertEqual(requests[0].headers["If-Modified-Since"], modified)
        self.assertNotIn("If-Modified-Since", requests[1].headers)
        self.assertEqual(client.preview(self.task, self.detection)["versions"][0]["version"], "3")
        self.assertNotIn("If-None-Match", requests[2].headers)
        self.assertEqual(RequestCache.objects.get(pk=before.pk).etag, '"from-second"')
        with self.assertRaises(SourceError) as error:
            client.preview(self.task, self.detection)
        self.assertEqual(error.exception.category, "cache")

    def test_redirect_final_url_scopes_validator_and_resolves_link_without_cookies(self):
        self.detection.rules["pattern"] = r'Version (?P<version>[0-9.]+) "(?P<url>[^"]+)"'
        client, requests = self.make_client(
            httpx.Response(302, headers={"Location": "/old/index", "Set-Cookie": "site-cookie=set; Path=/"}),
            httpx.Response(
                200, content='Version 1 "install-café.zip?arch=x64"'.encode("latin-1"),
                headers={"ETag": '"first"', "Content-Type": "text/plain; charset=iso-8859-1"},
            ),
            httpx.Response(302, headers={"Location": "/new/index"}),
            httpx.Response(200, text='Version 2 "install.zip?arch=x64"', headers={"ETag": '"second"'}),
            httpx.Response(302, headers={"Location": "/new/index"}),
            httpx.Response(304),
        )
        initial = client.scan(self.task, self.detection)
        self.assertEqual(initial["final_url"], "http://static.example.test/old/index")
        self.assertEqual(initial["versions"][0]["links"], ["http://static.example.test/old/install-caf%C3%A9.zip?arch=x64"])
        changed = client.scan(self.task, self.detection)
        self.assertEqual(changed["final_url"], "http://static.example.test/new/index")
        self.assertEqual(changed["versions"][0]["links"], ["http://static.example.test/new/install.zip?arch=x64"])
        self.assertEqual(client.scan(self.task, self.detection), changed)
        self.assertEqual([request.headers.get("If-None-Match") for request in requests], [None] * 5 + ['"second"'])
        self.assertTrue(all("Cookie" not in request.headers for request in requests))

    @override_settings(WEB_MAX_BYTES=64)
    def test_streamed_gzip_expansion_and_truncation_preserve_cache(self):
        encoded = gzip.compress(b"Version 5")
        too_large = gzip.compress(b"Version 6" + b" " * 2000)
        client, _ = self.make_client(
            httpx.Response(200, stream=Chunks([encoded[:8], encoded[8:]]), headers={
                "Content-Encoding": "gzip", "ETag": '"kept"',
            }),
            httpx.Response(200, stream=Chunks([too_large]), headers={"Content-Encoding": "gzip", "ETag": '"large"'}),
            httpx.Response(200, stream=Chunks([encoded[:-2]]), headers={"Content-Encoding": "gzip", "ETag": '"short"'}),
        )
        self.assertEqual(client.scan(self.task, self.detection)["versions"][0]["version"], "5")
        for category in ("limit", "parse"):
            with self.subTest(category=category), self.assertRaises(SourceError) as error:
                client.scan(self.task, self.detection)
            self.assertEqual(error.exception.category, category)
            self.assertTrue(error.exception.preview["request_ok"])
            self.assertEqual(RequestCache.objects.get().etag, '"kept"')

    def test_total_deadline_aborts_slow_body_and_preserves_cache(self):
        client, requests = self.make_client(
            httpx.Response(200, text="Version 1", headers={"ETag": '"valid"'}),
            httpx.Response(200, stream=Chunks([b"Ver", b"sion", b" 9"], delay=0.06), headers={"ETag": '"slow"'}),
        )
        client.scan(self.task, self.detection)
        with override_settings(WEB_TOTAL_TIMEOUT=0.1, WEB_TIMEOUT=0.3), self.assertRaises(SourceError) as error:
            client.scan(self.task, self.detection)
        self.assertEqual(requests[1].extensions["timeout"]["read"], 0.3)
        self.assertEqual(error.exception.category, "timeout")
        self.assertTrue(error.exception.preview["request_ok"])
        self.assertEqual(RequestCache.objects.get().etag, '"valid"')

    @override_settings(WEB_MAX_REDIRECTS=1)
    def test_redirect_limit_and_invalid_target(self):
        client, requests = self.make_client(
            httpx.Response(302, headers={"Location": "/other"}),
            httpx.Response(302, headers={"Location": "/end"}),
            httpx.Response(302, headers={"Location": "file:///not-a-web-url"}),
        )
        with self.assertRaises(SourceError) as error:
            client.preview(self.task, self.detection)
        self.assertEqual(error.exception.category, "limit")
        self.assertEqual(error.exception.preview, {"request_ok": False, "final_url": "http://static.example.test/other"})
        with self.assertRaises(SourceError):
            client.preview(self.task, self.detection)
        self.assertEqual(len(requests), 3)
        self.assertFalse(RequestCache.objects.exists())
