from uuid import uuid4

from cryptography.fernet import Fernet
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from sentinel.monitoring.admin import MonitorTaskForm
from sentinel.monitoring.models import Detection, MonitorTask, WebhookChannel


class NotificationChannelAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("notification-admin")
        cls.default = WebhookChannel.objects.create(
            name="Main channel", alias="searchable-main", kind=WebhookChannel.Kind.LARK,
            url_env="TEST_LARK_URL", is_default=True,
        )
        cls.alternative = WebhookChannel.objects.create(
            name="Other channel", alias="other", url_env="TEST_OTHER_URL",
        )
        cls.disabled = WebhookChannel.objects.create(
            name="Old channel", alias="searchable-disabled", url_env="TEST_DISABLED_URL", enabled=False,
        )

    def setUp(self):
        self.client.force_login(self.admin)
        self.task_add = reverse("admin:monitoring_monitortask_add")
        self.task_list = reverse("admin:monitoring_monitortask_changelist")
        self.channel_list = reverse("admin:monitoring_webhookchannel_changelist")
        self.task_data = {
            "name": "Tracked project", "github_url": "https://github.com/octocat/project", "enabled": "on",
            "interval_minutes": "15", "checks": ["tag"],
        }

    def channel_action(self, action, *channels):
        return self.client.post(self.channel_list, {
            "action": action, ACTION_CHECKBOX_NAME: [channel.pk for channel in channels],
        }, follow=True)

    def test_unbound_new_form_preselects_default_without_overriding_explicit_initial(self):
        response = self.client.get(self.task_add)
        form = response.context["adminform"].form
        self.assertEqual(form["channels"].value(), [self.default.pk])
        self.assertContains(response, 'data-placeholder="不发送通知"')
        self.assertContains(response, "Main channel · 飞书／Lark · 已启用 · 全局默认")
        self.assertNotContains(response, "Old channel")

        form = MonitorTaskForm(initial={"channels": []})
        self.assertEqual(form["channels"].value(), [])
        response = self.client.get(self.task_add, {"channels": str(self.alternative.pk)})
        self.assertEqual(response.context["adminform"].form["channels"].value(), [str(self.alternative.pk)])
        response = self.client.get(self.task_add, {"channels": ""})
        self.assertNotContains(response, "Main channel · 飞书／Lark")

    def test_empty_selection_survives_errors_and_save_and_existing_task_stays_empty(self):
        response = self.client.post(self.task_add, {**self.task_data, "name": ""})
        self.assertFalse(response.context["adminform"].form["channels"].value())
        self.assertNotContains(response, "Main channel · 飞书／Lark")

        response = self.client.post(self.task_add, {**self.task_data, "channels": ["invalid-id"]})
        self.assertIn("channels", response.context["adminform"].form.errors)
        self.assertNotContains(response, "Main channel · 飞书／Lark")

        self.assertRedirects(self.client.post(self.task_add, self.task_data), self.task_list)
        task = MonitorTask.objects.get()
        self.assertFalse(task.channels.exists())
        response = self.client.get(reverse("admin:monitoring_monitortask_change", args=[task.pk]))
        self.assertFalse(response.context["adminform"].form["channels"].value())
        self.assertContains(response, 'data-placeholder="不发送通知"')
        self.assertContains(self.client.get(self.task_list), "不发送通知")

        viewer = get_user_model().objects.create_user("task-viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_monitortask"))
        self.client.force_login(viewer)
        self.assertContains(self.client.get(reverse("admin:monitoring_monitortask_change", args=[task.pk])), "不发送通知")

    def test_submission_uses_selected_ids_after_default_changes(self):
        opened = self.client.get(self.task_add)
        self.assertEqual(opened.context["adminform"].form["channels"].value(), [self.default.pk])
        self.channel_action("set_channel_default", self.alternative)

        response = self.client.post(self.task_add, {**self.task_data, "channels": [self.default.pk]})
        self.assertRedirects(response, self.task_list)
        self.assertEqual(list(MonitorTask.objects.get().channels.all()), [self.default])

    def test_disabled_old_binding_is_visible_and_new_disabled_binding_is_rejected(self):
        denied_channels = dict(self.task_data, channels=[self.disabled.pk])
        response = self.client.post(self.task_add, denied_channels)
        self.assertContains(response, "不能新增绑定已停用的通知通道")
        self.assertFalse(MonitorTask.objects.exists())

        task = MonitorTask.objects.create(
            name="Tracked project", owner="octocat", repo="project", failure_alerts_enabled=True,
        )
        detection = Detection.objects.create(
            task=task, kind=Detection.Kind.TAG, rules={"include": "", "exclude": ""},
            initialized_at=timezone.now(), last_value={"count": 1}, generation=2,
            incident_id=uuid4(), alert_failure_count=3, first_failed_at=timezone.now(),
        )
        task.channels.add(self.disabled)
        url = reverse("admin:monitoring_monitortask_change", args=[task.pk])
        response = self.client.get(url)
        self.assertContains(response, "Old channel · 通用 Webhook · 已停用")
        inline = response.context["inline_admin_formsets"][0].formset
        hidden = {field.html_name: field.value() for field in inline.management_form}
        for inline_form in inline.forms:
            hidden.update({field.html_name: field.value() for field in inline_form.hidden_fields()})
        data = {
            **denied_channels, **hidden, "failure_alerts_enabled": "on", "failure_threshold": "3",
            "channels": [self.disabled.pk, self.alternative.pk],
        }
        self.assertRedirects(self.client.post(url, data), self.task_list)
        self.assertCountEqual(task.channels.all(), [self.disabled, self.alternative])
        saved = Detection.objects.get(pk=detection.pk)
        self.assertEqual(
            (saved.initialized_at, saved.last_value, saved.generation, saved.incident_id),
            (detection.initialized_at, detection.last_value, detection.generation, detection.incident_id),
        )

        imported = MonitorTaskForm(
            data={**denied_channels, "owner": "octocat", "repo": "project"}, allow_disabled_channel_bindings=True,
        )
        self.assertTrue(imported.is_valid(), imported.errors)
        self.assertEqual(list(imported.cleaned_data["channels"]), [self.disabled])

    def test_search_uses_django_autocomplete_with_enabled_choices_and_permissions(self):
        url = reverse("admin:monitoring_notification_channel_choices")
        query = {"app_label": "monitoring", "model_name": "monitortask", "field_name": "channels", "term": "searchable"}
        self.assertEqual(self.client.get(url, query).json(), {
            "results": [{"id": str(self.default.pk), "text": "Main channel · 飞书／Lark · 已启用 · 全局默认"}],
            "pagination": {"more": False},
        })
        self.assertEqual(self.client.get(url, {**query, "field_name": "token_credential"}).status_code, 403)

        viewer = get_user_model().objects.create_user("channel-viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_webhookchannel"))
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(url, query).status_code, 403)
        self.channel_action("clear_channel_default", self.default)
        self.default.refresh_from_db()
        self.assertTrue(self.default.is_default)

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    def test_default_actions_and_disabling_default_keep_existing_bindings(self):
        task = MonitorTask.objects.create(name="Tracked project", owner="octocat", repo="project")
        task.channels.add(self.default, self.alternative)
        self.assertContains(self.channel_action("set_channel_default", self.default, self.alternative), "请只选择一个通道")
        self.channel_action("set_channel_default", self.disabled)
        self.default.refresh_from_db()
        self.assertTrue(self.default.is_default)

        self.assertContains(self.channel_action("set_channel_default", self.alternative), "已设置全局默认通知通道")
        self.assertEqual(WebhookChannel.objects.get(is_default=True), self.alternative)
        self.assertContains(self.channel_action("clear_channel_default", self.alternative), "已取消全局默认通知通道")
        self.assertFalse(WebhookChannel.objects.filter(is_default=True).exists())
        empty = self.client.get(self.task_add)
        self.assertFalse(empty.context["adminform"].form["channels"].value())

        self.channel_action("set_channel_default", self.default)
        edit = reverse("admin:monitoring_webhookchannel_change", args=[self.default.pk])
        response = self.client.post(edit, {
            "name": self.default.name, "alias": self.default.alias, "kind": self.default.kind,
            "webhook_url": "https://example.test/default-hook",
        }, follow=True)
        self.assertContains(response, "当前没有默认通知通道")
        self.default.refresh_from_db()
        self.assertFalse(self.default.enabled)
        self.assertFalse(WebhookChannel.objects.filter(is_default=True).exists())
        self.assertCountEqual(task.channels.all(), [self.default, self.alternative])
