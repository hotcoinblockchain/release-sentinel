from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from sentinel.system_settings.models import LLMProvider, ProxyServer

from ..admin import FIRST_CHECK_NOTIFICATION_MARKER
from ..models import CredentialReference, MonitorTask


class TaskLayoutAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser("task-layout-admin")
        cls.proxy = ProxyServer.objects.create(name="Corporate proxy", alias="corporate", host="proxy.test", port=8080)
        cls.inactive_proxy = ProxyServer.objects.create(
            name="Retired proxy", alias="retired", host="proxy.test", port=1080, enabled=False,
        )

    def setUp(self):
        self.client.force_login(self.user)
        self.add = reverse("admin:monitoring_monitortask_add")
        self.list = reverse("admin:monitoring_monitortask_changelist")
        self.data = {
            "name": "Tracked project", "source": "github", "github_url": "https://github.com/team/repo",
            "interval_minutes": "15", "checks": ["tag"], "enabled": "on",
        }

    def test_sections_and_first_render_match_each_source(self):
        cases = (
            ("github", {"github_url", "api_access", "checks"}, {"gitlab_project", "git_auth", "web_url", "commit_branch"}),
            ("gitlab", {"gitlab_api_url", "gitlab_project", "checks"}, {"github_url", "git_auth", "web_url", "release_include"}),
            ("git", {"git_remote_url", "git_auth", "checks"}, {"github_url", "gitlab_project", "web_url", "token_credential"}),
            ("web", {"web_url", "version_pattern", "extraction_preview"}, {"checks", "entry_type", "git_auth"}),
            ("directory", {"web_url", "version_pattern", "entry_type", "entry_include"}, {"checks", "commit_branch", "git_auth"}),
        )
        for source, shown, hidden in cases:
            with self.subTest(source=source):
                response = self.client.get(self.add, {"source": source})
                adminform = response.context["adminform"]
                self.assertEqual([title for title, _ in adminform.fieldsets], [
                    "基本信息", "数据源配置", "检测规则", "检查与网络", "通知与故障告警", "发布告警强调", "AI 摘要",
                ])
                self.assertEqual(adminform.fieldsets[0][1]["fields"], ("name", "software_group", "source", "enabled"))
                self.assertEqual(list(adminform.form.fields["source"].choices), [
                    ("github", "GitHub"), ("gitlab", "GitLab"), ("git", "通用 Git"),
                    ("web", "官网页面正则"), ("directory", "HTTP 下载目录"),
                    ("docker", "Docker Hub"), ("pypi", "PyPI"), ("npm", "npm"), ("maven", "Maven Central"),
                ])
                inactive = set(response.context["inactive_task_fields"])
                self.assertFalse(inactive & shown)
                self.assertTrue(hidden <= inactive)
                self.assertIn("failure_threshold", inactive)
                self.assertTrue({"release_summary_enabled", "release_summary_provider"} <= inactive)
                self.assertNotContains(response, 'name="token_env"')

    def test_summary_fields_are_conditional_and_require_a_provider(self):
        options = self.client.post(self.add, {**self.data, "checks": ["release"], "name": ""})
        self.assertNotIn("release_summary_enabled", options.context["inactive_task_fields"])
        self.assertIn("release_summary_provider", options.context["inactive_task_fields"])
        active = {**self.data, "checks": ["release"], "release_summary_enabled": "on"}
        missing = self.client.post(self.add, active)
        self.assertIn("release_summary_provider", missing.context["adminform"].form.errors)
        self.assertNotIn("release_summary_provider", missing.context["inactive_task_fields"])
        provider = LLMProvider.objects.create(name="Summary", alias="summary", model="model",
                                              base_url="https://llm.example.test/v1")
        self.assertRedirects(self.client.post(self.add, {**active, "release_summary_provider": provider.pk}), self.list)
        task = MonitorTask.objects.get()
        self.assertTrue(task.release_summary_enabled)
        self.assertEqual(task.release_summary_provider, provider)

        edit = reverse("admin:monitoring_monitortask_change", args=[task.pk])
        response = self.client.get(edit)
        formset = response.context["inline_admin_formsets"][0].formset
        unchanged = {field.html_name: field.value() for field in formset.management_form}
        for inline_form in formset.forms:
            unchanged.update({field.html_name: field.value() for field in inline_form.hidden_fields()})
        self.assertRedirects(self.client.post(edit, {**self.data, **unchanged}), self.list)
        task.refresh_from_db()
        self.assertFalse(task.release_summary_enabled)
        self.assertEqual(task.release_summary_provider, provider)

    def test_first_check_field_shows_for_all_sources_and_preserves_unchecked_post(self):
        field = "notify_on_first_check"
        for source in ("web", "directory", "docker", "pypi", "npm", "maven"):
            with self.subTest(source=source):
                page = self.client.get(self.add, {"source": source})
                self.assertNotIn(field, page.context["inactive_task_fields"])
                self.assertIs(page.context["adminform"].form[field].value(), True)
        for data, visible in (
            ({"checks": []}, False), ({"checks": ["release"]}, True), ({"checks": ["commit"]}, True),
            ({"checks": ["tag"]}, True), ({"source": "gitlab", "checks": ["tag"]}, True),
            ({"source": "git", "checks": ["tag"]}, True),
            ({"source": "web"}, True), ({"source": "web", "version_strategy": "all"}, True),
            ({"source": "directory"}, True), ({"source": "directory", "version_strategy": "max"}, True),
            ({"source": "npm", "registry_mode": "dist_tag"}, True), ({"source": "npm"}, True),
            ({"source": "docker", "registry_mode": "digest"}, True),
            ({"source": "docker", "registry_mode": "new"}, True), ({"source": "pypi"}, True),
            ({"source": "maven"}, True),
        ):
            with self.subTest(data=data):
                response = self.client.post(self.add, {**self.data, **data, "name": "", FIRST_CHECK_NOTIFICATION_MARKER: "1"})
                self.assertEqual(field not in response.context["inactive_task_fields"], visible)
                self.assertIs(response.context["adminform"].form[field].value(), not visible)
        self.assertRedirects(self.client.post(self.add, {
            **self.data, "checks": ["tag"], FIRST_CHECK_NOTIFICATION_MARKER: "1",
        }), self.list)
        self.assertFalse(MonitorTask.objects.get().notify_on_first_check)

    def test_invalid_post_keeps_selected_source_and_checks_without_validating_hidden_rows(self):
        response = self.client.post(self.add, {
            **self.data, "source": "gitlab", "gitlab_project": "invalid", "checks": ["release"], "api_access": "anonymous",
            "release_include": "v2.*", "github_url": "x" * 3000, "commit_branch": "x" * 3000,
            "tag_include": "x" * 3000, "token_credential": "unknown-token", "failure_threshold": "invalid",
        })
        form = response.context["adminform"].form
        self.assertEqual(set(form.errors), {"gitlab_project"})
        self.assertEqual(form["name"].value(), self.data["name"])
        self.assertEqual(form["source"].value(), "gitlab")
        self.assertEqual(form["checks"].value(), ["release"])
        self.assertEqual(form["release_include"].value(), "v2.*")
        self.assertNotIn("release_include", response.context["inactive_task_fields"])
        self.assertIn("commit_branch", response.context["inactive_task_fields"])

        alerts = self.client.post(self.add, {**self.data, "failure_alerts_enabled": "on", "failure_threshold": ""})
        self.assertEqual(set(alerts.context["adminform"].form.errors), {"failure_threshold"})
        self.assertNotIn("failure_threshold", alerts.context["inactive_task_fields"])

    def test_api_access_checks_compatible_credentials_only_when_chosen(self):
        incompatible = CredentialReference.objects.create(kind="account", name="HTTPS account")
        token = CredentialReference.objects.create(kind="token", name="Repository API token")
        missing = self.client.post(self.add, {**self.data, "api_access": "token"})
        self.assertEqual(set(missing.context["adminform"].form.errors), {"token_credential"})
        wrong = self.client.post(self.add, {**self.data, "api_access": "token", "token_credential": incompatible.pk})
        form = wrong.context["adminform"].form
        self.assertEqual(set(form.errors), {"token_credential"})
        self.assertEqual(list(form.fields["token_credential"].queryset), [token])
        self.assertRedirects(self.client.post(self.add, {
            **self.data, "api_access": "anonymous", "token_credential": incompatible.pk,
        }), self.list)
        self.assertIsNone(MonitorTask.objects.get().token_credential_id)

    def test_task_proxy_saves_queues_and_can_clear_a_retired_binding_without_changing_baseline(self):
        rejected = self.client.post(self.add, {**self.data, "proxy": self.inactive_proxy.pk})
        self.assertEqual(set(rejected.context["adminform"].form.errors), {"proxy"})
        self.assertRedirects(self.client.post(self.add, {**self.data, "proxy": self.proxy.pk}), self.list)
        task = MonitorTask.objects.get()
        item = task.detections.get()
        item.initialized_at = timezone.now()
        item.last_value = {"count": 1}
        item.save(update_fields=("initialized_at", "last_value"))
        self.assertEqual(task.proxy_id, self.proxy.pk)

        queued = self.client.post(self.list, {
            "action": "request_connection_tests", ACTION_CHECKBOX_NAME: [task.pk],
        })
        self.assertRedirects(queued, self.list)
        task.refresh_from_db()
        self.assertIsNotNone(task.connection_requested_at)
        self.assertEqual(task.proxy_id, self.proxy.pk)

        ProxyServer.objects.filter(pk=self.proxy.pk).update(enabled=False)
        edit = reverse("admin:monitoring_monitortask_change", args=[task.pk])
        page = self.client.get(edit)
        form = page.context["adminform"].form
        self.assertEqual(form["proxy"].value(), self.proxy.pk)
        self.assertEqual(list(form.fields["proxy"].queryset), [self.proxy])
        self.assertContains(page, "Corporate proxy · HTTP（已停用）")
        inline = page.context["inline_admin_formsets"][0].formset
        hidden = {field.html_name: field.value() for field in inline.management_form}
        for inline_form in inline.forms:
            hidden.update({field.html_name: field.value() for field in inline_form.hidden_fields()})

        self.assertRedirects(self.client.post(edit, {**self.data, **hidden, "proxy": self.proxy.pk}), self.list)
        task.refresh_from_db()
        self.assertEqual(task.proxy_id, self.proxy.pk)
        self.assertRedirects(self.client.post(edit, {**self.data, **hidden, "proxy": ""}), self.list)
        task.refresh_from_db()
        saved = task.detections.get()
        self.assertIsNone(task.proxy_id)
        self.assertEqual((saved.initialized_at, saved.last_value, saved.generation),
                         (item.initialized_at, item.last_value, item.generation))
