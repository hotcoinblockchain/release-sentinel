from datetime import timedelta
from io import StringIO
from uuid import uuid4

from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from ..models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel
from ..roles import OPERATOR_GROUP, READ_ONLY_GROUP


class RuntimeDeletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("init_roles", stdout=StringIO())
        users = get_user_model().objects
        cls.admin = users.create_superuser("runtime-delete-admin")
        cls.operator = users.create_user("runtime-delete-operator", is_staff=True)
        cls.operator.groups.add(Group.objects.get(name=OPERATOR_GROUP))
        cls.reader = users.create_user("runtime-delete-reader", is_staff=True)
        cls.reader.groups.add(Group.objects.get(name=READ_ONLY_GROUP))
        cls.task = MonitorTask.objects.create(name="Tracked", owner="team", repo="project")
        cls.channel = WebhookChannel.objects.create(name="Target")

    def setUp(self):
        self.client.force_login(self.admin)

    def detail(self, obj, action="delete"):
        return reverse(f"admin:monitoring_{obj._meta.model_name}_{action}", args=[obj.pk])

    def bulk_delete(self, *objects, confirm=False):
        return self.client.post(reverse(f"admin:monitoring_{objects[0]._meta.model_name}_changelist"), {
            "action": "delete_selected", ACTION_CHECKBOX_NAME: [obj.pk for obj in objects],
            **({"post": "yes"} if confirm else {"index": "0"}),
        })

    def event(self, detection, *, value="v1", incident_id=None):
        kind = UpdateEvent.Type.SOURCE_FAILED if incident_id else UpdateEvent.Type.TAG_CREATED
        return UpdateEvent.objects.create(
            detection=detection, task_name=self.task.name, repository=self.task.repository,
            kind=detection.kind, event_type=kind, incident_id=incident_id,
            new_value=value, discovered_at=timezone.now(),
        )

    def delivery(self, status, event=None):
        return Delivery.objects.create(channel=self.channel, payload={}, status=status, event=event)

    def test_detection_detail_removes_owned_baseline_and_refreshes_parent(self):
        now = timezone.now()
        next_check = now + timedelta(hours=1)
        self.task.status = MonitorTask.Status.PARTIAL
        self.task.next_check_at = next_check
        self.task.check_requested_at = now
        self.task.connection_checked_at = now
        self.task.connection_requested_at = now
        self.task.connection_status = MonitorTask.ConnectionStatus.FAILED
        self.task.connection_error = "Old connection error"
        self.task.connection_preview = {"old": True}
        self.task.schedule_revision = 3
        self.task.save()
        removed = self.task.detections.create(kind=Detection.Kind.TAG, consecutive_failures=2)
        survivor = self.task.detections.create(
            kind=Detection.Kind.COMMIT, initialized_at=now, last_value={"sha": "abc"},
        )
        baseline = ObservedObject.objects.create(
            detection=removed, generation=1, key="v1", value="abc", first_seen_at=now, last_seen_at=now,
        )
        # A staff user granted delete only for detections can remove their owned baselines.
        self.reader.user_permissions.add(Permission.objects.get(codename="delete_detection"))
        self.client.force_login(self.reader)
        self.assertContains(self.client.get(self.detail(removed, "change")), self.detail(removed))
        confirmation = self.client.get(self.detail(removed))
        self.assertFalse(confirmation.context["perms_lacking"])
        self.assertFalse(confirmation.context["protected"])
        self.assertTrue(ObservedObject.objects.filter(pk=baseline.pk).exists())
        self.assertEqual(self.client.post(self.detail(removed), {"post": "yes"}).status_code, 302)
        self.assertFalse(Detection.objects.filter(pk=removed.pk).exists())
        self.assertFalse(ObservedObject.objects.filter(pk=baseline.pk).exists())
        self.task.refresh_from_db()
        survivor.refresh_from_db()
        self.assertEqual(survivor.last_value, {"sha": "abc"})
        self.assertEqual(self.task.status, MonitorTask.Status.OK)
        self.assertEqual(self.task.schedule_revision, 4)
        self.assertLess(self.task.next_check_at, next_check)
        self.assertEqual(self.task.connection_status, MonitorTask.ConnectionStatus.UNTESTED)
        self.assertIsNone(self.task.connection_checked_at)
        self.assertEqual(self.task.connection_error, "")
        self.assertEqual(self.task.connection_preview, {})
        self.assertTrue(self.task.enabled)
        self.assertEqual(self.task.check_requested_at, now)
        self.assertEqual(self.task.connection_requested_at, now)

    def test_deleting_last_web_detection_expires_preview_without_pausing_task(self):
        now = timezone.now()
        task = MonitorTask.objects.create(
            name="Web preview", source=MonitorTask.Source.WEB, web_url="https://example.test/downloads",
            connection_checked_at=now, connection_status=MonitorTask.ConnectionStatus.OK,
            connection_preview={"selected_count": 1}, status=MonitorTask.Status.OK,
        )
        item = task.detections.create(kind=Detection.Kind.VERSION, initialized_at=now)

        self.assertEqual(self.bulk_delete(item, confirm=True).status_code, 302)
        task.refresh_from_db()
        self.assertTrue(task.enabled)
        self.assertEqual(task.status, MonitorTask.Status.PENDING)
        self.assertEqual(task.connection_status, MonitorTask.ConnectionStatus.STALE)
        self.assertEqual(task.connection_preview, {})

    def test_disabled_detection_removal_preserves_parent_schedule_and_connection(self):
        now = timezone.now()
        self.task.next_check_at = now
        self.task.connection_checked_at = now
        self.task.connection_status = MonitorTask.ConnectionStatus.OK
        self.task.schedule_revision = 4
        self.task.save()
        disabled = self.task.detections.create(kind=Detection.Kind.TAG, enabled=False)

        self.assertEqual(self.bulk_delete(disabled, confirm=True).status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual(self.task.schedule_revision, 4)
        self.assertEqual(self.task.next_check_at, now)
        self.assertEqual(self.task.connection_checked_at, now)
        self.assertEqual(self.task.connection_status, MonitorTask.ConnectionStatus.OK)

    def test_detection_referenced_by_event_blocks_entire_batch(self):
        protected = self.task.detections.create(kind=Detection.Kind.TAG)
        eligible = self.task.detections.create(kind=Detection.Kind.RELEASE)
        event = self.event(protected)

        for response in (self.bulk_delete(protected, eligible), self.bulk_delete(protected, eligible, confirm=True)):
            self.assertFalse(response.context["perms_lacking"])
            self.assertContains(response, str(event))
        self.assertEqual(self.task.detections.count(), 2)

    def test_event_with_reference_or_active_incident_blocks_entire_batch(self):
        incident_id = uuid4()
        detection = self.task.detections.create(kind=Detection.Kind.TAG, incident_id=incident_id)
        active = self.event(detection, value="active", incident_id=incident_id)
        referenced = self.event(detection, value="referenced")
        eligible = self.event(detection, value="eligible")
        delivery = self.delivery(Delivery.Status.SENT, event=referenced)

        blocked = self.bulk_delete(active, referenced, eligible, confirm=True)
        self.assertFalse(blocked.context["perms_lacking"])
        self.assertContains(blocked, "故障周期仍在进行")
        self.assertContains(blocked, str(delivery))
        self.assertEqual(UpdateEvent.objects.count(), 3)

        detection.incident_id = None
        detection.save(update_fields=["incident_id"])
        self.assertEqual(self.client.post(self.detail(active), {"post": "yes"}).status_code, 302)
        self.assertFalse(UpdateEvent.objects.filter(pk=active.pk).exists())

    def test_active_queue_and_active_incident_deliveries_block_entire_batch(self):
        incident_id = uuid4()
        detection = self.task.detections.create(kind=Detection.Kind.TAG, incident_id=incident_id)
        event = self.event(detection, incident_id=incident_id)
        pending = self.delivery(Delivery.Status.PENDING)
        retry = self.delivery(Delivery.Status.RETRY)
        fault = self.delivery(Delivery.Status.FAILED, event=event)
        eligible = self.delivery(Delivery.Status.SENT)

        blocked = self.bulk_delete(pending, retry, fault, eligible, confirm=True)
        protected = blocked.context["protected"]
        self.assertIn(f"{pending}（投递仍待处理或重试）", protected)
        self.assertIn(f"{retry}（投递仍待处理或重试）", protected)
        self.assertIn(f"{fault}（故障周期仍在进行）", protected)
        self.assertEqual(Delivery.objects.count(), 4)

        detection.incident_id = None
        detection.save(update_fields=["incident_id"])
        self.assertEqual(self.bulk_delete(fault, eligible, confirm=True).status_code, 302)
        self.assertSetEqual(set(Delivery.objects.values_list("pk", flat=True)), {pending.pk, retry.pk})
        self.assertTrue(UpdateEvent.objects.filter(pk=event.pk).exists())

    def test_users_without_delete_permissions_cannot_delete_runtime_records(self):
        detection = self.task.detections.create(kind=Detection.Kind.TAG)
        event = self.event(detection)
        delivery = self.delivery(Delivery.Status.SENT)
        for user in (self.operator, self.reader):
            self.client.force_login(user)
            for obj in (detection, event, delivery):
                with self.subTest(user=user, obj=obj):
                    self.assertEqual(self.client.post(self.detail(obj), {"post": "yes"}).status_code, 403)
                    self.bulk_delete(obj, confirm=True)
                    self.assertTrue(type(obj).objects.filter(pk=obj.pk).exists())
