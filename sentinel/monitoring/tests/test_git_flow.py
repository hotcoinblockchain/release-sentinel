from unittest.mock import patch

from django.test import TestCase

from ..checking import check_task
from ..configuration import save_task_configuration
from ..git_remote import GitRemoteClient
from ..models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel


class GitTagFlowTests(TestCase):
    def test_annotated_object_history_and_target_change_use_distinct_values(self):
        task = MonitorTask(
            name="Git project", source=MonitorTask.Source.GIT,
            git_remote_url="https://git.example.org/team/project.git",
        )
        save_task_configuration(task, {Detection.Kind.TAG: {}})
        task.channels.add(WebhookChannel.objects.create(name="Hook", url_env="TEST_GIT_WEBHOOK"))
        item = task.detections.get()
        client = GitRemoteClient()
        raw = "a" * 40
        next_raw = "b" * 40
        target = "c" * 40
        next_target = "d" * 40
        retargeted_raw = "e" * 40

        def payload(tag_oid, target_oid):
            return f"{tag_oid}\trefs/tags/v1\n{target_oid}\trefs/tags/v1^{{}}\n".encode()

        responses = [
            payload(raw, target), payload(next_raw, target), payload(retargeted_raw, next_target), b"invalid",
        ]
        with patch.object(client, "_run", side_effect=[(body, b"", 0) for body in responses]):
            check_task(task.pk, client)
            check_task(task.pk, client)
            observation = ObservedObject.objects.get(detection=item)
            self.assertEqual((observation.details["raw_oid"], observation.value), (next_raw, target))
            first = UpdateEvent.objects.get()
            self.assertEqual((first.event_type, first.new_value, first.details["sha"], first.details["raw_oid"]),
                             (UpdateEvent.Type.INITIAL_OBSERVATION, "v1", target, raw))
            self.assertEqual(Delivery.objects.count(), 1)

            check_task(task.pk, client)
            update = UpdateEvent.objects.get(event_type=UpdateEvent.Type.TAG_TARGET_CHANGED)
            self.assertEqual((update.old_value, update.new_value, update.url), (target, next_target, ""))
            self.assertEqual(update.details["raw_oid"], retargeted_raw)
            self.assertIsNone(Delivery.objects.get(event=update).payload["details_url"])

            item.refresh_from_db()
            last_value = item.last_value
            check_task(task.pk, client)
        item.refresh_from_db()
        observation.refresh_from_db()
        self.assertEqual(item.last_value, last_value)
        self.assertEqual(item.error_category, "parse")
        self.assertEqual(observation.value, next_target)
        self.assertEqual(UpdateEvent.objects.count(), 2)
