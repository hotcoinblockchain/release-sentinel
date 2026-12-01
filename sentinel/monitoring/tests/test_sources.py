from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import httpx
from django.test import TestCase, override_settings
from django.utils import timezone

from sentinel.monitoring.checking import check_connection, check_task
from sentinel.monitoring.configuration import queue_connection_tests, save_task_configuration
from sentinel.monitoring.executor import run_cycle
from sentinel.monitoring.git_remote import GitRemoteClient
from sentinel.monitoring.models import Delivery, Detection, GitLabThrottle, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel
from sentinel.monitoring.source_errors import SourceError
from sentinel.monitoring.sources import SourceClient


COMMIT = Detection.Kind.COMMIT
RELEASE = Detection.Kind.RELEASE
TAG = Detection.Kind.TAG
FIRST = "a" * 40
SECOND = "b" * 40
BEFORE = datetime(2026, 1, 1, tzinfo=UTC)
AFTER = BEFORE + timedelta(days=1)
GITLAB_URL = "https://gitlab.example/team/api/v4"
GIT_URL = "https://git.example/team/repo.git"
COMMIT_AND_TAG = {COMMIT: {"branch": "stable/1"}, TAG: {"include": "", "exclude": ""}}
GITLAB_RULES = {**COMMIT_AND_TAG, RELEASE: {"include": "v*", "exclude": "*-rc*"}}


def commit_result(oid=FIRST):
    return {"sha": oid, "message": "", "url": "", "upstream_at": None}


def gitlab_release(tag, released_at=BEFORE, **fields):
    return {"tag_name": tag, "name": tag, "released_at": released_at.isoformat(), **fields}


def gitlab_tag(name, raw_oid, target_oid=FIRST):
    return {"name": name, "target": raw_oid, "commit": {"id": target_oid}}


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
class SourceFlowTests(TestCase):
    def task(self, source, rules, **fields):
        settings = {
            MonitorTask.Source.GITHUB: {"owner": "team", "repo": "repo"},
            MonitorTask.Source.GITLAB: {"gitlab_api_url": GITLAB_URL, "gitlab_project": "team/project"},
            MonitorTask.Source.GIT: {"git_remote_url": GIT_URL},
        }
        task = MonitorTask(**{"name": source, "source": source, "notify_on_first_check": False, **settings[source], **fields})
        save_task_configuration(task, rules)
        return task

    def test_gitlab_qualifies_future_release_on_304_without_duplicating_other_events(self):
        task = self.task(MonitorTask.Source.GITLAB, GITLAB_RULES)
        channel = WebhookChannel.objects.create(name="Receiver", url_env="SOURCE_WEBHOOK")
        task.channels.add(channel)
        changed = False
        validations = []

        def respond(request):
            path = request.url.path
            if "/branches/" in path:
                self.assertTrue(request.url.raw_path.endswith(b"/branches/stable%2F1"))
                payload = {"commit": {"id": SECOND if changed else FIRST}}
                kind = "commit"
            elif path.endswith("/releases"):
                payload = [
                    gitlab_release("v3", name="New title" if changed else "v3"),
                    gitlab_release("v4", AFTER, upcoming_release=True),
                ]
                if changed:
                    payload.extend([gitlab_release("v1.1"), gitlab_release("v5-rc1")])
                kind = "release"
            else:
                self.assertTrue(path.endswith("/repository/tags"))
                payload = [gitlab_tag("v3", "d" * 40 if changed else "c" * 40)]
                if changed:
                    payload.append(gitlab_tag("v1.1", SECOND, SECOND))
                kind = "tag"
            etag = f'"{kind}-{int(changed)}"'
            if request.headers.get("If-None-Match") == etag:
                validations.append(kind)
                return httpx.Response(304)
            return httpx.Response(200, json=payload, headers={"ETag": etag})

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            collector = SourceClient(http)
            with patch("sentinel.monitoring.checking.timezone.now", return_value=BEFORE):
                check_task(task.pk, collector)
                self.assertEqual(task.detections.filter(initialized_at=BEFORE).count(), 3)
                self.assertEqual(UpdateEvent.objects.count(), 0)
                self.assertEqual(ObservedObject.objects.get(key="v4").details["phase"], "scheduled")

                changed = True
                check_task(task.pk, collector)
            self.assertEqual(ObservedObject.objects.get(detection__kind=TAG, key="v3").details["raw_oid"],
                             "d" * 40)
            self.assertCountEqual(UpdateEvent.objects.values_list("event_type", flat=True), [
                "commit_head_changed", "release_published", "tag_created",
            ])
            with patch("sentinel.monitoring.checking.timezone.now", return_value=AFTER):
                check_task(task.pk, SourceClient(http))
                self.assertCountEqual(validations, ["commit", "release", "tag"])
                check_task(task.pk, SourceClient(http))

        self.assertCountEqual(UpdateEvent.objects.filter(kind=RELEASE).values_list("new_value", flat=True),
                              ["v1.1", "v4"])
        event = UpdateEvent.objects.get(new_value="v4")
        self.assertEqual((event.upstream_at, event.discovered_at), (AFTER, AFTER))
        self.assertEqual(event.repository, f"{GITLAB_URL}/projects/team%2Fproject")
        self.assertEqual(event.source, "gitlab")
        self.assertEqual(Delivery.objects.get(event=event).payload["source"], "gitlab")
        self.assertEqual(Delivery.objects.count(), 4)

    def test_git_runtime_rejects_release_and_preserves_good_baselines_on_error(self):
        with self.assertRaisesMessage(ValueError, "仅支持 Commit 和 Tag"):
            self.task(MonitorTask.Source.GIT, GITLAB_RULES)

        task = self.task(MonitorTask.Source.GIT, COMMIT_AND_TAG)
        collector = GitRemoteClient()

        def refs(args, env, cwd):
            if "--heads" in args:
                return f"{FIRST}\trefs/heads/stable/1\n".encode(), b"", 0
            return b"", b"", 0

        with patch.object(collector, "_run", side_effect=refs):
            check_task(task.pk, collector)
        self.assertEqual(task.detections.get(kind=TAG).last_value, {"count": 0, "sample": []})
        old_head = task.detections.get(kind=COMMIT).last_value
        invalid = task.detections.create(kind=RELEASE)

        def changed_refs(args, env, cwd):
            if "--heads" in args:
                return b"", b"", 2
            return f"{SECOND}\trefs/tags/v2\n".encode(), b"", 0

        with patch.object(collector, "_run", side_effect=changed_refs):
            check_task(task.pk, collector)
        task.refresh_from_db()
        invalid.refresh_from_db()
        self.assertEqual(task.status, MonitorTask.Status.PARTIAL)
        self.assertEqual(invalid.error_category, "configuration")
        self.assertIsNone(invalid.initialized_at)
        self.assertEqual(task.detections.get(kind=COMMIT).last_value, old_head)
        event = UpdateEvent.objects.get()
        self.assertEqual((event.event_type, event.new_value, event.url, event.repository),
                         ("tag_created", SECOND, "", GIT_URL))

    def test_switching_sources_retains_history_and_discards_old_in_flight_results(self):
        task = self.task(MonitorTask.Source.GITLAB, COMMIT_AND_TAG)
        task.channels.add(WebhookChannel.objects.create(name="Receiver", url_env="SOURCE_WEBHOOK"))
        collector = Mock()
        collector.scan.side_effect = lambda task, item: commit_result() if item.kind == COMMIT else []
        check_task(task.pk, collector)
        collector.scan.side_effect = lambda task, item: commit_result(SECOND) if item.kind == COMMIT else []
        check_task(task.pk, collector)
        prior = UpdateEvent.objects.get()
        pending = Delivery.objects.get().payload

        def switch_during_scan(snapshot, item):
            if item.kind == COMMIT:
                task.source = MonitorTask.Source.GIT
                task.git_remote_url = GIT_URL
                save_task_configuration(task, COMMIT_AND_TAG)
                return commit_result()
            return [gitlab_tag("other", FIRST)]

        collector.scan.side_effect = switch_during_scan
        check_task(task.pk, collector)
        self.assertFalse(task.detections.filter(initialized_at__isnull=False).exists())
        self.assertEqual(ObservedObject.objects.filter(detection__task=task, generation=1).count(), 2)
        self.assertEqual(UpdateEvent.objects.count(), 1)
        collector.scan.side_effect = lambda task, item: commit_result() if item.kind == COMMIT else []
        check_task(task.pk, collector)
        self.assertEqual(Delivery.objects.get().payload, pending)
        prior.refresh_from_db()
        self.assertEqual((prior.source, prior.repository), ("gitlab", f"{GITLAB_URL}/projects/team%2Fproject"))
        self.assertEqual(task.detections.filter(initialized_at__isnull=False, generation=2).count(), 2)

    def test_worker_limits_only_the_affected_gitlab_instance(self):
        one_tag = {TAG: COMMIT_AND_TAG[TAG]}
        limited = self.task("gitlab", one_tag, gitlab_project="team/limited")
        waiting = self.task("gitlab", one_tag, gitlab_project="team/waiting")
        other_host = self.task("gitlab", one_tag, gitlab_api_url="https://other.example/api/v4")
        github = self.task("github", one_tag)
        git = self.task("git", one_tag)
        urls = []

        def respond(request):
            urls.append(str(request.url))
            if request.url.host == "gitlab.example":
                return httpx.Response(429, headers={"Retry-After": "7200"})
            return httpx.Response(200, json=[])

        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as http,
            patch.object(GitRemoteClient, "_run", return_value=(b"", b"", 0)),
        ):
            run_cycle(SourceClient(http), http)
        self.assertEqual(len(urls), 3)
        self.assertFalse(any("waiting" in url for url in urls))
        self.assertEqual(limited.detections.get().error_category, "rate_limit")
        limited.refresh_from_db()
        resume = GitLabThrottle.objects.get(pk=GITLAB_URL).next_allowed_at
        self.assertEqual(limited.next_check_at, resume)
        self.assertGreater(resume, timezone.now() + timedelta(hours=1))
        self.assertIsNone(waiting.detections.get().initialized_at)
        for completed in (other_host, github, git):
            self.assertIsNotNone(completed.detections.get().initialized_at)

    def test_connection_results_are_independent_and_new_requests_survive_in_flight(self):
        task = self.task("gitlab", COMMIT_AND_TAG, enabled=False)
        collector = Mock()
        queue_connection_tests([task.pk])

        def requeue(snapshot, item):
            if item.kind == COMMIT:
                queue_connection_tests([task.pk])
                return commit_result()
            return []

        collector.scan.side_effect = requeue
        check_connection(task.pk, collector)
        task.refresh_from_db()
        self.assertIsNotNone(task.connection_requested_at)
        self.assertEqual(task.connection_status, MonitorTask.ConnectionStatus.UNTESTED)
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(204))) as http:
            collector.scan.side_effect = lambda task, item: commit_result() if item.kind == COMMIT else []
            run_cycle(collector, http)
            task.refresh_from_db()
            self.assertIsNone(task.connection_requested_at)
            self.assertEqual(task.connection_status, MonitorTask.ConnectionStatus.OK)
            self.assertIsNotNone(task.connection_checked_at)
            queue_connection_tests([task.pk])
            collector.scan.side_effect = SourceError("authorization", "Permission denied")
            run_cycle(collector, http)

        task.refresh_from_db()
        self.assertEqual(task.connection_status, MonitorTask.ConnectionStatus.FAILED)
        self.assertIn("authorization", task.connection_error)
        self.assertEqual(task.status, MonitorTask.Status.PAUSED)
        self.assertFalse(task.detections.filter(initialized_at__isnull=False).exists())
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())
