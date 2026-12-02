from unittest.mock import Mock

from django.test import TestCase

from sentinel.monitoring.checking import check_connection, check_task
from sentinel.monitoring.configuration import queue_connection_tests, save_task_configuration
from sentinel.monitoring.models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel
from sentinel.monitoring.web_versions import extract_versions


VERSION = Detection.Kind.VERSION
SITE = "https://downloads.example/current"
DIRECTORY = "https://downloads.example/packages/"
PAGE_RULES = {
    "pattern": r'Current: (?P<version>v[0-9.]+) (?P<url>[^\s<]+)',
    "strategy": "single", "strip_v": True, "include": "1.*", "exclude": "",
}
DIRECTORY_RULES = {
    "pattern": r"^tool-(?P<version>[0-9.]+)-[^/]+\.zip(?:\.asc)?$",
    "strategy": "all", "strip_v": False, "include": "", "exclude": "",
    "entry_include": "", "entry_exclude": "*.asc", "entry_type": "file",
}


class WebVersionFlowTests(TestCase):
    def task(self, source, url, rules, *, enabled=True, notify_on_first_check=True):
        task = MonitorTask(name="Project", source=source, web_url=url, enabled=enabled,
                           notify_on_first_check=notify_on_first_check)
        save_task_configuration(task, {VERSION: rules})
        task.channels.add(WebhookChannel.objects.create(name="Local", url_env="WEB_TEST_RECEIVER"))
        return task

    def test_current_version_tracks_consecutive_successes_and_keeps_state_on_failure(self):
        task = self.task("web", SITE, PAGE_RULES)
        collector = Mock()

        def check(text):
            collector.scan.side_effect = lambda snapshot, item: extract_versions(
                text, "https://downloads.example/landing/index.html", snapshot.source, item.rules,
            )
            check_task(task.pk, collector)
            return task.detections.get()

        empty = check("Current: v9.0 ../other")
        self.assertIsNotNone(empty.initialized_at)
        self.assertTrue(empty.first_check_completed)
        self.assertFalse(empty.last_error)
        self.assertEqual(empty.last_notice, "无符合条件版本")
        self.assertFalse(UpdateEvent.objects.exists())
        baseline = check("Current: v1.9 ../files/A")
        self.assertEqual(baseline.last_value["version"], "1.9")
        self.assertIsNotNone(baseline.initialized_at)
        unchanged = check("New formatting <div>Current: v1.9 ../files/A</div>")
        self.assertEqual(UpdateEvent.objects.count(), 1)

        failed = check("Login required")
        self.assertTrue(failed.last_error)
        self.assertEqual(failed.last_value, baseline.last_value)
        self.assertEqual(failed.last_success_at, unchanged.last_success_at)
        check("Current: v1.9 ./new-link")
        check("Current: v1.10 ../files/B")
        filtered = check("Current: v9.0 ../other")
        self.assertEqual(filtered.last_value["version"], "1.10")
        self.assertFalse(filtered.last_error)
        check("Current: v1.9 ../files/A")

        events = UpdateEvent.objects.order_by("discovered_at")
        self.assertEqual(list(events.values_list("event_type", "old_value", "new_value")),
                         [("version_discovered", "", "1.9"), ("version_changed", "1.9", "1.10"),
                          ("version_changed", "1.10", "1.9")])
        latest = events.last()
        self.assertEqual(latest.url, "https://downloads.example/files/A")
        self.assertEqual(latest.details["raw_versions"], ["v1.9"])
        self.assertEqual(latest.repository, SITE)
        self.assertIsNone(latest.upstream_at)
        self.assertEqual(Delivery.objects.count(), 3)
        self.assertEqual(Delivery.objects.get(event=latest).payload["source"], "web")

    def test_directory_uses_cumulative_identity_and_keeps_event_snapshots(self):
        task = self.task("directory", DIRECTORY, DIRECTORY_RULES)
        collector = Mock()

        def check(*links):
            html = "".join(f'<a href="{link}">download</a>' for link in links)
            collector.scan.side_effect = lambda snapshot, item: extract_versions(
                html, DIRECTORY, snapshot.source, item.rules,
            )
            check_task(task.pk, collector)

        check("tool-2.0-linux.zip.asc")
        self.assertIsNotNone(task.detections.get().initialized_at)
        self.assertEqual(task.detections.get().last_value["count"], 0)
        for _ in range(2):
            check("tool-2.0-linux.zip", "tool-2.0-mac.zip")
        self.assertEqual(UpdateEvent.objects.count(), 1)
        original = UpdateEvent.objects.get()
        self.assertEqual(len(original.details["links"]), 2)
        check("tool-2.0-mac.zip", "tool-2.0-linux.zip", "tool-2.0-win.zip")
        self.assertEqual(ObservedObject.objects.get(key="2.0").details["links"], [
            DIRECTORY + "tool-2.0-linux.zip", DIRECTORY + "tool-2.0-mac.zip", DIRECTORY + "tool-2.0-win.zip",
        ])
        check("tool-1.9-linux.zip")
        check("tool-2.0-linux.zip")
        check("tool-2.0-linux.zip", "tool-1.9-linux.zip")

        self.assertCountEqual(UpdateEvent.objects.values_list("event_type", "new_value"),
                              [("version_discovered", "2.0"), ("version_discovered", "1.9")])
        self.assertEqual(UpdateEvent.objects.get(pk=original.pk).details, original.details)
        self.assertEqual(Delivery.objects.get(event=original).payload["details"], original.details)

    def test_preview_truncation_is_isolated_from_formal_observation(self):
        task = self.task("directory", DIRECTORY, DIRECTORY_RULES, enabled=False)
        html = "".join(f'<a href="tool-1.{index}-linux.zip">x</a>' for index in range(12))
        collector = Mock()
        extracted = extract_versions(html, DIRECTORY, task.source, DIRECTORY_RULES)
        collector.preview.return_value = extracted
        queue_connection_tests([task.pk])
        check_connection(task.pk, collector)
        task.refresh_from_db()
        self.assertEqual(task.connection_status, MonitorTask.ConnectionStatus.OK)
        self.assertEqual(task.connection_preview["selected_count"], 12)
        self.assertEqual(len(task.connection_preview["selected"]), 10)
        self.assertTrue(task.connection_preview["truncated"])
        self.assertIsNone(task.detections.get().initialized_at)
        self.assertFalse(ObservedObject.objects.exists())
        self.assertFalse(Delivery.objects.exists())
        collector.scan.assert_not_called()

        task.enabled = True
        save_task_configuration(task, {VERSION: DIRECTORY_RULES})
        collector.scan.return_value = extracted
        check_task(task.pk, collector)
        self.assertEqual(ObservedObject.objects.count(), 12)
        first = UpdateEvent.objects.get()
        self.assertEqual((first.event_type, first.new_value), (UpdateEvent.Type.INITIAL_OBSERVATION, "1.11"))

    def test_website_all_notifies_the_highest_comparable_version_and_stores_other_values(self):
        rules = {**PAGE_RULES, "pattern": r"Version: (?P<version>\S+)", "strategy": "all", "include": ""}
        task = self.task("web", SITE, rules)
        text = "Version: v1.10.0 Version: nightly Version: v1.9.0"
        collector = Mock()
        collector.scan.side_effect = lambda snapshot, item: extract_versions(text, SITE, snapshot.source, item.rules)

        check_task(task.pk, collector)
        first = UpdateEvent.objects.get()
        self.assertEqual((first.event_type, first.new_value, first.url),
                         (UpdateEvent.Type.INITIAL_OBSERVATION, "1.10.0", SITE))
        self.assertCountEqual(ObservedObject.objects.values_list("value", flat=True), ["1.9.0", "1.10.0", "nightly"])
        check_task(task.pk, collector)
        self.assertEqual(UpdateEvent.objects.count(), 1)
        text += " Version: v1.11.0"
        check_task(task.pk, collector)
        self.assertEqual(UpdateEvent.objects.get(event_type=UpdateEvent.Type.VERSION_DISCOVERED).new_value, "1.11.0")

    def test_rules_change_expires_preview_and_rejects_old_results(self):
        task = self.task("web", SITE, PAGE_RULES, notify_on_first_check=False)
        collector = Mock()
        previous = extract_versions("Current: v1.9 ./A", SITE, task.source, PAGE_RULES)
        collector.scan.return_value = collector.preview.return_value = previous
        check_task(task.pk, collector)
        queue_connection_tests([task.pk])
        check_connection(task.pk, collector)
        task.refresh_from_db()
        self.assertEqual(task.connection_status, MonitorTask.ConnectionStatus.OK)
        task.name = "Renamed"
        save_task_configuration(task, {VERSION: PAGE_RULES})
        self.assertEqual(task.detections.get().generation, 1)
        self.assertTrue(MonitorTask.objects.get(pk=task.pk).connection_preview)

        queue_connection_tests([task.pk])
        changed_rules = {**PAGE_RULES, "pattern": r"Alternate: (?P<version>[0-9.]+)"}

        def change_source(snapshot, detection):
            save_task_configuration(task, {VERSION: changed_rules})
            return previous

        collector.preview.side_effect = change_source
        check_connection(task.pk, collector)
        task.refresh_from_db()
        self.assertEqual(task.connection_status, MonitorTask.ConnectionStatus.STALE)
        self.assertEqual(task.connection_preview, {})
        self.assertIsNotNone(task.connection_requested_at)
        self.assertIsNone(task.detections.get().initialized_at)
        self.assertEqual(task.detections.get().generation, 2)
        self.assertEqual(ObservedObject.objects.count(), 1)
        self.assertFalse(UpdateEvent.objects.exists())
