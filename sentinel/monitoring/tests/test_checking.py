from datetime import timedelta
from unittest.mock import Mock, patch

import httpx
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.utils import timezone

from sentinel.monitoring.checking import check_task
from sentinel.monitoring.configuration import queue_checks, rebaseline_detections, save_task_configuration
from sentinel.monitoring.github import GitHubClient, GitHubError
from sentinel.monitoring.models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel


COMMIT = Detection.Kind.COMMIT
RELEASE = Detection.Kind.RELEASE
TAG = Detection.Kind.TAG
RULES = {
    COMMIT: {"branch": "main"},
    RELEASE: {"include_prereleases": False},
    TAG: {"include": "", "exclude": ""},
}


def commit(sha):
    return {"sha": sha, "message": "Message", "url": "https://github.com/o/r/commit/abc", "upstream_at": None}


def release(release_id, tag, *, title="", prerelease=False, draft=False, upstream_at=None):
    return {
        "id": release_id, "tag": tag, "title": title, "draft": draft, "prerelease": prerelease,
        "url": f"https://github.com/o/r/releases/tag/{tag}",
        "upstream_at": (upstream_at or timezone.now()).isoformat(),
    }


def tag(name, sha):
    return {"name": name, "sha": sha}


class CheckTaskTests(TestCase):
    def setUp(self):
        first = WebhookChannel.objects.create(name="Enabled", url_env="HOOK_ONE")
        second = WebhookChannel.objects.create(name="Also enabled", url_env="HOOK_TWO")
        disabled = WebhookChannel.objects.create(name="Disabled", url_env="HOOK_THREE", enabled=False)
        self.task = MonitorTask(name="Project", owner="o", repo="r", notify_on_first_check=False)
        save_task_configuration(self.task, RULES)
        self.task.channels.add(first, second, disabled)
        self.results = {COMMIT: commit("a"), RELEASE: [release(11, "v2")], TAG: [tag("v2", "a")]}
        self.github = Mock()
        self.github.scan.side_effect = self.scan

    def scan(self, task, item):
        result = self.results[item.kind]
        if isinstance(result, GitHubError):
            raise result
        return result

    def check(self):
        check_task(self.task.pk, self.github)
        self.task.refresh_from_db()

    def item(self, kind):
        return self.task.detections.get(kind=kind)

    def test_baselines_and_changes_with_atomic_outbox(self):
        self.check()
        self.assertEqual(self.task.status, MonitorTask.Status.OK)
        self.assertTrue(all(self.item(kind).initialized_at for kind in RULES))
        self.assertEqual(ObservedObject.objects.count(), 3)
        self.check()
        self.assertFalse(UpdateEvent.objects.exists())

        self.results[COMMIT] = commit("b")
        self.results[RELEASE] += [
            release(15, "v1.1"), release(16, "v2.1"), release(17, "v3", prerelease=True),
            release(18, "v4", draft=True),
        ]
        self.results[TAG] += [tag("v2.1", "b")]
        self.check()
        self.check()
        self.assertCountEqual(
            UpdateEvent.objects.values_list("event_type", "new_value"),
            [("commit_head_changed", "b"), ("release_published", "v1.1"),
             ("release_published", "v2.1"), ("tag_created", "b")],
        )
        self.assertEqual(Delivery.objects.count(), 8)
        delivery = Delivery.objects.filter(event__kind=RELEASE).first()
        self.assertEqual(delivery.payload["event_id"], str(delivery.event_id))
        self.assertEqual(delivery.payload["repository"], "o/r")
        self.assertNotEqual(delivery.payload["upstream_at"], delivery.payload["discovered_at"])

        self.results[COMMIT] = commit("a")
        self.results[TAG] = [tag("v2.1", "c"), tag("v2", "a")]
        self.results[RELEASE] = [
            release(11, "v2", title="Changed"), release(15, "v1.1"), release(16, "v2.1"),
            release(17, "v3"), release(18, "v4", draft=True),
        ]
        self.check()
        self.assertEqual(UpdateEvent.objects.count(), 7)
        self.assertTrue(UpdateEvent.objects.filter(kind=COMMIT, old_value="b", new_value="a").exists())
        changed = UpdateEvent.objects.get(event_type="tag_target_changed")
        self.assertEqual((changed.details["tag"], changed.old_value, changed.new_value), ("v2.1", "b", "c"))
        self.assertIsNone(changed.upstream_at)
        self.assertTrue(UpdateEvent.objects.filter(event_type="release_published", new_value="v3").exists())

    def test_failure_preserves_state_and_other_items_keep_checking(self):
        self.check()
        baseline = self.item(COMMIT)
        self.results[COMMIT] = GitHubError("resource", "Branch unavailable")
        self.results[RELEASE].append(release(13, "v1"))
        self.results[TAG].append(tag("v1", "a"))
        self.check()
        self.assertEqual(self.task.status, MonitorTask.Status.PARTIAL)
        failed = self.item(COMMIT)
        self.assertEqual(failed.consecutive_failures, 1)
        self.assertEqual(failed.error_category, "resource")
        self.assertEqual(failed.last_error, "Branch unavailable")
        self.assertEqual(failed.last_value, baseline.last_value)
        self.assertEqual(failed.last_success_at, baseline.last_success_at)
        self.assertCountEqual(UpdateEvent.objects.values_list("kind", flat=True), [RELEASE, TAG])
        self.results[COMMIT] = commit("b")
        self.check()
        self.assertEqual(self.task.status, MonitorTask.Status.OK)
        self.assertEqual(self.item(COMMIT).consecutive_failures, 0)

    def test_github_release_page_limit_change_reschedules_and_keeps_observed_releases(self):
        self.check()
        baseline = self.item(RELEASE)
        self.assertTrue(baseline.first_check_completed)
        self.assertGreater(self.task.next_check_at, timezone.now())

        rules = {**RULES, RELEASE: {**RULES[RELEASE], "scan_pages": 3}}
        snapshot = self.task.schedule_revision
        save_task_configuration(self.task, rules)
        self.task.refresh_from_db()
        self.assertEqual(self.task.schedule_revision, snapshot)

        rules[RELEASE]["scan_pages"] = 1
        save_task_configuration(self.task, rules)
        self.task.refresh_from_db()
        resized = self.item(RELEASE)
        self.assertEqual(resized.rules["scan_pages"], 1)
        self.assertEqual(resized.revision, baseline.revision + 1)
        self.assertEqual(resized.generation, baseline.generation)
        self.assertEqual(resized.initialized_at, baseline.initialized_at)
        self.assertEqual(resized.last_value, baseline.last_value)
        self.assertEqual(self.task.schedule_revision, snapshot + 1)
        self.assertLessEqual(self.task.next_check_at, timezone.now())

        self.results[RELEASE] = [release(12, "v3")]
        self.check()
        self.results[RELEASE] = [release(11, "v2"), release(12, "v3")]
        self.check()
        self.assertEqual(list(UpdateEvent.objects.values_list("new_value", flat=True)), ["v3"])

    def test_github_releases_published_before_the_baseline_are_silently_backfilled(self):
        save_task_configuration(self.task, {RELEASE: {"include_prereleases": True}})
        self.check()
        baseline = self.item(RELEASE).initialized_at
        with patch("sentinel.monitoring.checking.timezone.now", return_value=baseline + timedelta(hours=1)):
            self.check()

        old = baseline - timedelta(days=180)
        historical_release = release(12, "v1.0.1-mrc7", upstream_at=old)
        historical_prerelease = release(13, "v1.0.2-rc1", prerelease=True, upstream_at=old)
        late_release = release(14, "v3", upstream_at=baseline + timedelta(minutes=30))
        baseline_releases = self.results[RELEASE]
        self.results[RELEASE] = [*baseline_releases, historical_release, historical_prerelease, late_release]
        with patch("sentinel.monitoring.checking.timezone.now", return_value=baseline + timedelta(hours=2)):
            self.check()

        events = UpdateEvent.objects.values_list("event_type", "new_value")
        self.assertCountEqual(events.all(), [("release_published", "v3")])
        self.assertEqual(Delivery.objects.count(), 2)
        self.assertCountEqual(
            ObservedObject.objects.values_list("value", flat=True), ["v2", "v1.0.1-mrc7", "v1.0.2-rc1", "v3"],
        )

        promoted = {**historical_prerelease, "prerelease": False}
        self.results[RELEASE] = [*baseline_releases, historical_release, promoted, late_release]
        with patch("sentinel.monitoring.checking.timezone.now", return_value=baseline + timedelta(hours=3)):
            self.check()
            self.check()
        self.assertCountEqual(events.all(), [("release_published", "v3"), ("release_published", "v1.0.2-rc1")])
        self.assertEqual(Delivery.objects.count(), 4)

    def test_scope_edits_preserve_other_baselines_and_history(self):
        two_checks = {COMMIT: RULES[COMMIT], RELEASE: RULES[RELEASE]}
        save_task_configuration(self.task, two_checks)
        self.check()
        commit_baseline, release_baseline = self.item(COMMIT), self.item(RELEASE)
        self.assertIsNone(self.item(TAG).initialized_at)

        save_task_configuration(self.task, RULES)
        self.check()
        self.assertIsNotNone(self.item(TAG).initialized_at)
        self.assertEqual(self.item(COMMIT).initialized_at, commit_baseline.initialized_at)
        self.assertEqual(self.item(RELEASE).initialized_at, release_baseline.initialized_at)

        self.task.name, self.task.interval_minutes, self.task.enabled = "Renamed", 20, False
        save_task_configuration(self.task, RULES)
        self.task.channels.clear()
        self.check()
        self.assertEqual(self.task.status, MonitorTask.Status.PAUSED)
        self.task.enabled = True
        save_task_configuration(self.task, two_checks)
        tag_baseline = self.item(TAG).initialized_at
        save_task_configuration(self.task, RULES)
        self.check()
        self.assertEqual(self.item(TAG).initialized_at, tag_baseline)
        self.assertEqual(self.item(COMMIT).initialized_at, commit_baseline.initialized_at)

        branch_rules = {**RULES, COMMIT: {"branch": "release/1"}}
        save_task_configuration(self.task, branch_rules)
        self.assertIsNone(self.item(COMMIT).initialized_at)
        self.assertEqual(self.item(RELEASE).initialized_at, release_baseline.initialized_at)
        self.results[COMMIT] = commit("c")
        self.check()
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertEqual(ObservedObject.objects.filter(detection__kind=COMMIT).count(), 2)

        rebaseline_detections([self.item(TAG).pk])
        self.assertIsNone(self.item(TAG).initialized_at)
        self.assertEqual(self.item(COMMIT).last_value["sha"], "c")

    def test_running_result_cannot_overwrite_new_source_or_clear_new_queue_request(self):
        self.check()
        queue_checks([self.task.pk])

        def reconfigure_during_scan(task, item):
            if item.kind == COMMIT:
                self.task.repo = "other"
                save_task_configuration(self.task, RULES)
                queue_checks([self.task.pk])
            return self.results[item.kind]

        self.github.scan.side_effect = reconfigure_during_scan
        self.check()
        self.assertEqual(self.task.repo, "other")
        self.assertEqual(self.task.status, MonitorTask.Status.PENDING)
        self.assertTrue(all(self.item(kind).initialized_at is None for kind in RULES))
        self.assertIsNotNone(self.task.check_requested_at)
        self.assertLessEqual(self.task.next_check_at, timezone.now())

        def requeue_during_scan(task, item):
            if item.kind == TAG:
                queue_checks([self.task.pk])
            return self.results[item.kind]

        self.github.scan.side_effect = requeue_during_scan
        self.check()
        self.assertEqual(self.task.status, MonitorTask.Status.OK)
        self.assertIsNotNone(self.task.check_requested_at)
        self.github.scan.side_effect = self.scan
        self.check()
        self.assertIsNone(self.task.check_requested_at)
        self.assertFalse(UpdateEvent.objects.exists())

    def test_empty_baseline_prerelease_promotion_and_tag_globs(self):
        rules = {RELEASE: {"include_prereleases": True}, TAG: {"include": "v*", "exclude": "*-rc*"}}
        save_task_configuration(self.task, rules)
        self.results[RELEASE] = []
        self.results[TAG] = []
        self.check()
        self.assertEqual(self.item(RELEASE).last_value["count"], 0)
        self.assertIsNotNone(self.item(TAG).initialized_at)

        self.results[RELEASE] = [release(18, "v3", prerelease=True)]
        self.results[TAG] = [tag("unrelated", "a"), tag("v3-rc1", "a"), tag("v3", "a")]
        self.check()
        self.results[RELEASE] = [release(18, "v3")]
        self.check()
        self.assertCountEqual(
            UpdateEvent.objects.values_list("event_type", flat=True),
            ["release_prereleased", "release_published", "tag_created"],
        )

    def test_state_and_events_rollback_if_outbox_cannot_be_saved(self):
        save_task_configuration(self.task, {COMMIT: RULES[COMMIT]})
        self.check()
        self.results[COMMIT] = commit("b")
        with patch.object(Delivery.objects, "bulk_create", side_effect=IntegrityError), self.assertRaises(IntegrityError):
            self.check()
        self.assertEqual(self.item(COMMIT).last_value["sha"], "a")
        self.assertFalse(UpdateEvent.objects.exists())
        self.check()
        self.assertEqual(UpdateEvent.objects.count(), 1)
        self.assertEqual(Delivery.objects.count(), 2)

    @override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
    def test_incomplete_page_and_bad_response_leave_valid_baseline(self):
        save_task_configuration(self.task, {TAG: RULES[TAG]})
        responses = [
            httpx.Response(200, json=[{"name": "v1", "commit": {"sha": "abc"}}], headers={"ETag": "old"}),
            httpx.Response(
                200, json=[{"name": "v2", "commit": {"sha": "def"}}],
                headers={"Link": '<https://api.github.com/repos/o/r/tags?per_page=100&page=2>; rel="next"'},
            ),
            httpx.Response(502),
            httpx.Response(200, json={"wrong": "shape"}, headers={"ETag": "invalid"}),
        ]
        with httpx.Client(transport=httpx.MockTransport(lambda request: responses.pop(0))) as client:
            github = GitHubClient(client)
            check_task(self.task.pk, github)
            valid = self.item(TAG)
            check_task(self.task.pk, github)
            partial = self.item(TAG)
            self.assertIn("incomplete on page 2", partial.last_error)
            check_task(self.task.pk, github)
            failed = self.item(TAG)
        self.assertEqual(failed.error_category, "parse")
        self.assertEqual(failed.last_value, valid.last_value)
        self.assertEqual(failed.last_success_at, valid.last_success_at)
        self.assertFalse(UpdateEvent.objects.exists())

    def test_rate_limit_sets_task_next_check(self):
        permitted_at = timezone.now() + timedelta(hours=2)
        self.results[RELEASE] = GitHubError("rate_limit", "Deferred", permitted_at)
        self.check()
        self.assertEqual(self.task.next_check_at, permitted_at)
