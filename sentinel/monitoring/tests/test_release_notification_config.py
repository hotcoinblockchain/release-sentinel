import json

from django.test import TestCase
from django.utils import timezone

from sentinel.system_settings.backup_tasks import export_task_rows, restore_task_rows

from ..admin import MonitorTaskForm
from ..configuration import save_task_configuration
from ..models import Detection, MonitorTask, ObservedObject
from ..task_config_io import TaskConfigError, apply_task_configs, export_task_configs, parse_task_configs
from .test_task_config_io import config


class ReleaseNotificationConfigTests(TestCase):
    def test_display_settings_round_trip_with_task_json_and_backup(self):
        rules = {"include_prereleases": True, "notify_release_title": False, "notify_release_notes": True}
        document = config(detections={"release": rules})
        self.assertEqual(apply_task_configs(json.dumps(document), MonitorTaskForm), 1)
        detection = Detection.objects.get()
        self.assertEqual(detection.rules, rules)
        self.assertEqual(parse_task_configs(export_task_configs(MonitorTask.objects.all()))[0]["detections"],
                         {"release": {**rules, "scan_pages": 3}})

        rows = export_task_rows()
        MonitorTask.objects.all().delete()
        self.assertEqual(restore_task_rows(rows, {}, {}), 1)
        self.assertEqual(Detection.objects.get().rules, rules)

        invalid = config(detections={"release": {**rules, "notify_release_notes": "false"}})
        with self.assertRaisesMessage(TaskConfigError, "notify_release_notes"):
            apply_task_configs(json.dumps(invalid), MonitorTaskForm)

    def test_changing_only_alert_details_preserves_baseline_and_schedule(self):
        task = MonitorTask(name="repo", owner="team", repo="project")
        eligible = {"include_prereleases": False}
        save_task_configuration(task, {"release": eligible})
        item = task.detections.get()
        established = timezone.now()
        item.initialized_at = established
        item.last_value = {"count": 1, "sample": ["v1"]}
        item.save(update_fields=("initialized_at", "last_value"))
        observation = ObservedObject.objects.create(
            detection=item, generation=item.generation, key="1", value="v1",
            first_seen_at=established, last_seen_at=established,
        )
        original_schedule = (task.next_check_at, task.schedule_revision)

        display = {"notify_release_title": False, "notify_release_notes": False}
        save_task_configuration(task, {"release": {**eligible, **display}})
        task.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(item.rules, {**eligible, **display})
        self.assertEqual(item.initialized_at, established)
        self.assertEqual((item.generation, item.revision), (1, 0))
        self.assertEqual((task.next_check_at, task.schedule_revision), original_schedule)
        self.assertTrue(ObservedObject.objects.filter(pk=observation.pk, generation=item.generation).exists())

        save_task_configuration(task, {"release": {**display, "include_prereleases": True}})
        item.refresh_from_db()
        self.assertEqual(item.generation, 2)
        self.assertIsNone(item.initialized_at)
