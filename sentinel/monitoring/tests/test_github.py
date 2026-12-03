import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import patch

import httpx
from django.test import TestCase, override_settings
from django.utils import timezone

from sentinel.system_settings.models import ProxyServer

from ..github import ACCEPT, API_VERSION, GitHubClient, GitHubError
from ..github_rate_limits import SECONDARY, UNRESOLVED_AUTH, github_rate_deferral, github_rate_deferrals
from ..http_cache import cache_key
from ..models import Detection, GitHubRateLimit, GitHubTokenAccount, MonitorTask, RequestCache
from ..sources import SourceClient


def commit(sha):
    return {
        "sha": sha,
        "html_url": f"https://github.com/team/project/commit/{sha}",
        "commit": {"message": "Commit message", "committer": {"date": "2026-11-25T07:00:00Z"}},
    }


def release(release_id, **overrides):
    return {"id": release_id, "tag_name": f"v{release_id}", "draft": False, "prerelease": False, **overrides}


def graphql_release(release_id, **overrides):
    return {
        "databaseId": release_id, "tagName": f"v{release_id}", "isDraft": False, "isPrerelease": False,
        "isLatest": False, "publishedAt": "2026-11-06T11:00:00Z", **overrides,
    }


def graphql_page(nodes, next_cursor=None, *, headers=None):
    return httpx.Response(200, headers=headers, json={"data": {"repository": {"releases": {
        "nodes": nodes, "pageInfo": {"hasNextPage": bool(next_cursor), "endCursor": next_cursor},
    }}}})


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0, GITHUB_MAX_PAGES=10)
class GitHubClientTests(TestCase):
    def setUp(self):
        self.task = MonitorTask(name="Project", owner="team", repo="project")
        self.commit = Detection(kind=Detection.Kind.COMMIT, rules={"branch": "release/stable"})
        self.release = Detection(kind=Detection.Kind.RELEASE)

    def make_client(self, *responses, accounts=None, account_calls=None, **options):
        queued = iter(responses)
        requests = []

        def handle(request):
            if request.url.path == "/user":
                if account_calls is not None:
                    account_calls.append(request)
                if accounts is not None:
                    return accounts[request.headers["Authorization"]]
                return httpx.Response(200, json={"id": 41})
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
        self.release.rules = {"scan_pages": 1}
        self.assertEqual([item["id"] for item in github.scan(self.task, self.release)], [5])
        self.assertEqual(len(calls), 7)

    @override_settings(GITHUB_MAX_PAGES=1)
    def test_default_release_window_is_three_pages_but_tag_guard_is_global(self):
        github, calls = self.make_client(*(
            httpx.Response(200, json=[release(page)], headers={"Link": f'<?per_page=100&page={page + 1}>; rel="next"'})
            for page in range(1, 4)
        ), httpx.Response(200, json=[{"name": "v1", "commit": {"sha": "a"}}], headers={
            "Link": '<?per_page=100&page=2>; rel="next"',
        }))
        self.assertEqual([record["id"] for record in github.scan(self.task, self.release)], [1, 2, 3])
        with self.assertRaisesMessage(GitHubError, "more than 1 pages"):
            github.scan(self.task, Detection(kind=Detection.Kind.TAG))
        self.assertEqual(len(calls), 4)

    def test_legacy_release_window_stops_before_rest_page_eleven(self):
        self.release.rules = {"scan_pages": 100}
        pages = [
            httpx.Response(
                200,
                json=[release(release_id) for release_id in range(page * 100 - 99, page * 100 + 1)],
                headers={"Link": f'<?per_page=100&page={page + 1}>; rel="next"'},
            )
            for page in range(1, 11)
        ]
        github, calls = self.make_client(*pages)
        records = github.scan(self.task, self.release)
        self.assertEqual(len(records), 1000)
        self.assertEqual(len(calls), 10)
        self.assertEqual(calls[-1].url.params["page"], "10")

    def test_first_full_release_uses_latest_semantics_and_conditional_cache(self):
        latest = release(5, published_at="2026-11-01T00:00:00Z")
        newer = release(8, published_at="2026-11-06T12:00:00Z")
        url = "https://api.github.com/repositories/51/releases?per_page=100&page=2"
        github, calls = self.make_client(
            httpx.Response(200, json=[newer], headers={"ETag": '"first"', "Link": f'<{url}>; rel="next"'}),
            httpx.Response(200, json=[latest], headers={"ETag": '"second"'}),
            httpx.Response(304),
            httpx.Response(304),
            httpx.Response(200, json=latest, headers={"ETag": '"latest"'}),
            httpx.Response(304),
            httpx.Response(304),
            httpx.Response(304),
            httpx.Response(304),
            httpx.Response(304),
        )
        preview = github.scan(self.task, self.release)
        first = github.scan(self.task, self.release, select_initial_release=True)
        restarted = GitHubClient(github.client)
        retried = restarted.scan(self.task, self.release, select_initial_release=True)
        self.release.first_check_completed = True
        later = restarted.scan(self.task, self.release, select_initial_release=True)

        self.assertEqual([record["id"] for record in first], [8, 5])
        self.assertEqual(first.initial_release_id, 5)
        self.assertEqual(retried.initial_release_id, 5)
        self.assertEqual(first, preview)
        self.assertEqual(first, later)
        self.assertEqual(len(calls), 10)
        latest_calls = [call for call in calls if call.url.path.endswith("/latest")]
        self.assertEqual(latest_calls, [calls[4], calls[7]])
        self.assertNotIn("Authorization", latest_calls[0].headers)
        self.assertEqual(latest_calls[0].headers["Accept"], ACCEPT)
        self.assertEqual(latest_calls[0].headers["X-GitHub-Api-Version"], API_VERSION)
        self.assertEqual(latest_calls[1].headers["If-None-Match"], '"latest"')
        self.assertEqual(calls[2].headers["If-None-Match"], '"first"')
        self.assertEqual(calls[3].headers["If-None-Match"], '"second"')

    def test_first_release_uses_in_window_match_when_rest_latest_is_outside(self):
        candidate = release(5, published_at="2026-11-01T00:00:00Z")
        github, calls = self.make_client(
            httpx.Response(200, json=[candidate], headers={"Link": '<?per_page=100&page=2>; rel="next"'}),
            httpx.Response(200, json=release(1)),
        )
        self.release.rules = {"scan_pages": 1}
        result = github.scan(self.task, self.release, select_initial_release=True)
        self.assertEqual(result.initial_release_id, 5)
        self.assertEqual([call.url.path for call in calls], ["/repos/team/project/releases", "/repos/team/project/releases/latest"])

    @patch.dict(os.environ, {"RS_TEST_GRAPHQL_TOKEN": "test-token"})
    def test_graphql_lists_release_ids_in_creation_order_up_to_requested_page_limit(self):
        from sentinel.system_settings.models import LLMProvider

        self.task.token_env = "RS_TEST_GRAPHQL_TOKEN"
        self.task.release_summary_enabled = True
        self.task.release_summary_provider = LLMProvider(pk=1, max_input_chars=350)
        self.release.rules = {"scan_pages": 2, "emphasis_enabled": True}
        notes = "a" * 500
        github, calls = self.make_client(
            graphql_page([graphql_release(8, description=notes)], "first-cursor"),
            graphql_page([graphql_release(5, isLatest=True, description=None)], "unused"),
        )
        result = github.scan(self.task, self.release, capture_release_summary=True, select_initial_release=True)
        self.assertEqual([record["id"] for record in result], [8, 5])
        self.assertEqual(result.initial_release_id, 5)
        self.assertEqual(result[0]["release_notes"], "a" * 256 + "…")
        self.assertEqual(result[0]["_summary_body"], "a" * 350)
        self.assertTrue(result[0]["_summary_body_truncated"])
        self.assertIn("release_emphasis", result[0])
        self.assertFalse(RequestCache.objects.exists())
        self.assertEqual(len(calls), 2)
        for call, cursor in zip(calls, (None, "first-cursor")):
            self.assertEqual(call.method, "POST")
            self.assertEqual(str(call.url), "https://api.github.com/graphql")
            self.assertEqual(call.headers["Authorization"], "Bearer test-token")
            request = json.loads(call.content)
            self.assertIn("orderBy: {field: CREATED_AT, direction: DESC}", request["query"])
            self.assertEqual(request["variables"], {"owner": "team", "repo": "project", "first": 100, "after": cursor})

    @patch.dict(os.environ, {"RS_TEST_GRAPHQL_TOKEN": "test-token"})
    def test_graphql_rejects_errors_duplicates_and_repeated_cursors(self):
        self.task.token_env = "RS_TEST_GRAPHQL_TOKEN"
        for response, category in (
            (graphql_page([graphql_release(5)]), "pagination"),
            (graphql_page([graphql_release(6)], "first-cursor"), "pagination"),
            (httpx.Response(200, json={"data": {}, "errors": [{"type": "FORBIDDEN", "message": "external"}]}), "authorization"),
        ):
            with self.subTest(category=category, response=response):
                github, calls = self.make_client(graphql_page([graphql_release(5)], "first-cursor"), response)
                with self.assertRaises(GitHubError) as raised:
                    github.scan(self.task, self.release)
                self.assertEqual(raised.exception.category, category)
                self.assertNotIn("external", str(raised.exception))
                self.assertEqual(len(calls), 2)

    @patch.dict(os.environ, {"RS_TEST_GRAPHQL_TOKEN": "test-token"})
    def test_graphql_primary_limit_defers_releases_without_blocking_rest(self):
        now = datetime(2026, 11, 25, 7, tzinfo=UTC)
        reset = now + timedelta(minutes=5)
        self.task.token_env = "RS_TEST_GRAPHQL_TOKEN"
        self.task.save()
        self.release.task = self.task
        self.release.save()
        github, calls = self.make_client(
            httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]},
                           headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(reset.timestamp()))}),
            httpx.Response(200, json=commit("a")), now=lambda: now,
        )
        with self.assertRaises(GitHubError) as raised:
            github.scan(self.task, self.release)
        self.assertEqual(raised.exception.retry_at, reset)
        self.assertTrue(raised.exception.skipped)
        self.assertEqual(GitHubRateLimit.objects.get().pk, "graphql:account:41")
        self.assertEqual(github_rate_deferral(self.task, now).retry_at, reset)
        self.assertEqual(github_rate_deferrals([self.task], now, rest_only=True), {})
        self.assertEqual(github.scan(self.task, self.commit)["sha"], "a")
        with self.assertRaises(GitHubError):
            github.scan(self.task, self.release)
        self.assertEqual(len(calls), 2)

    def test_first_release_with_prereleases_ranks_publication_time_and_id(self):
        github, calls = self.make_client(httpx.Response(200, json=[
            release(4, published_at="2026-11-06T12:00:00+01:00"),
            release(55, published_at="2026-11-01T00:00:00Z"),
            release(8, published_at="2026-11-06T11:00:00Z", prerelease=True),
            release(9, published_at="2026-11-07T12:00:00Z", draft=True),
        ]))
        self.release.rules = {"include_prereleases": True}
        result = github.scan(self.task, self.release, select_initial_release=True)
        self.assertEqual(result.initial_release_id, 8)
        self.assertEqual(len(calls), 1)

    def test_first_release_ranks_matching_full_releases_when_latest_is_excluded(self):
        latest = release(1, tag_name="drop-me", published_at="2026-11-01T00:00:00Z")
        github, calls = self.make_client(
            httpx.Response(200, json=[
                release(5, published_at="2026-11-03T11:00:00Z"),
                latest,
                release(9, published_at="2026-11-05T11:00:00Z"),
                release(20, published_at="2026-11-06T11:00:00Z", prerelease=True),
            ]),
            httpx.Response(200, json=latest),
        )
        self.release.rules = {"include": "v*"}
        result = github.scan(self.task, self.release, select_initial_release=True)
        self.assertEqual(result.initial_release_id, 9)
        self.assertTrue(calls[-1].url.path.endswith("/releases/latest"))

    def test_first_release_fails_when_latest_is_invalid_or_differs_from_complete_list(self):
        candidate = release(1, published_at="2026-11-01T00:00:00Z")
        scenarios = (
            (httpx.Response(200, json=release(2)), "pagination"),
            (httpx.Response(200, json={**candidate, "tag_name": "another-tag"}), "pagination"),
            (httpx.Response(200, json={**candidate, "prerelease": True}), "parse"),
            (httpx.Response(200, json=[]), "parse"),
            (httpx.Response(404), "resource"),
            (httpx.Response(500), "upstream"),
        )
        for response, category in scenarios:
            with self.subTest(category=category, response=response):
                github, _ = self.make_client(httpx.Response(200, json=[candidate]), response)
                with self.assertRaises(GitHubError) as raised:
                    github.scan(self.task, self.release, select_initial_release=True)
                self.assertEqual(raised.exception.category, category)

    def test_first_release_skips_latest_without_eligible_release_or_with_switch_off(self):
        github, calls = self.make_client(
            httpx.Response(200, json=[release(1, draft=True), release(2, prerelease=True)]),
            httpx.Response(200, json=[release(3)]),
        )
        first = github.scan(self.task, self.release, select_initial_release=True)
        self.assertIsNone(first.initial_release_id)
        self.task.notify_on_first_check = False
        silent = github.scan(self.task, self.release, select_initial_release=True)
        self.assertEqual([record["id"] for record in silent], [3])
        self.assertEqual(len(calls), 2)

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
        self.assertEqual(live[0]["release_notes"], notes[:256] + "…")
        self.assertEqual(live[0]["_summary_body"], notes[:350])
        self.assertTrue(live[0]["_summary_body_truncated"])
        self.assertEqual(RequestCache.objects.get().payload, [{
            key: value for key, value in live[0].items() if not key.startswith("_summary_")
        }])

        cached = github.scan(self.task, self.release, capture_release_summary=True)
        self.assertEqual(calls[-1].headers["If-None-Match"], '"updated-notes"')
        self.assertEqual(cached[0]["release_notes"], notes[:256] + "…")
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
        self.assertEqual(GitHubRateLimit.objects.get(pk="anonymous:unknown").next_allowed_at, reset)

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
        self.assertTrue(raised.exception.skipped)
        self.assertEqual(GitHubRateLimit.objects.get(pk=SECONDARY).next_allowed_at, now + timedelta(seconds=90))
        self.assertEqual(len(calls), 1)

    @patch.dict(os.environ, {"RATED_TOKEN_A": "token-a", "RATED_TOKEN_B": "token-b", "HEALTHY_TOKEN": "token-c"})
    def test_account_cooldown_groups_tokens_without_blocking_other_accounts_or_anonymous(self):
        now = datetime(2026, 11, 25, 7, tzinfo=UTC)
        reset = now + timedelta(minutes=5)
        accounts = {
            "Bearer token-a": httpx.Response(200, json={"id": 41}),
            "Bearer token-b": httpx.Response(200, json={"id": 41}),
            "Bearer token-c": httpx.Response(200, json={"id": 82}),
        }
        token_calls = []
        first, second, other = (
            MonitorTask(owner="org", repo=repo, token_env=name) for repo, name in (
                ("first", "RATED_TOKEN_A"), ("second", "RATED_TOKEN_B"), ("other", "HEALTHY_TOKEN"),
            )
        )
        github, calls = self.make_client(
            httpx.Response(200, json=commit("a"), headers={"ETag": '"one"'}),
            httpx.Response(200, json=commit("b")),
            httpx.Response(200, json=commit("c")),
            httpx.Response(304, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(reset.timestamp()))}),
            httpx.Response(200, json=commit("d")),
            httpx.Response(200, json=commit("e")),
            accounts=accounts, account_calls=token_calls, now=lambda: now,
        )
        for task in (first, second, other):
            github.scan(task, self.commit)
        with self.assertLogs("sentinel.monitoring.github_rate_limits", level="INFO") as diagnostics:
            self.assertEqual(github.scan(first, self.commit)["sha"], "a")
        self.assertIn("scope=account:41 status=304 conditional=True", diagnostics.output[0])
        self.assertIn("X-RateLimit-Remaining=0", diagnostics.output[0])
        self.assertNotIn("token-a", diagnostics.output[0])
        self.assertEqual(github_rate_deferral(second, now).retry_at, reset)
        self.assertIsNone(github_rate_deferral(other, now))
        restarted = GitHubClient(github.client, now=lambda: now)
        with self.assertRaises(GitHubError) as raised:
            restarted.scan(second, self.commit)
        self.assertTrue(raised.exception.skipped)
        self.assertEqual(raised.exception.retry_at, reset)
        self.assertEqual(restarted.scan(other, self.commit)["sha"], "d")
        self.assertEqual(restarted.scan(self.task, self.commit)["sha"], "e")
        self.assertEqual(len(calls), 6)
        self.assertEqual(len(token_calls), 3)
        self.assertCountEqual(GitHubTokenAccount.objects.values_list("account_id", flat=True), [41, 41, 82])

    @override_settings(GITHUB_ANONYMOUS_EGRESS_IPS={
        "direct": "192.0.2.1", "proxy:same": "192.0.2.1", "proxy:other": "192.0.2.2",
    })
    def test_anonymous_cooldown_uses_egress_ip(self):
        now = datetime(2026, 11, 25, 7, tzinfo=UTC)
        same, other = (
            MonitorTask(owner="org", repo=alias, proxy=ProxyServer.objects.create(
                name=alias, alias=alias, scheme="http", host="localhost", port=8888,
            )) for alias in ("same", "other")
        )
        github, calls = self.make_client(
            httpx.Response(403, headers={"X-RateLimit-Remaining": "0", "Retry-After": "180"}),
            httpx.Response(200, json=commit("reachable")), now=lambda: now,
        )
        for task in (self.task, same):
            with self.assertRaises(GitHubError) as raised:
                github.scan(task, self.commit)
            self.assertEqual(raised.exception.retry_at, now + timedelta(minutes=3))
        self.assertEqual(github.scan(other, self.commit)["sha"], "reachable")
        self.assertEqual(len(calls), 2)

    @patch.dict(os.environ, {"GITHUB_TOKEN_UNKNOWN_A": "token-a", "GITHUB_TOKEN_UNKNOWN_B": "token-b"})
    def test_unresolved_auth_throttle_avoids_probes_and_does_not_block_anonymous(self):
        now = datetime(2026, 11, 25, 7, tzinfo=UTC)
        unknown = (
            MonitorTask(owner="org", repo=name, token_env=name)
            for name in ("GITHUB_TOKEN_UNKNOWN_A", "GITHUB_TOKEN_UNKNOWN_B")
        )
        token_calls = []
        github, calls = self.make_client(
            httpx.Response(200, json=commit("anon")), accounts={
                "Bearer token-a": httpx.Response(429, headers={"X-RateLimit-Remaining": "0", "Retry-After": "90"}),
            }, account_calls=token_calls, now=lambda: now,
        )
        for task in unknown:
            with self.assertRaises(GitHubError) as raised:
                github.scan(task, self.commit)
            self.assertEqual(raised.exception.retry_at, now + timedelta(seconds=90))
        self.assertEqual(len(token_calls), 1)
        self.assertEqual(GitHubRateLimit.objects.get().pk, UNRESOLVED_AUTH)
        self.assertEqual(github.scan(self.task, self.commit)["sha"], "anon")
        self.assertEqual(len(calls), 1)

    @patch.dict(os.environ, {"GITHUB_LAST_REQUEST_TOKEN": "token-fixture"})
    def test_account_discovery_with_zero_remaining_records_the_resolved_account(self):
        self.task.token_env = "GITHUB_LAST_REQUEST_TOKEN"
        now = datetime(2026, 11, 25, 7, tzinfo=UTC)
        token_calls = []
        github, calls = self.make_client(accounts={
            "Bearer token-fixture": httpx.Response(200, json={"id": 41}, headers={
                "X-RateLimit-Remaining": "0", "Retry-After": "90",
            }),
        }, account_calls=token_calls, now=lambda: now)
        for client in (github, GitHubClient(github.client, now=lambda: now)):
            with self.assertRaises(GitHubError) as raised:
                client.scan(self.task, self.commit)
            self.assertEqual(raised.exception.retry_at, now + timedelta(seconds=90))
        self.assertEqual(GitHubRateLimit.objects.get().pk, "account:41")
        self.assertEqual(len(token_calls), 1)
        self.assertFalse(calls)

    @patch.dict(os.environ, {"GITHUB_INSTALLATION_TOKEN": "token-fixture"})
    def test_installation_token_with_unavailable_user_is_cached_as_unresolved(self):
        self.task.token_env = "GITHUB_INSTALLATION_TOKEN"
        token_calls = []
        github, calls = self.make_client(
            httpx.Response(200, json=commit("a")), httpx.Response(200, json=commit("b")),
            accounts={"Bearer token-fixture": httpx.Response(403, json={"message": "Resource not accessible by integration"})},
            account_calls=token_calls,
        )
        github.scan(self.task, self.commit)
        restarted = GitHubClient(github.client)
        restarted.scan(self.task, self.commit)
        self.assertEqual(len(token_calls), 1)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(GitHubTokenAccount.objects.get().account_id)

    def test_request_gate_holds_until_the_first_response(self):
        first_entered, second_queued, second_entered, unblock = (Event() for _ in range(4))

        def respond(request):
            if request.url.path == "/first":
                first_entered.set()
                self.assertTrue(unblock.wait(5))
            else:
                second_entered.set()
            return httpx.Response(200)

        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as http,
            ThreadPoolExecutor(max_workers=2) as pool,
            patch("sentinel.monitoring.github.request_rate_deferral", return_value=None),
            patch("sentinel.monitoring.github.github_response_limit", return_value=None),
        ):
            github = GitHubClient(http)

            def request(path):
                if path == "second":
                    second_queued.set()
                return github._request(http, httpx.URL(f"https://api.github.com/{path}"), "", "anonymous:unknown", {}, operation="test")

            first = pool.submit(request, "first")
            try:
                self.assertTrue(first_entered.wait(5))
                second = pool.submit(request, "second")
                self.assertTrue(second_queued.wait(5))
                self.assertFalse(second_entered.wait(0.1))
            finally:
                unblock.set()
            self.assertEqual(first.result(timeout=5).status_code, 200)
            self.assertEqual(second.result(timeout=5).status_code, 200)
