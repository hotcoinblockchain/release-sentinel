from io import StringIO

from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from ..models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel
from ..roles import OPERATOR_GROUP, READ_ONLY_GROUP


class ConfigurationDeletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("init_roles", stdout=StringIO())
        user_model = get_user_model()
        cls.admin = user_model.objects.create_superuser("delete-admin")
        cls.operator = user_model.objects.create_user("delete-operator", is_staff=True)
        cls.operator.groups.add(Group.objects.get(name=OPERATOR_GROUP))
        cls.reader = user_model.objects.create_user("delete-reader", is_staff=True)
        cls.reader.groups.add(Group.objects.get(name=READ_ONLY_GROUP))

    def setUp(self):
        self.client.force_login(self.admin)

    def delete_url(self, obj):
        return reverse(f"admin:monitoring_{obj._meta.model_name}_delete", args=[obj.pk])

    def bulk_delete(self, *objects, confirm=False):
        url = reverse(f"admin:monitoring_{objects[0]._meta.model_name}_changelist")
        return self.client.post(url, {
            "action": "delete_selected", ACTION_CHECKBOX_NAME: [obj.pk for obj in objects],
            **({"post": "yes"} if confirm else {"index": "0"}),
        })

    def test_task_detail_deletes_owned_baseline_only_after_confirmation(self):
        task = MonitorTask.objects.create(name="Delete test task", owner="team", repo="project")
        now = timezone.now()
        detection = task.detections.create(kind="tag", initialized_at=now)
        observed = ObservedObject.objects.create(
            detection=detection, generation=1, key="v1", value="v1", first_seen_at=now, last_seen_at=now,
        )
        detail = self.client.get(reverse("admin:monitoring_monitortask_change", args=[task.pk]))
        self.assertContains(detail, self.delete_url(task))
        confirmation = self.client.get(self.delete_url(task))
        self.assertFalse(confirmation.context["perms_lacking"])
        self.assertFalse(confirmation.context["protected"])
        self.assertContains(confirmation, "确认删除")
        self.assertContains(confirmation, 'name="post" value="yes"')
        self.assertTrue(MonitorTask.objects.filter(pk=task.pk).exists())
        response = self.client.post(self.delete_url(task), {"post": "yes"})
        self.assertRedirects(response, reverse("admin:monitoring_monitortask_changelist"))
        self.assertFalse(MonitorTask.objects.filter(pk=task.pk).exists())
        self.assertFalse(Detection.objects.filter(pk=detection.pk).exists())
        self.assertFalse(ObservedObject.objects.filter(pk=observed.pk).exists())

    def test_task_history_blocks_both_delete_paths_and_bulk_has_no_partial_delete(self):
        clean = MonitorTask.objects.create(name="Clean task", owner="team", repo="clean")
        tracked = MonitorTask.objects.create(name="Task with history", owner="team", repo="tracked")
        detection = tracked.detections.create(kind="tag")
        event = UpdateEvent.objects.create(
            detection=detection, kind="tag", event_type="tag_created", task_name=tracked.name,
            repository="team/tracked", new_value="v1", discovered_at=timezone.now(),
        )

        for response in (
            self.client.get(self.delete_url(tracked)),
            self.client.post(self.delete_url(tracked), {"post": "yes"}),
            self.bulk_delete(tracked),
            self.bulk_delete(tracked, clean, confirm=True),
        ):
            self.assertFalse(response.context["perms_lacking"])
            self.assertContains(response, "监控任务受删除保护")
            self.assertContains(response, "返回监控任务")
            self.assertContains(response, str(event))
            self.assertNotContains(response, 'name="post" value="yes"')
        self.assertContains(
            self.bulk_delete(tracked), f'{reverse("admin:monitoring_updateevent_changelist")}?task={tracked.pk}',
        )
        self.assertEqual(MonitorTask.objects.filter(pk__in=[clean.pk, tracked.pk]).count(), 2)
        self.assertTrue(UpdateEvent.objects.filter(pk=event.pk).exists())
        confirmation = self.bulk_delete(clean)
        self.assertFalse(confirmation.context["protected"])
        self.assertContains(confirmation, "确认删除")
        self.assertContains(confirmation, 'name="post" value="yes"')
        self.assertEqual(self.bulk_delete(clean, confirm=True).status_code, 302)
        self.assertFalse(MonitorTask.objects.filter(pk=clean.pk).exists())

    def test_channel_task_binding_or_delivery_blocks_delete_but_unused_default_can_go(self):
        default = WebhookChannel.objects.create(name="Unused default", is_default=True)
        bound = WebhookChannel.objects.create(name="Bound channel")
        sent = WebhookChannel.objects.create(name="Channel with delivery")
        task = MonitorTask.objects.create(name="Task using channel", owner="team", repo="project")
        task.channels.add(bound)
        delivery = Delivery.objects.create(channel=sent, status="sent", payload={"event_type": "test"})

        detail = self.client.get(reverse("admin:monitoring_webhookchannel_change", args=[bound.pk]))
        self.assertContains(detail, self.delete_url(bound))
        self.assertContains(self.client.post(self.delete_url(bound), {"post": "yes"}), task.name)
        blocked = self.bulk_delete(default, bound, sent, confirm=True)
        self.assertContains(blocked, task.name)
        self.assertTrue(any("投递记录" in entry for entry in blocked.context["protected"]))
        self.assertTrue(task.channels.filter(pk=bound.pk).exists())
        self.assertTrue(Delivery.objects.filter(pk=delivery.pk, channel=sent).exists())
        self.assertTrue(WebhookChannel.objects.get(pk=default.pk).is_default)

        self.assertFalse(self.bulk_delete(default).context["protected"])
        self.assertEqual(self.bulk_delete(default, confirm=True).status_code, 302)
        self.assertFalse(WebhookChannel.objects.filter(is_default=True).exists())
        standalone = WebhookChannel.objects.create(name="Standalone channel")
        self.assertEqual(self.client.post(self.delete_url(standalone), {"post": "yes"}).status_code, 302)
        self.assertFalse(WebhookChannel.objects.filter(pk=standalone.pk).exists())

    def test_operator_and_reader_cannot_delete(self):
        task = MonitorTask.objects.create(name="Protected by permission", owner="team", repo="project")
        channel = WebhookChannel.objects.create(name="Protected by permission")
        for user in (self.operator, self.reader):
            with self.subTest(user=user):
                self.client.force_login(user)
                for obj in (task, channel):
                    self.assertEqual(self.client.post(self.delete_url(obj), {"post": "yes"}).status_code, 403)
                self.bulk_delete(task, confirm=True)
                self.assertTrue(MonitorTask.objects.filter(pk=task.pk).exists())
                self.assertTrue(WebhookChannel.objects.filter(pk=channel.pk).exists())
