from datetime import timedelta
from unittest.mock import Mock, patch

import httpx
from django.test import TestCase, override_settings
from django.utils import timezone

from sentinel.monitoring.checking import check_connection, check_task
from sentinel.monitoring.configuration import queue_checks, queue_connection_tests, save_task_configuration, set_tasks_enabled
from sentinel.monitoring.delivery import process_due
from sentinel.monitoring.models import Delivery, Detection, GitHubRateLimit, MonitorTask, QueueRecord, UpdateEvent, WebhookChannel
from sentinel.monitoring.source_errors import SourceError
from sentinel.monitoring.sources import SourceClient
from sentinel.monitoring.web_versions import extract_versions


COMMIT = Detection.Kind.COMMIT
TAG = Detection.Kind.TAG
VERSION = Detection.Kind.VERSION
RULES = {COMMIT: {"branch": "main"}, TAG: {"include": "", "exclude": ""}}
FAILED, RECOVERED = UpdateEvent.Type.SOURCE_FAILED, UpdateEvent.Type.SOURCE_RECOVERED
FIRST, SECOND = "a" * 40, "b" * 40


def head(sha=FIRST):
    return {"sha": sha, "url": "", "message": "", "upstream_at": None}


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
class HealthAlertTests(TestCase):
    def setUp(self):
        self.task = MonitorTask(name="Project", owner="team", repo="project", failure_alerts_enabled=True,
                                failure_threshold=2, notify_on_first_check=False)
        save_task_configuration(self.task, RULES)
        self.channel = WebhookChannel.objects.create(name="Local", url_env="ALERT_TEST_URL")
        self.task.channels.add(self.channel)

    def collector(self, commit):
        def scan(task, detection):
            if detection.kind == TAG:
                return []
            if isinstance(commit, SourceError):
                raise commit
            return head(commit)

        return Mock(scan=Mock(side_effect=scan))

    def test_threshold_is_per_detection_and_recovers_after_pause_and_restart(self):
        error = SourceError("network", "Source unavailable")
        check_task(self.task.pk, self.collector(error))
        self.assertFalse(UpdateEvent.objects.exists())
        check_task(self.task.pk, self.collector(error))
        fault = UpdateEvent.objects.get()
        self.assertEqual(fault.event_type, FAILED)
        self.assertFalse(fault.details["initialized"])
        self.assertIsNotNone(fault.incident_id)
        self.assertIsNone(fault.webhook_payload()["new_value"])
        self.assertEqual(self.task.detections.get(kind=TAG).consecutive_failures, 0)

        check_task(self.task.pk, self.collector(error))
        set_tasks_enabled([self.task.pk], False)
        check_task(self.task.pk, self.collector(FIRST))
        queue_connection_tests([self.task.pk])
        check_connection(self.task.pk, self.collector(FIRST))
        self.assertEqual(UpdateEvent.objects.count(), 1)
        self.assertEqual(self.task.detections.get(kind=COMMIT).alert_failure_count, 3)
        self.assertEqual(self.task.detections.get(kind=COMMIT).incident_id, fault.incident_id)

        set_tasks_enabled([self.task.pk], True)
        check_task(self.task.pk, self.collector(FIRST))
        check_task(self.task.pk, self.collector(FIRST))
        recovery = UpdateEvent.objects.get(event_type=RECOVERED)
        self.assertEqual(recovery.incident_id, fault.incident_id)
        self.assertEqual(recovery.details["first_failed_at"], fault.details["first_failed_at"])
        self.assertEqual(recovery.details["consecutive_failures"], 3)
        self.assertIsNone(self.task.detections.get(kind=COMMIT).incident_id)
        self.assertCountEqual(Delivery.objects.values_list("event__event_type", flat=True), [FAILED, RECOVERED])

    def test_http_cooldown_keeps_healthy_baseline_and_resumes_same_request_with_304(self):
        self.task.failure_threshold = 1
        save_task_configuration(self.task, RULES)
        responses = [
            httpx.Response(200, json={"sha": FIRST}, headers={"ETag": '"head"'}),
            httpx.Response(200, json=[]),
            httpx.Response(429, headers={"Retry-After": "3600"}),
            httpx.Response(304),
            httpx.Response(200, json=[]),
        ]
        conditionals = []

        def respond(request):
            conditionals.append(request.headers.get("If-None-Match"))
            return responses.pop(0)

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            check_task(self.task.pk, SourceClient(http))
            initialized_at = self.task.detections.get(kind=COMMIT).initialized_at
            queue_checks([self.task.pk])
            record = QueueRecord.objects.get()
            check_task(self.task.pk, SourceClient(http))
            check_task(self.task.pk, SourceClient(http))
            commit = self.task.detections.get(kind=COMMIT)
            self.assertEqual(commit.consecutive_failures, 0)
            self.assertEqual(commit.initialized_at, initialized_at)
            self.assertEqual(self.task.detections.get(kind=TAG).consecutive_failures, 0)
            self.assertEqual(len(conditionals), 3)
            record.refresh_from_db()
            self.task.refresh_from_db()
            self.assertEqual(record.status, QueueRecord.Status.PENDING)
            self.assertIsNotNone(self.task.check_requested_at)
            self.assertEqual(record.available_at, self.task.next_check_at)
            self.assertEqual(record.available_at, GitHubRateLimit.objects.get().next_allowed_at)
            GitHubRateLimit.objects.update(next_allowed_at=timezone.now() - timedelta(seconds=1))
            check_task(self.task.pk, SourceClient(http))
        self.assertEqual(conditionals[3], '"head"')
        record.refresh_from_db()
        self.assertEqual(record.status, QueueRecord.Status.SUCCEEDED)
        self.assertIsNone(record.available_at)
        self.assertFalse(UpdateEvent.objects.exists())

    def test_filter_empty_recovers_without_a_false_version_and_short_failure_stays_quiet(self):
        task = MonitorTask(name="Website", source="web", web_url="https://example.org", failure_alerts_enabled=True, failure_threshold=2)
        rules = {"pattern": r"Version (?P<version>[.0-9]+)", "include": "1.*", "strategy": "single"}
        save_task_configuration(task, {VERSION: rules})
        collector = Mock()
        failed = SourceError("parse", "No version")
        empty = extract_versions("Version 2.0", task.web_url, "web", rules)
        collector.scan.side_effect = [failed, empty, failed, failed, empty]
        for _ in range(2):
            check_task(task.pk, collector)
        self.assertFalse(UpdateEvent.objects.exists())
        for _ in range(3):
            check_task(task.pk, collector)
        item = task.detections.get()
        self.assertEqual(item.last_notice, "无符合条件版本")
        self.assertIsNotNone(item.initialized_at)
        self.assertTrue(item.first_check_completed)
        self.assertEqual(item.consecutive_failures, 0)
        self.assertCountEqual(UpdateEvent.objects.values_list("event_type", flat=True), [FAILED, RECOVERED])

    def test_disabling_alerts_and_changing_scope_cancel_only_unfinished_alert_delivery(self):
        check_task(self.task.pk, self.collector(FIRST))
        check_task(self.task.pk, self.collector(SECOND))
        error = SourceError("network", "Unavailable")
        for _ in range(2):
            check_task(self.task.pk, self.collector(error))
        old_incident = self.task.detections.get(kind=COMMIT).incident_id
        self.task.failure_alerts_enabled = False
        save_task_configuration(self.task, RULES)

        fault = Delivery.objects.get(event__event_type=FAILED)
        self.assertEqual(fault.status, Delivery.Status.CANCELED)
        self.assertIn("停用", fault.last_error)
        self.assertEqual(Delivery.objects.get(event__event_type="commit_head_changed").status, Delivery.Status.PENDING)
        self.task.failure_alerts_enabled = True
        save_task_configuration(self.task, RULES)
        check_task(self.task.pk, self.collector(error))
        self.assertEqual(UpdateEvent.objects.filter(event_type=FAILED).count(), 1)
        check_task(self.task.pk, self.collector(error))
        current = UpdateEvent.objects.filter(event_type=FAILED).latest("discovered_at")
        self.assertNotEqual(current.incident_id, old_incident)

        self.task.repo = "different"
        save_task_configuration(self.task, RULES)
        self.assertEqual(Delivery.objects.get(event=current).status, Delivery.Status.CANCELED)
        check_task(self.task.pk, self.collector(SECOND))
        self.assertFalse(UpdateEvent.objects.filter(event_type=RECOVERED).exists())

    @patch.dict("os.environ", {"ALERT_TEST_URL": "https://receiver.example/notifications"})
    def test_failed_delivery_cannot_create_recursive_health_events(self):
        error = SourceError("network", "Source unavailable")
        check_task(self.task.pk, self.collector(error))
        check_task(self.task.pk, self.collector(error))
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(403))) as http:
            process_due(http, 10)
        self.assertEqual(Delivery.objects.get().status, Delivery.Status.FAILED)
        self.assertEqual(UpdateEvent.objects.get().event_type, FAILED)
        self.assertEqual(self.task.detections.get(kind=COMMIT).alert_failure_count, 2)
