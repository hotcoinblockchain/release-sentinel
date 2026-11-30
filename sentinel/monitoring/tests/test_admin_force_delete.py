from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from ..models import Delivery, MonitorTask, ObservedObject, QueueRecord, UpdateEvent, WebhookChannel


class AdminForceDeleteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("force-delete-admin")
        cls.task = MonitorTask.objects.create(name="Task with history", owner="team", repo="selected")
        cls.other_task = MonitorTask.objects.create(name=cls.task.name, owner="team", repo="other")
        cls.channel = WebhookChannel.objects.create(name="Shared channel")
        cls.task.channels.add(cls.channel)
        cls.other_task.channels.add(cls.channel)
        cls.detection = cls.task.detections.create(kind="tag")
        cls.other_detection = cls.other_task.detections.create(kind="tag")
        cls.event = cls.create_event(cls.detection)
        cls.other_event = cls.create_event(cls.other_detection)
        cls.delivery = Delivery.objects.create(event=cls.event, channel=cls.channel, status=Delivery.Status.RETRY, payload={})
        cls.other_delivery = Delivery.objects.create(event=cls.other_event, channel=cls.channel, payload={})
        cls.test_delivery = Delivery.objects.create(channel=cls.channel, payload={"event_type": "test"})
        cls.observation = ObservedObject.objects.create(
            detection=cls.detection, generation=1, key="v1", value="v1",
            first_seen_at=timezone.now(), last_seen_at=timezone.now(),
        )
        cls.queue_check = QueueRecord.objects.create(
            task=cls.task, object_name=cls.task.name, kind=QueueRecord.Kind.CHECK,
            status=QueueRecord.Status.RUNNING, revision=1,
        )
        cls.queue_delivery = QueueRecord.objects.create(
            task=cls.task, delivery=cls.delivery, object_name=cls.channel.name, kind=QueueRecord.Kind.RETRY_DELIVERY,
            status=QueueRecord.Status.RETRY, revision=1,
        )

    @staticmethod
    def create_event(detection):
        return UpdateEvent.objects.create(
            detection=detection, kind=detection.kind, event_type=UpdateEvent.Type.TAG_CREATED,
            task_name=detection.task.name, repository=detection.task.repository,
            new_value="v1", discovered_at=timezone.now(),
        )

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse("admin:monitoring_monitortask_force_delete")
        self.task_list_url = reverse("admin:monitoring_monitortask_changelist")

    def preview(self, *tasks):
        return self.client.post(self.url, {"task_id": [task.pk for task in tasks]})

    def confirm(self, response):
        return self.client.post(self.url, {"confirmation": response.context["confirmation"]})

    def assert_selected_history_exists(self):
        self.assertTrue(MonitorTask.objects.filter(pk=self.task.pk).exists())
        self.assertTrue(UpdateEvent.objects.filter(pk=self.event.pk).exists())
        self.assertTrue(Delivery.objects.filter(pk=self.delivery.pk).exists())

    def test_confirmation_deletes_only_selected_task_and_its_history(self):
        response = self.preview(self.task)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([task.pk for task in response.context["tasks"]], [self.task.pk])
        self.assertEqual(response.context["event_count"], 1)
        self.assertEqual(response.context["delivery_count"], 1)
        self.assert_selected_history_exists()

        self.assertRedirects(self.confirm(response), self.task_list_url)
        self.assertFalse(MonitorTask.objects.filter(pk=self.task.pk).exists())
        self.assertFalse(self.task.detections.exists())
        self.assertFalse(ObservedObject.objects.filter(pk=self.observation.pk).exists())
        self.assertFalse(UpdateEvent.objects.filter(pk=self.event.pk).exists())
        self.assertFalse(Delivery.objects.filter(pk=self.delivery.pk).exists())
        self.assertTrue(MonitorTask.objects.filter(pk=self.other_task.pk, channels=self.channel).exists())
        self.assertTrue(UpdateEvent.objects.filter(pk=self.other_event.pk).exists())
        self.assertEqual(Delivery.objects.filter(pk__in=[self.other_delivery.pk, self.test_delivery.pk]).count(), 2)
        for record in (self.queue_check, self.queue_delivery):
            record.refresh_from_db()
            self.assertEqual(record.status, QueueRecord.Status.CANCELED)
            self.assertIsNone(record.task_id)
            self.assertIsNone(record.delivery_id)

    def test_batch_confirmation_applies_to_each_selected_task(self):
        response = self.preview(self.task, self.other_task)
        self.assertEqual(response.status_code, 200)
        self.assertEqual({task.pk for task in response.context["tasks"]}, {self.task.pk, self.other_task.pk})
        self.assertEqual(response.context["event_count"], 2)
        self.assertEqual(response.context["delivery_count"], 2)

        self.assertRedirects(self.confirm(response), self.task_list_url)
        self.assertFalse(MonitorTask.objects.filter(pk__in=[self.task.pk, self.other_task.pk]).exists())
        self.assertFalse(UpdateEvent.objects.filter(pk__in=[self.event.pk, self.other_event.pk]).exists())
        self.assertTrue(Delivery.objects.filter(pk=self.test_delivery.pk).exists())

    def test_changed_associations_require_another_confirmation(self):
        preview = self.preview(self.task)
        new_event = self.create_event(self.detection)
        new_delivery = Delivery.objects.create(event=new_event, channel=self.channel, payload={})

        refreshed = self.confirm(preview)
        self.assertEqual(refreshed.status_code, 200)
        self.assertTrue(refreshed.context["selection_changed"])
        self.assertEqual(refreshed.context["event_count"], 2)
        self.assertEqual(refreshed.context["delivery_count"], 2)
        self.assert_selected_history_exists()

        self.assertRedirects(self.confirm(refreshed), self.task_list_url)
        self.assertFalse(UpdateEvent.objects.filter(pk=new_event.pk).exists())
        self.assertFalse(Delivery.objects.filter(pk=new_delivery.pk).exists())

    def test_confirmation_is_required_and_bound_to_requesting_user(self):
        self.assertEqual(self.client.get(self.url, {"task_id": self.task.pk}).status_code, 405)
        preview = self.preview(self.task)
        forged = preview.context["confirmation"] + "x"
        response = self.client.post(self.url, {"confirmation": forged})
        self.assertEqual(response.status_code, 400)
        other_admin = get_user_model().objects.create_superuser("another-force-delete-admin")
        self.client.force_login(other_admin)
        self.assertEqual(self.confirm(preview).status_code, 403)
        self.assert_selected_history_exists()

    def test_each_delete_permission_is_required(self):
        required = {"delete_monitortask", "delete_updateevent", "delete_delivery"}
        preview = self.preview(self.task)
        for missing in required:
            with self.subTest(missing=missing):
                staff = get_user_model().objects.create_user(f"no-{missing}", is_staff=True)
                staff.user_permissions.set(Permission.objects.filter(
                    content_type__app_label="monitoring", codename__in=required - {missing},
                ))
                self.client.force_login(staff)
                self.assertEqual(self.preview(self.task).status_code, 403)
                self.assertEqual(self.confirm(preview).status_code, 403)
        self.assert_selected_history_exists()

    def test_confirmation_rolls_back_related_deletes_on_failure(self):
        preview = self.preview(self.task)
        with patch("sentinel.monitoring.admin.MonitorTaskAdmin.delete_queryset", side_effect=RuntimeError("test rollback")):
            with self.assertRaisesRegex(RuntimeError, "test rollback"):
                self.confirm(preview)
        self.assert_selected_history_exists()
        self.queue_delivery.refresh_from_db()
        self.assertEqual(self.queue_delivery.status, QueueRecord.Status.RETRY)
        self.assertEqual(self.queue_delivery.delivery_id, self.delivery.pk)
