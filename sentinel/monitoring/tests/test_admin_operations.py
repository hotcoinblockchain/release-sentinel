from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from sentinel.monitoring.models import (
    CredentialReference, Delivery, Detection, GitHubThrottle, MonitorTask, UpdateEvent, WebhookChannel, WorkerHeartbeat,
)
from sentinel.monitoring.roles import OPERATOR_GROUP, READ_ONLY_GROUP


class OperationsAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("init_roles", stdout=StringIO())
        user_model = get_user_model()
        cls.admin = user_model.objects.create_superuser("operations-admin")
        cls.operator = user_model.objects.create_user("operations-operator", is_staff=True)
        cls.operator.groups.add(Group.objects.get(name=OPERATOR_GROUP))
        cls.reader = user_model.objects.create_user("operations-reader", is_staff=True)
        cls.reader.groups.add(Group.objects.get(name=READ_ONLY_GROUP))
        cls.task = MonitorTask.objects.create(name="Tracked project", owner="octocat", repo="project")
        cls.checked_at = timezone.now()
        cls.detection = Detection.objects.create(
            task=cls.task, kind=Detection.Kind.TAG, initialized_at=cls.checked_at, last_value={"count": 1},
        )
        cls.channel = WebhookChannel.objects.create(name="Local receiver", url_env="WEBHOOK_MISSING_FOR_TEST")
        cls.failed_delivery = Delivery.objects.create(
            channel=cls.channel, status=Delivery.Status.FAILED, attempts=4, payload={"event_type": "version_changed"},
        )

    def action(self, model, operation, *ids):
        return self.client.post(reverse(f"admin:monitoring_{model}_changelist"), {
            "action": operation, ACTION_CHECKBOX_NAME: ids,
        }, follow=True)

    def test_initialize_roles_twice_without_removing_custom_permissions_or_assigning_staff(self):
        custom_user = get_user_model().objects.create_user("existing-staff", is_staff=True)
        custom = Permission.objects.get(content_type__app_label="monitoring", codename="view_webhookchannel")
        custom_user.user_permissions.add(custom)
        group = Group.objects.get(name=READ_ONLY_GROUP)
        group.permissions.add(custom)
        expected = set(group.permissions.values_list("pk", flat=True))

        for _ in range(2):
            call_command("init_roles", stdout=StringIO())
        self.assertEqual(set(group.permissions.values_list("pk", flat=True)), expected)
        self.assertEqual(list(custom_user.user_permissions.all()), [custom])
        self.assertFalse(custom_user.groups.exists())
        self.assertFalse(custom_user.is_superuser)

    def test_operator_runtime_actions_preserve_baseline_and_reject_direct_configuration(self):
        self.client.force_login(self.operator)
        page = self.client.get(reverse("admin:monitoring_monitortask_change", args=[self.task.pk]))
        self.assertContains(page, self.task.name)

        self.assertContains(self.action("monitortask", "pause_tasks", self.task.pk), "已暂停 1 个任务")
        self.task.refresh_from_db()
        self.assertFalse(self.task.enabled)
        self.assertContains(self.action("monitortask", "request_connection_tests", self.task.pk), "连接测试已排队")
        self.assertContains(self.action("monitortask", "enable_tasks", self.task.pk), "已启用 1 个任务")
        self.assertContains(self.action("monitortask", "request_checks", self.task.pk), "任务已排队")
        self.assertContains(self.action("delivery", "queue_failed_deliveries", self.failed_delivery.pk), "已排队补发")

        task_edit = reverse("admin:monitoring_monitortask_change", args=[self.task.pk])
        self.assertEqual(self.client.post(task_edit, {"name": "Forged change"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("admin:monitoring_monitortask_add"), {}).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:monitoring_credentialreference_changelist")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:auth_user_changelist")).status_code, 403)
        self.action("detection", "rebaseline", self.detection.pk)
        self.action("monitortask", "export_task_configs", self.task.pk)

        self.task.refresh_from_db()
        self.detection.refresh_from_db()
        self.failed_delivery.refresh_from_db()
        self.assertEqual(self.task.name, "Tracked project")
        self.assertTrue(self.task.enabled)
        self.assertIsNotNone(self.task.check_requested_at)
        self.assertIsNotNone(self.task.connection_requested_at)
        self.assertEqual(self.detection.initialized_at, self.checked_at)
        self.assertEqual(self.detection.last_value, {"count": 1})
        self.assertEqual(self.failed_delivery.manual_retries, 1)

    def test_reader_forged_actions_have_no_side_effects(self):
        self.client.force_login(self.reader)
        self.assertContains(self.client.get(reverse("admin:monitoring_monitortask_changelist")), self.task.name)
        for operation in ("pause_tasks", "request_checks", "request_connection_tests", "export_task_configs"):
            with self.subTest(operation=operation):
                self.action("monitortask", operation, self.task.pk)
        self.action("delivery", "queue_failed_deliveries", self.failed_delivery.pk)
        self.action("detection", "rebaseline", self.detection.pk)
        self.assertEqual(self.action("webhookchannel", "queue_test_messages", self.channel.pk).status_code, 403)

        self.task.refresh_from_db()
        self.failed_delivery.refresh_from_db()
        self.detection.refresh_from_db()
        self.assertTrue(self.task.enabled)
        self.assertIsNone(self.task.check_requested_at)
        self.assertIsNone(self.task.connection_requested_at)
        self.assertEqual(self.failed_delivery.status, Delivery.Status.FAILED)
        self.assertEqual(self.detection.initialized_at, self.checked_at)
        self.assertEqual(Delivery.objects.count(), 1)

    def test_admin_can_bind_legacy_credential_refs_and_checks_types(self):
        self.client.force_login(self.admin)
        token_env = "RELEASE_SENTINEL_UNSET_ADMIN_X_TEST"
        token = CredentialReference.objects.create(alias="project-token", kind="token", env_name=token_env)
        username = CredentialReference.objects.create(alias="project-user", kind="username", env_name="ADMIN_GIT_USER")
        task_add = reverse("admin:monitoring_monitortask_add")
        task = {
            "name": "Remote project", "source": "git", "git_auth": "https_token", "interval_minutes": 15,
            "git_remote_url": "https://git.example.org/team/project.git", "checks": ["tag"],
            "git_username_credential": username.pk, "token_credential": token.pk,
            "failure_alerts_enabled": "on", "failure_threshold": "4",
        }
        invalid = self.client.post(task_add, {**task, "token_credential": username.pk})
        self.assertIn("token_credential", invalid.context["adminform"].form.errors)
        self.assertRedirects(self.client.post(task_add, task), reverse("admin:monitoring_monitortask_changelist"))
        saved = MonitorTask.objects.get(name="Remote project")
        self.assertEqual(saved.token_credential, token)
        self.assertEqual(saved.git_username_credential, username)
        self.assertTrue(saved.failure_alerts_enabled)
        self.assertEqual(saved.failure_threshold, 4)
        with patch.dict("os.environ", {token_env: "server-only-test-secret"}):
            page = self.client.get(reverse("admin:monitoring_credentialreference_change", args=[token.pk]))
            self.assertNotContains(page, token_env)
            self.assertContains(page, "server-only-test-secret")
        self.client.post(reverse("admin:monitoring_credentialreference_delete", args=[token.pk]), {"post": "yes"})
        self.assertTrue(CredentialReference.objects.filter(pk=token.pk).exists())

    def test_git_https_can_use_a_single_account_credential(self):
        self.client.force_login(self.admin)
        account = CredentialReference.objects.create(name="Git account", kind=CredentialReference.Kind.ACCOUNT)
        data = {
            "name": "Remote project", "source": "git", "git_auth": "https_token", "interval_minutes": 15,
            "git_remote_url": "https://git.example.org/team/project.git", "checks": ["tag"],
            "git_username_credential": account.pk,
        }
        self.assertRedirects(
            self.client.post(reverse("admin:monitoring_monitortask_add"), data),
            reverse("admin:monitoring_monitortask_changelist"),
        )
        saved = MonitorTask.objects.get(name="Remote project")
        self.assertEqual(saved.git_username_credential, account)
        self.assertIsNone(saved.token_credential)
        self.assertEqual(saved.token_env, "")

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    def test_channel_validates_telegram_and_blocks_outstanding_target_edits(self):
        self.client.force_login(self.admin)
        token = CredentialReference.objects.create(alias="telegram-bot", kind="bot_token", env_name="UNSET_BOT_FOR_TEST")
        add_url = reverse("admin:monitoring_webhookchannel_add")
        list_url = reverse("admin:monitoring_webhookchannel_changelist")
        data = {
            "name": "Telegram test", "alias": "telegram-test", "kind": "telegram", "bot_token": "123456:fixture-bot-token",
            "chat_id": "-1001234567890", "message_thread_id": "8",
        }
        invalid = self.client.post(add_url, {**data, "chat_id": "invalid", "message_thread_id": "0"})
        self.assertEqual(set(invalid.context["adminform"].form.errors), {"chat_id", "message_thread_id"})
        self.assertRedirects(self.client.post(add_url, data), list_url)
        channel = WebhookChannel.objects.get(alias="telegram-test")
        self.assertEqual(channel.chat_id, "-1001234567890")
        self.assertEqual(channel.message_thread_id, 8)
        self.assertFalse(channel.enabled)
        self.assertContains(self.action("webhookchannel", "queue_test_messages", channel.pk), "测试通知已排队")
        self.assertEqual(channel.delivery_set.get().payload["event_type"], "test")
        channel.refresh_from_db()
        self.assertFalse(channel.enabled)

        edit = reverse("admin:monitoring_webhookchannel_change", args=[channel.pk])
        response = self.client.post(edit, {**data, "chat_id": "@different_room"})
        self.assertContains(response, "处理完成后才能修改通知类型或目标")
        edit_credential = reverse("admin:monitoring_credentialreference_change", args=[token.pk])
        self.client.post(edit_credential, {
            "name": "Legacy Telegram", "kind": token.kind, "env_name": "DIFFERENT_TELEGRAM_VAR",
        })
        token.refresh_from_db()
        channel.refresh_from_db()
        self.assertEqual(token.env_name, "UNSET_BOT_FOR_TEST")
        self.assertEqual(channel.chat_id, "-1001234567890")

    def test_overview_distinguishes_runtime_states_and_ignores_unattempted_deliveries(self):
        now = timezone.now()
        GitHubThrottle.objects.create(pk=1, next_allowed_at=now + timedelta(minutes=10))
        WorkerHeartbeat.objects.create(pk=1, last_seen_at=now - timedelta(minutes=10))
        incident = uuid4()
        waiting = MonitorTask.objects.create(name="Waiting initial result", source="web", web_url="https://example.org/")
        Detection.objects.create(task=waiting, kind=Detection.Kind.VERSION)
        failed = MonitorTask.objects.create(
            name="Failed source", source="web", web_url="https://example.org/", status=MonitorTask.Status.FAILED,
        )
        Detection.objects.create(
            task=failed, kind=Detection.Kind.VERSION, consecutive_failures=4, incident_id=incident,
            last_error="controlled failure", last_success_at=now - timedelta(days=1),
        )
        paused = MonitorTask.objects.create(name="Paused source", owner="octocat", repo="project", enabled=False)
        Detection.objects.create(task=paused, kind=Detection.Kind.TAG)
        Delivery.objects.create(channel=self.channel, payload={})
        recent = UpdateEvent.objects.create(
            detection=self.detection, task_name=self.task.name, repository=self.task.repository,
            kind=Detection.Kind.TAG, event_type=UpdateEvent.Type.TAG_CREATED, new_value="v1.2.0", discovered_at=now,
        )

        self.client.force_login(self.reader)
        response = self.client.get(reverse("admin:monitoring_overview"))
        for content in ("心跳已过期", "等待限流", "未初始化", "暂停", "controlled failure", str(incident)):
            self.assertContains(response, content)
        self.assertEqual(response.context["task_counts"], {
            "active_count": 3, "paused_count": 1, "exception_count": 1, "never_checked": 4,
        })
        self.assertEqual(response.context["delivery_counts"], {"pending": 1, "retry": 0, "failed": 1})
        self.assertContains(response, reverse("admin:monitoring_delivery_change", args=[self.failed_delivery.pk]))
        self.assertContains(response, reverse("admin:monitoring_updateevent_change", args=[recent.pk]))
        self.assertContains(response, reverse("admin:monitoring_updateevent_changelist"))
        self.assertContains(response, "事件记录")
        self.assertNotContains(response, self.channel.url_env)
        for metric in response.context["overview_metrics"]:
            with self.subTest(metric=metric["label"]):
                changelist = self.client.get(metric["url"])
                self.assertEqual(changelist.status_code, 200)
                self.assertEqual(changelist.context["cl"].result_count, metric["value"])

        staff = get_user_model().objects.create_user("staff-without-overview", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse("admin:monitoring_overview")).status_code, 403)
