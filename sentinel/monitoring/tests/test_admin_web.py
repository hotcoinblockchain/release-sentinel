from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from sentinel.monitoring.models import Delivery, Detection, MonitorTask, UpdateEvent


class WebSourceAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("web-sources-admin")

    def setUp(self):
        self.client.force_login(self.admin)
        self.add_url = reverse("admin:monitoring_monitortask_add")
        self.list_url = reverse("admin:monitoring_monitortask_changelist")
        self.page = {
            "name": "Widget", "interval_minutes": "15", "source": "web",
            "web_url": "https://example.org/downloads", "version_pattern": r"Current (?P<version>v\d+)",
            "version_strip_v": "on",
        }

    def test_web_admin_validates_version_configuration(self):
        cases = (
            ({"web_url": "file:///downloads"}, "web_url"),
            ({"version_pattern": r"Current (v\d+)"}, "version_pattern"),
            ({"version_pattern": "("}, "version_pattern"),
            ({"version_strategy": "alphabetical"}, "version_strategy"),
        )
        for change, field in cases:
            with self.subTest(change=change):
                response = self.client.post(self.add_url, {**self.page, **change})
                self.assertEqual(set(response.context["adminform"].form.errors), {field})
        self.assertFalse(MonitorTask.objects.exists())

    def test_web_sources_create_only_version_with_source_specific_defaults(self):
        response = self.client.post(self.add_url, {**self.page, "checks": ["commit", "tag"]})
        self.assertRedirects(response, self.list_url)
        website = MonitorTask.objects.get(source=MonitorTask.Source.WEB)
        version = website.detections.get(kind=Detection.Kind.VERSION)
        self.assertEqual(website.detections.count(), 1)
        self.assertEqual(version.rules, {
            "pattern": self.page["version_pattern"], "strategy": "single", "strip_v": True, "include": "", "exclude": "",
        })

        response = self.client.post(self.add_url, {
            **self.page, "source": "directory", "entry_type": "directory", "entry_include": "widget-*",
            "entry_exclude": "*-old", "version_exclude": "*rc*",
        })
        self.assertRedirects(response, self.list_url)
        version = MonitorTask.objects.get(source=MonitorTask.Source.DIRECTORY).detections.get()
        self.assertEqual(version.kind, Detection.Kind.VERSION)
        self.assertEqual(version.rules, {
            "pattern": self.page["version_pattern"], "strategy": "all", "strip_v": True, "include": "", "exclude": "*rc*",
            "entry_type": "directory", "entry_include": "widget-*", "entry_exclude": "*-old",
        })

    def test_paused_preview_is_queued_displayed_and_expires_on_rule_edit(self):
        self.assertRedirects(self.client.post(self.add_url, self.page), self.list_url)
        task = MonitorTask.objects.get()
        self.assertFalse(task.enabled)
        response = self.client.post(self.list_url, {
            "action": "request_connection_tests", ACTION_CHECKBOX_NAME: [task.pk],
        }, follow=True)
        self.assertContains(response, "1 个任务的连接测试已排队。")
        task.refresh_from_db()
        self.assertIsNotNone(task.connection_requested_at)
        self.assertIsNone(task.check_requested_at)
        self.assertIsNone(task.detections.get().initialized_at)
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())

        final_url = "https://example.org/redirected/current"
        asset = "https://example.org/redirected/widget.zip?dl=1"
        preview = {
            "request_ok": True, "final_url": final_url, "matches": 3, "valid": 2, "eligible": 2, "merged": 1,
            "samples": [{"raw": "v<42>", "version": "<42>", "url": asset}],
            "selected": [{"version": "<42>", "raw_versions": ["v<42>"], "links": [asset]}],
            "selected_count": 1, "truncated": True,
        }
        MonitorTask.objects.filter(pk=task.pk).update(
            connection_requested_at=None, connection_checked_at=timezone.now(),
            connection_status=MonitorTask.ConnectionStatus.OK, connection_preview=preview,
        )
        edit_url = reverse("admin:monitoring_monitortask_change", args=[task.pk])
        page = self.client.get(edit_url)
        for text in (final_url, asset, "原始匹配 3", "筛选后 2", "选中版本 1 个", "v&lt;42&gt;", "预览仅展示部分样例"):
            self.assertContains(page, text)
        self.assertNotContains(page, "v<42>")

        MonitorTask.objects.filter(pk=task.pk).update(connection_preview={
            **preview, "eligible": 0, "merged": 0, "selected": [], "selected_count": 0,
        })
        filtered = self.client.get(edit_url)
        self.assertContains(filtered, "无符合条件版本")
        self.assertContains(filtered, "预览仅展示部分样例")

        inline = page.context["inline_admin_formsets"][0].formset
        hidden = {field.html_name: field.value() for field in inline.management_form}
        for form in inline.forms:
            hidden.update({field.html_name: field.value() for field in form.hidden_fields()})
        response = self.client.post(edit_url, {
            **self.page, **hidden, "version_pattern": r"Latest (?P<version>v\d+)",
        })
        self.assertRedirects(response, self.list_url)
        page = self.client.get(edit_url)
        self.assertNotContains(page, final_url)
        self.assertContains(page, MonitorTask.ConnectionStatus.STALE.label)
