from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from sentinel.monitoring.models import Delivery, Detection, MonitorTask, WebhookChannel


class MonitoringAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.password = "monitor-admin-test-password"
        cls.user = get_user_model().objects.create_superuser("operator", password=cls.password)
        cls.channel = WebhookChannel.objects.create(name="Local receiver", url_env="MONITOR_TEST_WEBHOOK")

    def test_login_create_task_with_three_checks_and_queue_it(self):
        add_url = reverse("admin:monitoring_monitortask_add")
        login_url = reverse("admin:login")
        self.assertRedirects(self.client.get(add_url), f"{login_url}?next={add_url}")
        self.assertRedirects(self.client.post(add_url, {"name": "Anonymous"}), f"{login_url}?next={add_url}")
        self.assertFalse(MonitorTask.objects.exists())
        self.assertRedirects(self.client.post(login_url, {
            "username": self.user.username, "password": self.password, "next": add_url,
        }), add_url)

        task_data = {
            "name": "Monitor project", "software_group": "Tools", "github_url": "https://github.com/octocat/project",
            "enabled": "on", "interval_minutes": "15", "checks": ["commit", "release", "tag"],
            "include_prereleases": "on", "tag_include": "v*", "tag_exclude": "*-test",
            "channels": [self.channel.pk], "status": "ok",
        }
        response = self.client.post(add_url, task_data)
        self.assertFormError(response.context["adminform"].form, "commit_branch", "启用 Commit 时必须填写分支名称。")
        response = self.client.post(add_url, {**task_data, "commit_branch": "maintenance//1.x"})
        self.assertFormError(response.context["adminform"].form, "commit_branch", "请填写有效的 Git 分支名称。")
        self.assertFalse(MonitorTask.objects.exists())

        list_url = reverse("admin:monitoring_monitortask_changelist")
        self.assertRedirects(self.client.post(add_url, {**task_data, "commit_branch": "maintenance/1.x"}), list_url)
        task = MonitorTask.objects.get()
        self.assertEqual(dict(task.detections.values_list("kind", "rules")), {
            "commit": {"branch": "maintenance/1.x"},
            "release": {"include_prereleases": True},
            "tag": {"include": "v*", "exclude": "*-test"},
        })
        self.assertEqual(list(task.channels.all()), [self.channel])
        self.assertEqual(task.status, MonitorTask.Status.PENDING)
        self.assertIsNone(task.check_requested_at)

        for _ in range(2):
            response = self.client.post(list_url, {
                "action": "request_checks", ACTION_CHECKBOX_NAME: [task.pk],
            }, follow=True)
            self.assertContains(response, "1 个任务已排队。")
            self.assertContains(response, "已排队")
        task.refresh_from_db()
        self.assertIsNotNone(task.check_requested_at)
        self.assertEqual(task.status, MonitorTask.Status.PENDING)
        self.assertFalse(task.detections.filter(initialized_at__isnull=False).exists())

        change_url = reverse("admin:monitoring_monitortask_change", args=[task.pk])
        change_page = self.client.get(change_url)
        self.assertContains(change_page, "maintenance/1.x")
        inline = change_page.context["inline_admin_formsets"][0].formset
        hidden = {field.html_name: field.value() for field in inline.management_form}
        for inline_form in inline.forms:
            hidden.update({field.html_name: field.value() for field in inline_form.hidden_fields()})
        disabled_checks = {**task_data, **hidden, "checks": [], "commit_branch": "maintenance/1.x"}
        self.assertRedirects(self.client.post(change_url, disabled_checks), list_url)
        self.assertEqual(task.detections.count(), 3)
        self.assertFalse(task.detections.filter(enabled=True).exists())

    def test_rebaseline_action_affects_only_selected_detection(self):
        self.client.force_login(self.user)
        task = MonitorTask.objects.create(name="Project", owner="octocat", repo="project")
        checked_at = timezone.now()
        commit = task.detections.create(
            kind=Detection.Kind.COMMIT, rules={"branch": "main"}, initialized_at=checked_at, last_value={"sha": "a"},
        )
        release = task.detections.create(kind=Detection.Kind.RELEASE, initialized_at=checked_at, last_value={"count": 1})
        list_url = reverse("admin:monitoring_detection_changelist")
        response = self.client.post(list_url, {"action": "rebaseline", ACTION_CHECKBOX_NAME: [commit.pk]}, follow=True)
        self.assertContains(response, "已重置 1 个检测项。")
        commit.refresh_from_db()
        release.refresh_from_db()
        self.assertIsNone(commit.initialized_at)
        self.assertEqual(release.initialized_at, checked_at)
        self.assertEqual(release.last_value, {"count": 1})
        self.assertEqual(self.client.post(reverse("admin:monitoring_detection_change", args=[release.pk])).status_code, 403)

    def test_channel_test_and_failed_retry_queue_without_sending(self):
        self.client.force_login(self.user)
        channel_list = reverse("admin:monitoring_webhookchannel_changelist")
        response = self.client.post(channel_list, {
            "action": "queue_test_messages", ACTION_CHECKBOX_NAME: [self.channel.pk],
        }, follow=True)
        self.assertContains(response, "1 条测试通知已排队。")
        delivery = Delivery.objects.get()
        self.assertIsNone(delivery.event_id)
        self.assertEqual(delivery.attempts, 0)
        pending_status = delivery.status
        Delivery.objects.filter(pk=delivery.pk).update(status=Delivery.Status.FAILED, attempts=4)

        delivery_list = reverse("admin:monitoring_delivery_changelist")
        response = self.client.post(delivery_list, {
            "action": "queue_failed_deliveries", ACTION_CHECKBOX_NAME: [delivery.pk],
        }, follow=True)
        self.assertContains(response, "1 条失败通知已排队补发。")
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, pending_status)
        self.assertEqual(delivery.attempts, 4)
        self.assertEqual(delivery.manual_retries, 1)
