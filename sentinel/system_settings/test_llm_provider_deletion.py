from django.contrib.auth import get_user_model
from django.db.models.signals import post_delete
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from sentinel.monitoring.configuration import delete_monitor_task
from sentinel.monitoring.models import (
    Delivery, Detection, MonitorTask, ObservedObject, ReleaseSummary, UpdateEvent, WebhookChannel,
)

from .models import LLMProvider


class LLMProviderDeletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("provider-delete-admin")
        cls.provider = cls.make_provider("fixture")
        cls.task = MonitorTask.objects.create(name="Repository", release_summary_provider=cls.provider)

    @staticmethod
    def make_provider(alias):
        return LLMProvider.objects.create(name=alias, alias=alias, base_url="http://localhost:8080/v1", model="sample")

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        self.detail = f"/api/v1/llm-providers/{self.provider.pk}/"
        self.client.force_login(self.admin)
        self.listing = reverse("admin:system_settings_llmprovider_changelist")
        self.delete_url = reverse("admin:system_settings_llmprovider_delete", args=[self.provider.pk])

    def test_api_protects_live_references_then_preserves_history_after_logical_deletion(self):
        other = MonitorTask.objects.create(name="Paused task", enabled=False, release_summary_provider=self.provider)
        now = timezone.now()
        detection = Detection.objects.create(task=self.task, kind=Detection.Kind.RELEASE)
        event = UpdateEvent.objects.create(
            detection=detection, task_name=self.task.name, repository="team/repo", kind=Detection.Kind.RELEASE,
            event_type=UpdateEvent.Type.RELEASE_PUBLISHED, new_value="v2", discovered_at=now,
        )
        summary = ReleaseSummary.objects.create(
            event=event, provider_id=self.provider.pk, provider_alias=self.provider.alias, model_name="model-snapshot",
            status=ReleaseSummary.Status.SUCCEEDED, text="Saved summary", deadline_at=now, finished_at=now,
        )
        channel = WebhookChannel.objects.create(name="fixture")
        delivery = Delivery.objects.create(
            event=event, channel=channel, status=Delivery.Status.SENT, payload=event.webhook_payload(),
        )
        observed = ObservedObject.objects.create(
            detection=detection, key="v2", value="v2", generation=1, first_seen_at=now, last_seen_at=now,
        )
        self.assertEqual(delete_monitor_task(self.task.pk), "deleted")

        response = self.api.delete(self.detail)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["detail"], "LLM 接入仍被监控任务引用，无法删除。")
        self.task.refresh_from_db()
        self.assertEqual(self.task.release_summary_provider_id, self.provider.pk)
        self.assertEqual(MonitorTask.objects.get(pk=other.pk).release_summary_provider_id, self.provider.pk)

        self.assertEqual(delete_monitor_task(other.pk), "deleted")
        task_before = MonitorTask.objects.values().get(pk=self.task.pk)
        objects = [(event, UpdateEvent), (summary, ReleaseSummary), (delivery, Delivery), (observed, ObservedObject)]
        history = [(row.pk, model, model.objects.values().get(pk=row.pk)) for row, model in objects]
        self.assertEqual(self.api.delete(self.detail).status_code, 204)
        self.assertEqual(self.api.get(self.detail).status_code, 404)
        self.assertEqual(MonitorTask.objects.values().get(pk=self.task.pk),
                         {**task_before, "release_summary_provider_id": None})
        self.assertIsNone(MonitorTask.objects.get(pk=other.pk).release_summary_provider_id)
        for pk, model, before in history:
            self.assertEqual(model.objects.values().get(pk=pk), before)

    def test_admin_single_delete_shows_confirmation_only_without_live_references(self):
        linked = self.client.get(self.delete_url)
        self.assertContains(linked, self.task.name)
        self.assertNotContains(linked, 'name="post" value="yes"')
        self.assertEqual(delete_monitor_task(self.task.pk), "deleted")
        confirmation = self.client.get(self.delete_url)
        self.assertContains(confirmation, 'name="post" value="yes"')
        self.task.refresh_from_db()
        self.assertEqual(self.task.release_summary_provider_id, self.provider.pk)
        self.assertRedirects(self.client.post(self.delete_url, {"post": "yes"}), self.listing)
        self.task.refresh_from_db()
        self.assertIsNone(self.task.release_summary_provider_id)

    def test_admin_bulk_delete_preserves_every_binding_when_any_provider_is_protected(self):
        protected = self.make_provider("protected")
        live = MonitorTask.objects.create(name="Protected task", release_summary_provider=protected)
        self.assertEqual(delete_monitor_task(self.task.pk), "deleted")
        chosen = {"action": "delete_selected", "_selected_action": [self.provider.pk, protected.pk]}
        blocked = self.client.post(self.listing, {**chosen, "post": "yes"})
        self.assertContains(blocked, live.name)
        self.assertNotContains(blocked, 'name="post" value="yes"')
        self.assertEqual(LLMProvider.objects.count(), 2)
        self.task.refresh_from_db()
        self.assertEqual(self.task.release_summary_provider_id, self.provider.pk)

        self.assertEqual(delete_monitor_task(live.pk), "deleted")
        self.assertContains(self.client.post(self.listing, {**chosen, "index": "0"}), 'name="post" value="yes"')
        self.assertRedirects(self.client.post(self.listing, {**chosen, "post": "yes"}), self.listing)
        self.assertFalse(LLMProvider.objects.exists())
        self.assertFalse(MonitorTask.objects.filter(release_summary_provider__isnull=False).exists())

    def test_api_failure_after_detach_rolls_back_the_detach_and_provider_delete(self):
        self.assertEqual(delete_monitor_task(self.task.pk), "deleted")

        def fail_after_delete(sender, instance, using, **kwargs):
            detached = MonitorTask.objects.using(using).get(pk=self.task.pk)
            self.assertIsNone(detached.release_summary_provider_id)
            raise RuntimeError("fixture post-delete failure")

        post_delete.connect(fail_after_delete, sender=LLMProvider)
        try:
            with self.assertRaisesMessage(RuntimeError, "fixture post-delete failure"):
                self.api.delete(self.detail)
        finally:
            post_delete.disconnect(fail_after_delete, sender=LLMProvider)
        self.task.refresh_from_db()
        self.assertEqual(self.task.release_summary_provider_id, self.provider.pk)
        self.assertTrue(LLMProvider.objects.filter(pk=self.provider.pk).exists())
