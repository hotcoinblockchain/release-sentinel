from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import formats, timezone

from sentinel.monitoring.models import Delivery, MonitorTask, QueueRecord, WebhookChannel
from sentinel.monitoring.source_errors import SourceError


class QueueAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("queue-admin")
        cls.task_viewer = users.create_user("queue-task-viewer", is_staff=True)
        cls.task_viewer.user_permissions.add(Permission.objects.get(codename="view_monitortask"))
        cls.channel_editor = users.create_user("queue-channel-editor", is_staff=True)
        cls.channel_editor.user_permissions.add(Permission.objects.get(codename="change_webhookchannel"))
        cls.task = MonitorTask.objects.create(name="Example task", owner="octocat", repo="example")
        cls.channel = WebhookChannel.objects.create(name="Example receiver")

    def setUp(self):
        self.url = reverse("admin:monitoring_queuerecord_changelist")
        self.client.force_login(self.admin)

    def action(self, model, operation, *ids):
        return self.client.post(reverse(f"admin:monitoring_{model}_changelist"), {
            "action": operation, "index": "0", ACTION_CHECKBOX_NAME: ids,
        }, follow=True)

    def assert_batch_link(self, response, rows, expected_message):
        batch_id = rows[0].batch_id
        self.assertTrue(all(row.batch_id == batch_id for row in rows))
        url = reverse("admin:monitoring_queuerecord_changelist", query={"batch": batch_id})
        self.assertContains(response, f'href="{url}">{expected_message}</a>')
        records = self.client.get(url)
        self.assertContains(records, "全部记录")
        self.assertQuerySetEqual(records.context["cl"].queryset, rows, ordered=False)

    def test_four_operation_messages_link_to_their_batch_only(self):
        another = MonitorTask.objects.create(name="Other task", owner="octocat", repo="another")
        previous = QueueRecord.objects.create(kind=QueueRecord.Kind.CHECK, object_name="Previous task")
        failed = Delivery.objects.create(channel=self.channel, status=Delivery.Status.FAILED, payload={})

        actions = (
            (
                QueueRecord.Kind.CHECK, "monitortask", "request_checks", (self.task.pk, another.pk),
                "2 个任务已排队。",
            ),
            (
                QueueRecord.Kind.CONNECTION_TEST, "monitortask", "request_connection_tests", (self.task.pk,),
                "1 个任务的连接测试已排队。",
            ),
            (
                QueueRecord.Kind.TEST_NOTIFICATION, "webhookchannel", "queue_test_messages", (self.channel.pk,),
                "1 条测试通知已排队。",
            ),
            (
                QueueRecord.Kind.RETRY_DELIVERY, "delivery", "queue_failed_deliveries", (failed.pk,),
                "1 条失败通知已排队补发。",
            ),
        )
        for kind, model, operation, ids, expected_message in actions:
            with self.subTest(kind=kind):
                response = self.action(model, operation, *ids)
                rows = list(QueueRecord.objects.filter(kind=kind).exclude(pk=previous.pk))
                self.assertEqual(len(rows), len(ids))
                self.assert_batch_link(response, rows, expected_message)

    def test_list_and_detail_follow_source_permissions_and_escape_error_text(self):
        task_record = QueueRecord.objects.create(
            kind=QueueRecord.Kind.CHECK, task=self.task, object_name=self.task.name,
            status=QueueRecord.Status.FAILED, result="Check incomplete", error="<script>error</script>",
        )
        delivery = Delivery.objects.create(channel=self.channel, payload={})
        notification_record = QueueRecord.objects.create(
            kind=QueueRecord.Kind.TEST_NOTIFICATION, delivery=delivery, object_name=self.channel.name,
        )
        task_detail = reverse("admin:monitoring_queuerecord_change", args=(task_record.pk,))
        notification_detail = reverse("admin:monitoring_queuerecord_change", args=(notification_record.pk,))

        self.client.force_login(self.task_viewer)
        page = self.client.get(self.url)
        self.assertContains(page, self.task.name)
        self.assertContains(page, "&lt;script&gt;error&lt;/script&gt;")
        self.assertNotContains(page, self.channel.name)
        self.assertEqual(self.client.get(notification_detail).status_code, 302)
        detail = self.client.get(task_detail)
        self.assertContains(detail, "Check incomplete")
        self.assertContains(
            detail, reverse("admin:monitoring_monitortask_change", args=(self.task.pk,)) + "#task-runtime",
        )
        self.assertEqual(self.client.post(task_detail, {"status": "succeeded"}).status_code, 403)
        self.assertEqual(self.client.get(self.url, {"batch": "invalid"}).context["cl"].result_count, 0)

        self.client.force_login(self.channel_editor)
        page = self.client.get(self.url)
        self.assertContains(page, self.channel.name)
        self.assertNotContains(page, self.task.name)
        detail = self.client.get(notification_detail)
        self.assertNotContains(detail, reverse("admin:monitoring_delivery_change", args=(delivery.pk,)))

    def test_task_viewer_can_see_rate_limit_reason_and_when_check_can_resume(self):
        available = timezone.now() + timedelta(minutes=10)
        reason = "GitHub 主要额度已用完"
        record = QueueRecord.objects.create(
            kind=QueueRecord.Kind.CHECK, task=self.task, object_name=self.task.name,
            available_at=available, result=reason,
        )
        expected_time = formats.date_format(timezone.localtime(available, settings.SYSTEM_TIME_ZONE), "DATETIME_FORMAT")
        self.client.force_login(self.task_viewer)

        queue_list = self.client.get(self.url)
        self.assertContains(queue_list, "限流等待")
        detail = self.client.get(reverse("admin:monitoring_queuerecord_change", args=(record.pk,)))
        for response in (queue_list, detail):
            self.assertContains(response, reason)
            self.assertContains(response, expected_time)

        wait = SourceError("rate_limit", reason, available, skipped=True)
        with patch("sentinel.monitoring.admin.github_rate_deferral", return_value=wait):
            task_runtime = self.client.get(reverse("admin:monitoring_monitortask_change", args=(self.task.pk,)))
        self.assertContains(task_runtime, "GitHub 限流等待")
        self.assertContains(task_runtime, reason)
        self.assertContains(task_runtime, expected_time)
