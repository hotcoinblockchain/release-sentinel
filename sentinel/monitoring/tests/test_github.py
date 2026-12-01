import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
from django.test import TestCase, override_settings
from django.utils import timezone

from ..github import ACCEPT, API_VERSION, GitHubClient, GitHubError, rate_limit_until
from ..http_cache import cache_key
from ..models import Detection, MonitorTask, RequestCache
from ..sources import SourceClient


def commit(sha):
    return {
        "sha": sha,
        "html_url": f"https://github.com/team/project/commit/{sha}",
        "commit": {"message": "Commit message", "committer": {"date": "2026-11-25T07:00:00Z"}},
    }


def release(release_id):
    return {"id": release_id, "tag_name": f"v{release_id}", "draft": False, "prerelease": False}


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0, GITHUB_MAX_PAGES=10)
class GitHubClientTests(TestCase):
    def setUp(self):
        self.task = MonitorTask(name="Project", owner="team", repo="project")
        self.commit = Detection(kind=Detection.Kind.COMMIT, rules={"branch": "release/stable"})
        self.release = Detection(kind=Detection.Kind.RELEASE)

    def make_client(self, *responses, **options):
        queued = iter(responses)
        requests = []

        def handle(request):
            requests.append(request)
            response = next(queued, None)
            if response is None:
                self.fail("Unexpected GitHub request")
            return response

        client = httpx.Client(transport=httpx.MockTransport(handle))
        self.addCleanup(client.close)
        return GitHubClient(client, **options), requests

    def test_validators_and_cached_payload_survive_client_restart(self):
        last_modified = "Wed, 25 Nov 2026 07:00:00 GMT"
        github, calls = self.make_client(
            httpx.Response(200, json=commit("a"), headers={"ETag": '"a"', "Last-Modified": last_modified}),
        )
        baseline = github.scan(self.task, self.commit)
        self.assertEqual(baseline["upstream_at"], "2026-11-25T07:00:00+00:00")
        self.assertTrue(calls[0].url.raw_path.endswith(b"/commits/heads%2Frelease%2Fstable"))
        self.assertEqual(calls[0].headers["X-GitHub-Api-Version"], API_VERSION)
        self.assertEqual(calls[0].headers["Accept"], ACCEPT)
        self.assertIn("release-sentinel", calls[0].headers["User-Agent"])
        self.assertNotIn("Authorization", calls[0].headers)
        self.assertNotIn("If-None-Match", calls[0].headers)

        restarted, calls = self.make_client(
            httpx.Response(304),
            httpx.Response(200, json=commit("b"), headers={"Last-Modified": last_modified}),
            httpx.Response(304),
        )
        self.assertEqual(restarted.scan(self.task, self.commit), baseline)
        changed = restarted.scan(self.task, self.commit)
        self.assertEqual(changed["sha"], "b")
        self.assertEqual(restarted.scan(self.task, self.commit), changed)
        self.assertEqual(calls[0].headers["If-None-Match"], '"a"')
        self.assertNotIn("If-Modified-Since", calls[0].headers)
        self.assertNotIn("If-None-Match", calls[2].headers)
        self.assertEqual(calls[2].headers["If-Modified-Since"], last_modified)

    def test_invalid_payload_preserves_cache_and_unusable_304_refetches(self):
        github, calls = self.make_client(
            httpx.Response(200, json=commit("a"), headers={"ETag": '"a"'}),
            httpx.Response(200, json={"sha": None}, headers={"ETag": '"bad"'}),
            httpx.Response(304),
            httpx.Response(304),
            httpx.Response(200, json=commit("b")),
        )
        github.scan(self.task, self.commit)
        with self.assertRaises(GitHubError) as raised:
            github.scan(self.task, self.commit)
        self.assertEqual(raised.exception.category, "parse")
        self.assertEqual(RequestCache.objects.get().etag, '"a"')
        self.assertEqual(github.scan(self.task, self.commit)["sha"], "a")
        RequestCache.objects.update(payload=None)
        self.assertEqual(github.scan(self.task, self.commit)["sha"], "b")
        self.assertEqual(calls[3].headers["If-None-Match"], '"a"')
        self.assertNotIn("If-None-Match", calls[4].headers)
        self.assertNotIn("If-Modified-Since", calls[4].headers)
        self.assertEqual(RequestCache.objects.get().etag, "")

    def test_paginated_scan_requires_complete_scan_and_visits_cached_next_link(self):
        url = "https://api.github.com/repositories/51/releases?per_page=100&page=2"
        github, calls = self.make_client(
            httpx.Response(200, json=[release(5)], headers={"ETag": '"first"', "Link": f'<{url}>; rel="next"'}),
            httpx.Response(500),
            httpx.Response(304),
            httpx.Response(200, json=[release(1)], headers={"ETag": '"second"'}),
            httpx.Response(304),
            httpx.Response(200, json=[release(1), release(2)]),
            httpx.Response(304),
        )
        with self.assertRaisesMessage(GitHubError, "scan incomplete on page 2"):
            github.scan(self.task, self.release)
        self.assertEqual(RequestCache.objects.count(), 1)
        self.assertEqual([item["id"] for item in github.scan(self.task, self.release)], [5, 1])
        self.assertEqual([item["id"] for item in github.scan(self.task, self.release)], [5, 1, 2])
        self.assertEqual(str(calls[5].url), url)
        self.assertEqual(calls[4].headers["If-None-Match"], '"first"')
        self.assertEqual(calls[5].headers["If-None-Match"], '"second"')
        with override_settings(GITHUB_MAX_PAGES=1):
            with self.assertRaisesMessage(GitHubError, "more than 1 pages"):
                github.scan(self.task, self.release)
        self.assertEqual(len(calls), 7)

    def test_release_notes_refresh_legacy_cache_and_survive_304(self):
        url = "https://api.github.com/repos/team/project/releases?per_page=100"
        legacy_identity = cache_key(["", "", ""])
        RequestCache.objects.create(
            key=cache_key([url, ACCEPT, API_VERSION, legacy_identity]), etag='"legacy"',
            payload=[{
                "id": 5, "tag": "v5", "title": "", "url": "", "draft": False,
                "prerelease": False, "upstream_at": None,
            }],
        )
        notes = "修复" * 130
        github, calls = self.make_client(httpx.Response(
            200, json=[
                {**release(5), "body": notes}, {**release(6), "body": None},
                {**release(7), "body": {"invalid": True}}, release(8),
            ], headers={"ETag": '"with-notes"'},
        ))
        result = github.scan(self.task, self.release)
        self.assertNotIn("If-None-Match", calls[0].headers)
        self.assertEqual([record["release_notes"] for record in result], [f"{notes[:256]}…", "", "", ""])

        restarted, calls = self.make_client(httpx.Response(304))
        self.assertEqual(restarted.scan(self.task, self.release), result)
        self.assertEqual(calls[0].headers["If-None-Match"], '"with-notes"')

    def test_summary_body_is_bounded_separately_and_list_cache_keeps_only_the_excerpt(self):
        from sentinel.system_settings.models import LLMProvider

        self.task.release_summary_enabled = True
        self.task.release_summary_provider = LLMProvider(pk=1, max_input_chars=350)
        notes = "a" * 270 + "\nFull notes beyond the notification excerpt. " + "b" * 300
        github, calls = self.make_client(
            httpx.Response(200, json=[{**release(5), "body": notes}], headers={"ETag": '"with-notes"'}),
            httpx.Response(200, json=[{**release(5), "body": notes}], headers={"ETag": '"with-notes"'}),
            httpx.Response(200, json=[{**release(6), "body": notes}], headers={"ETag": '"updated-notes"'}),
            httpx.Response(304),
        )
        baseline = github.scan(self.task, self.release, capture_release_summary=True)
        self.assertNotIn("_summary_body", baseline[0])
        self.release.initialized_at = timezone.now()
        connection = github.scan(self.task, self.release)
        self.assertNotIn("_summary_body", connection[0])

        live = github.scan(self.task, self.release, capture_release_summary=True)
        self.assertTrue(live.has_fresh_response)
        self.assertEqual(live[0]["release_notes"], notes[:256] + "…")
        self.assertEqual(live[0]["_summary_body"], notes[:350])
        self.assertTrue(live[0]["_summary_body_truncated"])
        self.assertEqual(RequestCache.objects.get().payload, [{
            key: value for key, value in live[0].items() if not key.startswith("_summary_")
        }])

        cached = github.scan(self.task, self.release, capture_release_summary=True)
        self.assertEqual(calls[-1].headers["If-None-Match"], '"updated-notes"')
        self.assertFalse(cached.has_fresh_response)
        self.assertTrue(cached[0]["_summary_from_cache"])
        self.assertNotIn("_summary_body", cached[0])

    def test_summary_fallback_fetches_exact_id_with_scoped_validators(self):
        self.task.token_env = "TEST_SENTINEL_GITHUB_TOKEN"
        notes = "notes " * 85
        github, calls = self.make_client(
            httpx.Response(200, json={"id": 7, "body": notes}, headers={"ETag": '"with-body"'}),
            httpx.Response(304),
            httpx.Response(200, json={"id": 17, "body": "Wrong ID"}),
        )
        source = SourceClient(github.client)
        source.github = github
        with patch.dict(os.environ, {self.task.token_env: "token-one"}):
            args = {"max_chars": 300, "timeout_seconds": 5}
            self.assertEqual(source.release_summary_body(self.task, 7, **args), (notes[:300], True))
            self.assertEqual(source.release_summary_body(self.task, 7, **args), (notes[:300], True))
        with patch.dict(os.environ, {self.task.token_env: "token-two"}):
            with self.assertRaises(GitHubError) as raised:
                source.release_summary_body(self.task, 7, **args)
        self.assertEqual(raised.exception.category, "parse")
        self.assertEqual({str(call.url) for call in calls}, {"https://api.github.com/repos/team/project/releases/7"})
        self.assertEqual(calls[0].headers["Authorization"], "Bearer token-one")
        self.assertEqual(calls[1].headers["If-None-Match"], '"with-body"')
        self.assertEqual(calls[2].headers["Authorization"], "Bearer token-two")
        self.assertNotIn("If-None-Match", calls[2].headers)
        self.assertLessEqual(calls[0].extensions["timeout"]["read"], 5)

    def test_summary_fallback_checks_its_budget_before_requesting(self):
        github, calls = self.make_client(monotonic=lambda: 1)
        with self.assertRaises(GitHubError) as raised:
            github.release_summary_body(self.task, 7, max_chars=300, timeout_seconds=0)
        self.assertEqual(raised.exception.category, "network")
        self.assertEqual(calls, [])

    def test_cache_isolated_when_token_or_scope_changes(self):
        self.task.token_env = "TEST_SENTINEL_GITHUB_TOKEN"
        validator = {"ETag": '"commit"'}
        github, calls = self.make_client(
            httpx.Response(200, json=commit("a"), headers=validator),
            httpx.Response(304),
            httpx.Response(200, json=commit("b"), headers=validator),
            httpx.Response(200, json=commit("c"), headers=validator),
        )
        with patch.dict(os.environ, {self.task.token_env: "token-one"}):
            github.scan(self.task, self.commit)
            github.scan(self.task, self.commit)
        with patch.dict(os.environ, {self.task.token_env: "token-two"}):
            github.scan(self.task, self.commit)
            self.task.auth_scope = "repository-grants-v2"
            github.scan(self.task, self.commit)
        self.assertEqual(calls[1].headers["If-None-Match"], '"commit"')
        self.assertNotIn("If-None-Match", calls[2].headers)
        self.assertNotIn("If-None-Match", calls[3].headers)
        self.assertEqual(calls[0].headers["Authorization"], "Bearer token-one")
        self.assertEqual(calls[2].headers["Authorization"], "Bearer token-two")
        self.assertEqual(RequestCache.objects.count(), 3)
        self.assertTrue(all(len(key) == 64 for key in RequestCache.objects.values_list("key", flat=True)))

    def test_rate_limit_headers_defer_requests_across_clients(self):
        now = datetime(2026, 11, 25, 7, tzinfo=UTC)
        reset = now + timedelta(minutes=5)
        github, _ = self.make_client(
            httpx.Response(200, json=commit("a"), headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(reset.timestamp())),
            }),
            now=lambda: now,
        )
        self.assertEqual(github.scan(self.task, self.commit)["sha"], "a")
        self.assertEqual(rate_limit_until(), reset)

        restarted, calls = self.make_client(httpx.Response(429, headers={"Retry-After": "90"}), now=lambda: now)
        with self.assertRaises(GitHubError) as raised:
            restarted.scan(self.task, self.commit)
        self.assertEqual(raised.exception.category, "rate_limit")
        self.assertEqual(raised.exception.retry_at, reset)
        self.assertEqual(len(calls), 0)

        now = reset + timedelta(seconds=1)
        with self.assertRaises(GitHubError) as raised:
            restarted.scan(self.task, self.commit)
        self.assertEqual(raised.exception.category, "rate_limit")
        self.assertEqual(rate_limit_until(), now + timedelta(seconds=90))
        self.assertEqual(len(calls), 1)
