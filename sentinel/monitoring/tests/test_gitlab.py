import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
from django.test import TestCase, override_settings

from sentinel.system_settings.models import LLMProvider

from ..gitlab import ACCEPT, GitLabClient
from ..http_cache import cache_key
from ..models import Detection, GitLabThrottle, MonitorTask, RequestCache
from ..source_errors import SourceError
from ..sources import SourceClient


INSTANCE = "https://code.example.test/prefix/api/v4"
RELEASES = f"{INSTANCE}/projects/group%2Fsubgroup%2Fproject/releases"
TIMESTAMP = "2026-11-25T08:00:00Z"


def release(tag_name, *, upcoming=False):
    return {
        "tag_name": tag_name, "name": f"Release {tag_name}", "released_at": TIMESTAMP,
        "upcoming_release": upcoming, "_links": {"self": f"https://example.test/releases/{tag_name}"},
    }


@override_settings(GITLAB_MAX_PAGES=10)
class GitLabClientTests(TestCase):
    def setUp(self):
        self.task = MonitorTask(
            source=MonitorTask.Source.GITLAB, gitlab_api_url="https://code.example.test/prefix/",
            gitlab_project="group/subgroup/project",
        )
        self.commit = Detection(kind=Detection.Kind.COMMIT, rules={"branch": "maintenance/1.x"})
        self.release = Detection(kind=Detection.Kind.RELEASE)
        self.tag = Detection(kind=Detection.Kind.TAG)

    def make_client(self, *responses, **options):
        request_log = []
        response_queue = iter(responses)

        def handle(request):
            request_log.append(request)
            response = next(response_queue, None)
            if response is None:
                self.fail(f"Unexpected GitLab request: {request.method} {request.url}")
            return response

        http = httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True)
        self.addCleanup(http.close)
        return GitLabClient(http, **options), request_log

    def test_self_managed_branch_encoding_private_token_and_numeric_project_tag(self):
        self.task.token_env = "TEST_SENTINEL_GITLAB_TOKEN"
        gitlab, requests = self.make_client(
            httpx.Response(200, json={"name": "maintenance/1.x", "commit": {
                "id": "head", "message": "Fix regression", "committed_date": TIMESTAMP,
                "web_url": "https://code.example.test/prefix/group/subgroup/project/-/commit/head",
            }}),
            httpx.Response(200, json=[
                {"name": "v1.0", "target": "raw-object", "commit": {"id": "peeled-object", "created_at": TIMESTAMP}},
                {"name": "v2.0", "target": "light-object", "commit": {"id": "light-object"}, "created_at": TIMESTAMP},
            ]),
        )
        with patch.dict(os.environ, {self.task.token_env: "test-only-credential"}):
            result = gitlab.scan(self.task, self.commit)
            self.task.gitlab_project = "723"
            self.task.gitlab_api_url = INSTANCE
            tags = gitlab.scan(self.task, self.tag)
        self.assertEqual(requests[0].url.raw_path, b"/prefix/api/v4/projects/group%2Fsubgroup%2Fproject/"
                         b"repository/branches/maintenance%2F1.x")
        self.assertEqual(requests[1].url.path, "/prefix/api/v4/projects/723/repository/tags")
        self.assertEqual(requests[0].headers["PRIVATE-TOKEN"], "test-only-credential")
        self.assertNotIn("test-only-credential", str(requests[0].url))
        self.assertEqual(result["sha"], "head")
        self.assertEqual(result["message"], "Fix regression")
        self.assertEqual(result["upstream_at"], "2026-11-25T08:00:00+00:00")
        self.assertEqual((tags[0]["sha"], tags[0]["raw_oid"], tags[0]["upstream_at"]),
                         ("peeled-object", "raw-object", None))
        self.assertEqual(tags[1]["upstream_at"], "2026-11-25T08:00:00+00:00")

    def test_no_token_reference_can_be_anonymous_but_missing_reference_stops_request(self):
        gitlab, requests = self.make_client(httpx.Response(200, json=[]))
        self.assertEqual(gitlab.scan(self.task, self.tag), [])
        self.assertNotIn("PRIVATE-TOKEN", requests[0].headers)
        self.task.token_env = "TEST_SENTINEL_UNSET_GITLAB_TOKEN"
        with self.assertRaisesRegex(SourceError, "missing or empty"):
            gitlab.scan(self.task, self.tag)
        self.assertEqual(len(requests), 1)

    def test_releases_follow_headers_cache_304_and_never_synthesize_validator(self):
        gitlab, requests = self.make_client(
            httpx.Response(200, json=[release("v2", upcoming=True)], headers={
                "ETag": '"one"',
                "Link": (f'<{RELEASES}?id=group%2Fsubgroup%2Fproject&order_by=released_at&'
                         'page=2&per_page=100&sort=desc>; rel="next"'),
            }),
            httpx.Response(200, json=[release("maintenance")], headers={"X-Next-Page": ""}),
        )
        baseline = gitlab.scan(self.task, self.release)
        self.assertEqual([entry["id"] for entry in baseline], ["v2", "maintenance"])
        self.assertEqual(baseline[0]["upstream_at"], "2026-11-25T08:00:00+00:00")
        self.assertNotIn("upcoming_release", baseline[0])
        self.assertEqual(str(requests[1].url), f"{RELEASES}?page=2&per_page=100")
        self.assertEqual(RequestCache.objects.count(), 2)

        gitlab, requests = self.make_client(
            httpx.Response(304),
            httpx.Response(200, json=[release("maintenance"), release("v1.1")]),
        )
        rows = gitlab.scan(self.task, self.release)
        self.assertEqual([entry["tag"] for entry in rows], ["v2", "maintenance", "v1.1"])
        self.assertEqual(requests[0].headers["If-None-Match"], '"one"')
        self.assertNotIn("If-None-Match", requests[1].headers)
        self.assertNotIn("If-Modified-Since", requests[1].headers)

    def test_invalid_local_cache_recovers_with_unconditional_fetch(self):
        modified = "Wed, 25 Nov 2026 08:00:00 GMT"
        gitlab, requests = self.make_client(
            httpx.Response(200, json=[release("v1")], headers={"Last-Modified": modified}),
            httpx.Response(304),
            httpx.Response(200, json=[release("v2")]),
        )
        gitlab.scan(self.task, self.release)
        RequestCache.objects.update(payload=None)
        self.assertEqual(gitlab.scan(self.task, self.release)[0]["id"], "v2")
        self.assertEqual(requests[1].headers["If-Modified-Since"], modified)
        self.assertNotIn("If-Modified-Since", requests[2].headers)

    def test_scheduled_release_notes_refresh_legacy_cache_and_survive_304(self):
        legacy_identity = cache_key(["", "", ""])
        RequestCache.objects.create(
            key=cache_key(["gitlab-v4", f"{RELEASES}?per_page=100", ACCEPT, legacy_identity]), etag='"legacy"',
            payload=[{
                "id": "v2", "tag": "v2", "title": "Release v2", "url": "https://example.test/releases/v2",
                "upstream_at": "2026-11-25T08:00:00+00:00",
            }],
        )
        scheduled = datetime(2026, 11, 25, 7, 59, tzinfo=UTC)
        notes = "Scheduled release\nSecond line"
        gitlab, requests = self.make_client(
            httpx.Response(200, json=[{**release("v2", upcoming=True), "description": notes}],
                           headers={"ETag": '"with-notes"'}),
            httpx.Response(304),
            now=lambda: scheduled,
        )
        result = gitlab.scan(self.task, self.release)
        self.assertNotIn("If-None-Match", requests[0].headers)
        self.assertEqual(result[0]["release_notes"], notes)
        self.assertEqual(gitlab.scan(self.task, self.release), result)
        self.assertEqual(requests[1].headers["If-None-Match"], '"with-notes"')

    def test_emphasis_uses_full_notes_and_cache_separates_keyword_profiles(self):
        notes = "a" * 24_000 + "\n\nOpErAtOr AcTiOn"
        data = [{**release("v1", upcoming=True), "description": notes}]
        gitlab, calls = self.make_client(
            httpx.Response(200, json=data, headers={"ETag": '"origin"'}),
            httpx.Response(200, json=data, headers={"ETag": '"emphasis"'}),
            httpx.Response(304),
            httpx.Response(200, json=data),
        )
        self.assertNotIn("release_emphasis", gitlab.scan(self.task, self.release)[0])
        self.release.rules = {
            "emphasis_enabled": True, "emphasis_keywords": {"mandatory_upgrade": ["operator action"]},
        }
        live = gitlab.scan(self.task, self.release)[0]
        self.assertEqual(live["release_notes"], notes[:256] + "…")
        self.assertEqual(live["release_emphasis"], {"severity": "red", "labels": ["强制升级"]})
        self.assertNotIn("If-None-Match", calls[1].headers)
        self.assertEqual(gitlab.scan(self.task, self.release)[0], live)
        self.assertEqual(calls[2].headers["If-None-Match"], '"emphasis"')
        self.release.rules["emphasis_keywords"]["mandatory_upgrade"] = []
        self.assertEqual(gitlab.scan(self.task, self.release)[0]["release_emphasis"], {"severity": "blue", "labels": []})
        self.assertNotIn("If-None-Match", calls[3].headers)
        self.assertNotIn("OpErAtOr AcTiOn", str(list(RequestCache.objects.values_list("payload", flat=True))))

    def test_summary_list_body_is_transient_and_available_for_first_observation(self):
        self.task.notify_on_first_check = True
        self.task.release_summary_enabled = True
        self.task.release_summary_provider = LLMProvider(pk=1, max_input_chars=350)
        notes = "a" * 270 + "\nFull notes beyond the notification excerpt. " + "b" * 300
        gitlab, calls = self.make_client(
            httpx.Response(200, json=[{**release("v1"), "description": notes}], headers={"ETag": '"notes"'}),
            httpx.Response(200, json=[{**release("v1"), "description": notes}], headers={"ETag": '"notes"'}),
            httpx.Response(304),
        )
        baseline = gitlab.scan(self.task, self.release, capture_release_summary=True)
        self.assertNotIn("_summary_body", baseline[0])
        source = SourceClient(gitlab.client)
        with source.for_task(self.task, capture_release_summary=True, select_initial_release=True) as scanner:
            live = scanner.scan(self.task, self.release)[0]
            cached = scanner.scan(self.task, self.release)[0]
        self.assertEqual(live["release_notes"], notes[:256] + "…")
        self.assertEqual(live["_summary_body"], notes[:350])
        self.assertTrue(live["_summary_body_truncated"])
        self.assertEqual(calls[-1].headers["If-None-Match"], '"notes"')
        self.assertEqual(cached, baseline[0])
        self.assertEqual(RequestCache.objects.get().payload, baseline)

    def test_summary_detail_fetch_uses_exact_tag_and_scopes_cache_to_credential(self):
        self.task.token_env = "TEST_SENTINEL_GITLAB_TOKEN"
        tag = "maintenance/v1"
        notes = "notes " * 85
        gitlab, calls = self.make_client(
            httpx.Response(200, json={"tag_name": tag, "description": notes}, headers={"ETag": '"notes"'}),
            httpx.Response(304),
            httpx.Response(200, json={"tag_name": "wrong", "description": notes}),
        )
        source = SourceClient(gitlab.client)
        args = {"max_chars": 300, "timeout_seconds": 5}
        with patch.dict(os.environ, {self.task.token_env: "token-one"}):
            self.assertEqual(source.release_summary_body(self.task, tag, **args), (notes[:300], True))
            self.assertEqual(source.release_summary_body(self.task, tag, **args), (notes[:300], True))
        with patch.dict(os.environ, {self.task.token_env: "token-two"}):
            with self.assertRaises(SourceError) as raised:
                source.release_summary_body(self.task, tag, **args)
            with self.assertRaisesRegex(SourceError, "timed out"):
                gitlab.release_summary_body(self.task, tag, max_chars=300, timeout_seconds=0)
        self.assertEqual(raised.exception.category, "parse")
        self.assertEqual({call.url.raw_path for call in calls}, {
            b"/prefix/api/v4/projects/group%2Fsubgroup%2Fproject/releases/maintenance%2Fv1",
        })
        self.assertEqual(calls[0].headers["PRIVATE-TOKEN"], "token-one")
        self.assertEqual(calls[1].headers["If-None-Match"], '"notes"')
        self.assertEqual(calls[2].headers["PRIVATE-TOKEN"], "token-two")
        self.assertNotIn("If-None-Match", calls[2].headers)
        self.assertLessEqual(calls[0].extensions["timeout"]["read"], 5)

    def test_pagination_middle_failure_limit_and_credential_scope(self):
        gitlab, requests = self.make_client(
            httpx.Response(200, json=[release("v2")], headers={"X-Next-Page": "2"}),
            httpx.Response(502),
            httpx.Response(200, json=[release("v2")], headers={"X-Next-Page": "2"}),
            httpx.Response(200, json=[release("v2")], headers={
                "Link": '<https://unrelated.example.test/api/v4/projects/723/releases?per_page=100&page=2>; rel="next"',
            }),
            httpx.Response(302, headers={"Location": "https://unrelated.example.test"}),
        )
        self.task.token_env = "TEST_SENTINEL_GITLAB_TOKEN"
        with patch.dict(os.environ, {self.task.token_env: "test-only-credential"}):
            with self.assertRaisesRegex(SourceError, "scan incomplete on page 2"):
                gitlab.scan(self.task, self.release)
            self.assertEqual(requests[1].url.params["page"], "2")
            with override_settings(GITLAB_MAX_PAGES=1), self.assertRaisesRegex(SourceError, "more than 1 pages"):
                gitlab.scan(self.task, self.release)
            with self.assertRaisesRegex(SourceError, "unexpected origin or endpoint"):
                gitlab.scan(self.task, self.release)
            with self.assertRaisesRegex(SourceError, "resource unavailable or moved"):
                gitlab.scan(self.task, self.commit)
        self.assertEqual(len(requests), 5)
        self.assertEqual({request.url.host for request in requests}, {"code.example.test"})

    def test_instance_rate_limit_is_durable_and_respects_latest_reset_header(self):
        now = datetime(2026, 11, 25, 8, tzinfo=UTC)
        later = now + timedelta(minutes=2)
        gitlab, requests = self.make_client(
            httpx.Response(429, headers={"Retry-After": "15", "RateLimit-Reset": str(int(later.timestamp()))}),
            httpx.Response(200, json=[]),
            now=lambda: now,
        )
        with self.assertRaises(SourceError) as raised:
            gitlab.scan(self.task, self.commit)
        self.assertEqual((raised.exception.category, raised.exception.retry_at), ("rate_limit", later))
        self.assertEqual(GitLabThrottle.objects.get(pk=INSTANCE).next_allowed_at, later)
        restarted = GitLabClient(gitlab.client, now=lambda: now)
        with self.assertRaisesRegex(SourceError, "deferred"):
            restarted.scan(self.task, self.tag)
        self.task.gitlab_api_url = "https://code.example.test/another/api/v4"
        self.assertEqual(restarted.scan(self.task, self.tag), [])
        self.assertEqual(len(requests), 2)
