from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from ..delivery import enqueue_test
from ..models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel


class HistoryNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("history-admin")
        cls.reader = users.create_user("history-reader", is_staff=True)
        cls.reader.user_permissions.add(
            Permission.objects.get(content_type__app_label="monitoring", codename="view_detection"),
        )
        cls.first, cls.second = [MonitorTask.objects.create(name=name) for name in ("First", "Second")]
        cls.channel = WebhookChannel.objects.create(name="Fixture channel")
        cls.test_delivery = enqueue_test(cls.channel.pk)
        cls.now = timezone.now()
        cls.rows = [cls.create_history(task) for task in (cls.first, cls.second)]

    @classmethod
    def create_history(cls, task):
        item = Detection.objects.create(
            task=task, kind=Detection.Kind.TAG, initialized_at=cls.now, last_value={"sample": ["v1"]},
        )
        observation = ObservedObject.objects.create(
            detection=item, generation=1, key="v1", value="v1", first_seen_at=cls.now, last_seen_at=cls.now,
        )
        event = UpdateEvent.objects.create(
            detection=item, task_name=f"Original name for {task.name}", repository="owner/repo",
            kind=Detection.Kind.TAG, event_type=UpdateEvent.Type.TAG_CREATED, new_value="v2", discovered_at=cls.now,
        )
        delivery = Delivery.objects.create(channel=cls.channel, event=event, payload=event.webhook_payload())
        return {"detection": item, "observedobject": observation, "updateevent": event, "delivery": delivery}

    def test_task_scope_follows_relationships_and_all_deliveries_include_tests(self):
        self.client.force_login(self.admin)
        for model, instance in self.rows[0].items():
            with self.subTest(model=model):
                url = reverse(f"admin:monitoring_{model}_changelist")
                response = self.client.get(url, {"task": self.first.pk})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(list(response.context["cl"].result_list), [instance])

        deliveries = reverse("admin:monitoring_delivery_changelist")
        self.assertIn(self.test_delivery, self.client.get(deliveries).context["cl"].result_list)
        tests = self.client.get(deliveries, {"origin": "test"})
        self.assertEqual(list(tests.context["cl"].result_list), [self.test_delivery])
        self.assertContains(tests, "测试通知")
        Delivery.objects.exclude(pk=self.test_delivery.pk).delete()
        scoped = self.client.get(deliveries, {"task": self.first.pk})
        self.assertFalse(list(scoped.context["cl"].result_list))

    def test_single_rebaseline_is_post_only_csrf_checked_and_permission_limited(self):
        item = self.rows[0]["detection"]
        other = self.rows[1]["detection"]
        detail = reverse("admin:monitoring_detection_change", args=(item.pk,))
        action = reverse("admin:monitoring_detection_rebaseline", args=(item.pk,))

        self.client.force_login(self.reader)
        self.assertNotContains(self.client.get(detail), action)
        self.assertEqual(self.client.post(action).status_code, 403)
        item.refresh_from_db()
        self.assertEqual(item.initialized_at, self.now)

        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.admin)
        self.assertContains(protected.get(detail), action)
        self.assertEqual(protected.get(action).status_code, 405)
        self.assertEqual(protected.post(action).status_code, 403)
        token = protected.cookies["csrftoken"].value
        self.assertRedirects(protected.post(action, HTTP_X_CSRFTOKEN=token), detail)
        item.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNone(item.initialized_at)
        self.assertIsNone(item.last_value)
        self.assertEqual(item.generation, 2)
        self.assertEqual((other.initialized_at, other.generation), (self.now, 1))
        self.assertEqual(UpdateEvent.objects.count(), 2)
