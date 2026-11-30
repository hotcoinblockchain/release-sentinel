from base64 import b64encode
from datetime import timedelta
from types import SimpleNamespace

import httpx
from cryptography.fernet import Fernet
from django.test import TestCase, override_settings
from django.utils import timezone

from ..credentials import encrypt_secret
from ..docker_source import DockerHubClient, MANIFEST_TYPES
from ..models import RequestCache
from ..source_errors import SourceError


REGISTRY_HOST = "registry-1.docker.io"
AUTH_HOST = "auth.docker.io"
REPOSITORY = "library/nginx"
SCOPE = f"repository:{REPOSITORY}:pull"
TAG_PATH = f"/v2/{REPOSITORY}/tags/list"
DIGEST = "sha256:" + "b" * 64


def challenge(*, realm="https://auth.docker.io/token", scope=SCOPE):
    return httpx.Response(401, headers={
        "WWW-Authenticate": f'Bearer realm="{realm}",service="registry.docker.io",scope="{scope}"',
    })


def tags(values, *, next_page=None, etag=None):
    headers = {}
    if next_page is not None:
        headers["Link"] = next_page
    if etag is not None:
        headers["ETag"] = etag
    return httpx.Response(200, json={"name": REPOSITORY, "tags": values}, headers=headers)


class DockerHubSourceTests(TestCase):
    def setUp(self):
        self.task = SimpleNamespace(
            registry_target="nginx", registry_auth="anonymous", registry_username="", registry_token_encrypted="",
        )
        self.detection = SimpleNamespace(rules={"mode": "new"})

    def scan(self, *responses, preview=False):
        responses = list(responses)
        self.requests = []

        def handle(request):
            self.requests.append(request)
            self.assertTrue(responses, f"Unexpected request to {request.url.host}{request.url.path}")
            return responses.pop(0)

        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            result = DockerHubClient(http).scan(self.task, self.detection, preview=preview)
        self.assertFalse(responses)
        return result

    def test_anonymous_challenge_and_full_paginated_tag_filter(self):
        self.detection.rules.update(include="1.*", exclude="*-rc*")
        result = self.scan(
            challenge(), httpx.Response(200, json={"token": "temporary-one"}),
            tags(["latest", "1.0", "1.0-rc.1"], next_page=f'<{TAG_PATH}?n=100&last=1.0-rc.1>; rel="next"'),
            tags(["1.0", "1.1"], next_page=f'<https://{REGISTRY_HOST}{TAG_PATH}?last=1.1&n=100>; rel=next'),
            tags(["1.2", "2.0"]),
        )
        self.assertEqual([item["key"] for item in result["records"]], ["1.0", "1.1", "1.2"])
        self.assertEqual(result["records"][0], {
            "key": "1.0", "value": "1.0", "upstream_at": None,
            "url": "https://hub.docker.com/_/nginx/tags?name=1.0",
        })
        self.assertEqual(result["received"], 6)
        self.assertEqual(result["excluded"], {"name_filter": 3})
        self.assertTrue(result["complete"])
        self.assertFalse(result["cached"])
        self.assertEqual([(request.url.host, request.method) for request in self.requests], [
            (REGISTRY_HOST, "GET"), (AUTH_HOST, "GET"), (REGISTRY_HOST, "GET"),
            (REGISTRY_HOST, "GET"), (REGISTRY_HOST, "GET"),
        ])
        self.assertEqual(dict(self.requests[1].url.params), {"service": "registry.docker.io", "scope": SCOPE})
        self.assertEqual([request.headers.get("Authorization") for request in self.requests], [
            None, None, "Bearer temporary-one", "Bearer temporary-one", "Bearer temporary-one",
        ])

    def test_validated_paginated_304_uses_cached_link_and_accepts_updated_link(self):
        next_page = f'<{TAG_PATH}?n=100&last=1.0>; rel="next"'
        first = self.scan(tags(["1.0"], next_page=next_page, etag='"first"'), tags(["1.1"], etag='"second"'))
        reused = self.scan(httpx.Response(304), httpx.Response(304))
        self.assertEqual(reused["records"], first["records"])
        self.assertTrue(reused["cached"])
        self.assertEqual([request.headers.get("If-None-Match") for request in self.requests], ['"first"', '"second"'])

        changed = self.scan(
            httpx.Response(304, headers={"Link": f'<{TAG_PATH}?last=other>; rel="next"'}),
            tags(["1.2"]),
        )
        self.assertEqual([item["key"] for item in changed["records"]], ["1.0", "1.2"])
        self.assertEqual(self.requests[-1].url.params.get("last"), "other")

    def test_corrupt_304_has_one_unconditional_retry_and_preview_does_not_write(self):
        self.scan(tags(["1.0"], etag='"old"'))
        RequestCache.objects.update(payload={"tags": ["bad tag"], "next": ""})
        preview = self.scan(httpx.Response(304), tags(["1.1"], etag='"fresh"'), preview=True)
        self.assertEqual([item["key"] for item in preview["records"]], ["1.1"])
        self.assertEqual([request.headers.get("If-None-Match") for request in self.requests], ['"old"', None])
        self.assertEqual(RequestCache.objects.get().etag, '"old"')

        with self.assertRaises(SourceError) as error:
            self.scan(httpx.Response(304), httpx.Response(304))
        self.assertEqual(error.exception.category, "cache")
        self.assertEqual(len(self.requests), 2)

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    def test_pat_is_sent_only_to_official_token_service_and_short_token_keeps_cache_identity(self):
        self.task.registry_auth = "token"
        self.task.registry_username = "docker-user"
        self.task.registry_token_encrypted = encrypt_secret("invented-test-pat")
        self.detection.rules = {"mode": "digest"}
        initial = self.scan(
            challenge(), httpx.Response(200, json={"access_token": "short-token-a"}),
            httpx.Response(200, headers={
                "Docker-Content-Digest": DIGEST, "Content-Type": MANIFEST_TYPES[0], "ETag": '"digest"',
            }),
        )
        result = self.scan(challenge(), httpx.Response(200, json={"token": "short-token-b"}), httpx.Response(304))
        self.assertEqual(result["records"], initial["records"])
        self.assertTrue(result["cached"])
        self.assertEqual(result["records"][0]["value"], DIGEST)
        self.assertEqual(self.requests[0].url.path, f"/v2/{REPOSITORY}/manifests/latest")
        self.assertEqual([(request.url.host, request.method) for request in self.requests], [
            (REGISTRY_HOST, "HEAD"), (AUTH_HOST, "GET"), (REGISTRY_HOST, "HEAD"),
        ])
        self.assertEqual(self.requests[-1].headers["Accept"].split(", "), list(MANIFEST_TYPES))
        self.assertEqual(self.requests[-1].headers["If-None-Match"], '"digest"')
        self.assertEqual([request.headers.get("Authorization") for request in self.requests], [
            None, "Basic " + b64encode(b"docker-user:invented-test-pat").decode(), "Bearer short-token-b",
        ])
        self.assertEqual(RequestCache.objects.get().payload, {"digest": DIGEST})

        self.task.registry_token_encrypted = encrypt_secret("rotated-test-pat")
        self.scan(httpx.Response(200, headers={"Docker-Content-Digest": DIGEST}))
        self.assertNotIn("If-None-Match", self.requests[0].headers)
        self.assertEqual(RequestCache.objects.count(), 2)

        self.task.proxy_id = 42
        self.scan(httpx.Response(200, headers={"Docker-Content-Digest": DIGEST}))
        self.assertNotIn("If-None-Match", self.requests[0].headers)
        self.assertEqual(RequestCache.objects.count(), 3)

    def test_refuses_off_origin_or_write_scope_and_bounds_token_exchange(self):
        for invalid in (
            challenge(realm="https://auth.docker.io.attacker.invalid/token"),
            challenge(scope=f"{SCOPE},push"),
            challenge(scope="repository:different/private:pull"),
        ):
            with self.subTest(header=invalid.headers["www-authenticate"]), self.assertRaises(SourceError) as error:
                self.scan(invalid)
            self.assertEqual(error.exception.category, "authorization")
            self.assertEqual(len(self.requests), 1)

        with self.assertRaises(SourceError) as error:
            self.scan(
                challenge(), httpx.Response(200, json={"token": "first"}),
                challenge(), httpx.Response(200, json={"token": "second"}), challenge(),
            )
        self.assertEqual(error.exception.category, "authorization")
        self.assertEqual([request.url.host for request in self.requests].count(AUTH_HOST), 2)

        with self.assertRaises(SourceError) as error:
            self.scan(challenge(), httpx.Response(307, headers={"Location": "https://redirect.invalid/token"}))
        self.assertEqual(error.exception.category, "redirect")
        self.assertEqual(len(self.requests), 2)

    def test_pagination_rejects_cross_origin_wrong_path_and_ambiguous_and_cyclic_links(self):
        valid = f'<{TAG_PATH}?last=1.0>; rel=next'
        for link in (
            '<https://other.invalid/v2/library/nginx/tags/list?last=1.0>; rel=next',
            '</v2/library/redis/tags/list?last=1.0>; rel=next',
            f'<{TAG_PATH}?last=1.0&last=2.0>; rel=next',
            f"{valid}, {valid}",
        ):
            with self.subTest(link=link), self.assertRaises(SourceError) as error:
                self.scan(tags(["1.0"], next_page=link))
            self.assertEqual(error.exception.category, "pagination")
            self.assertEqual(len(self.requests), 1)

        with self.assertRaises(SourceError) as error:
            self.scan(tags(["1.0"], next_page=valid), tags(["1.1"], next_page=valid))
        self.assertEqual(error.exception.category, "pagination")
        self.assertEqual(len(self.requests), 2)

    @override_settings(REGISTRY_MAX_PAGES=1)
    def test_page_cap_and_late_rate_limit_fail_without_partial_records(self):
        next_page = f'<{TAG_PATH}?last=1.0>; rel=next'
        with self.assertRaises(SourceError) as error:
            self.scan(tags(["1.0"], next_page=next_page))
        self.assertEqual(error.exception.category, "pagination")
        self.assertEqual(len(self.requests), 1)

        before = timezone.now()
        with override_settings(REGISTRY_MAX_PAGES=2), self.assertRaises(SourceError) as error:
            self.scan(tags(["1.0"], next_page=next_page), httpx.Response(429, headers={"Retry-After": "90"}))
        self.assertEqual(error.exception.category, "rate_limit")
        self.assertGreaterEqual(error.exception.retry_at, before + timedelta(seconds=90))
        self.assertEqual(error.exception.preview, {"mode": "new", "received": 1, "cached": False, "complete": False})

    def test_digest_missing_or_unreliable_fails_without_other_requests(self):
        self.detection.rules = {"mode": "digest", "tag": "beta"}
        for response, category in (
            (httpx.Response(404), "resource"),
            (httpx.Response(200), "parse"),
            (httpx.Response(200, headers={"Docker-Content-Digest": "sha256:bad"}), "parse"),
            (httpx.Response(200, headers={"Docker-Content-Digest": DIGEST, "Content-Type": "text/html"}), "parse"),
        ):
            with self.subTest(category=category, headers=response.headers), self.assertRaises(SourceError) as error:
                self.scan(response)
            self.assertEqual(error.exception.category, category)
            self.assertEqual([(request.method, request.url.path) for request in self.requests], [
                ("HEAD", f"/v2/{REPOSITORY}/manifests/beta"),
            ])
        self.assertFalse(RequestCache.objects.exists())

    def test_empty_tags_is_complete_but_invalid_payload_is_not(self):
        result = self.scan(tags(None))
        self.assertTrue(result["complete"])
        self.assertEqual(result["received"], 0)
        self.assertEqual(result["records"], [])
        for value in ({"name": REPOSITORY}, {"name": "wrong/name", "tags": []}, {"name": REPOSITORY, "tags": [1]}):
            with self.subTest(value=value), self.assertRaises(SourceError) as error:
                self.scan(httpx.Response(200, json=value))
            self.assertEqual(error.exception.category, "parse")
