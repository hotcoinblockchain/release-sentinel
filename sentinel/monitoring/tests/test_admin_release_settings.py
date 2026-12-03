from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from sentinel.system_settings.models import LLMProvider

from ..models import Detection, MonitorTask, ReleaseSummary, UpdateEvent
from ..release_emphasis import DEFAULT_KEYWORDS
from ..source_config import GITHUB_RELEASE_DEFAULT_SCAN_PAGES


class GithubReleaseNotificationAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("release-display-admin")

    def setUp(self):
        self.client.force_login(self.admin)
        self.add = reverse("admin:monitoring_monitortask_add")
        self.tasks = reverse("admin:monitoring_monitortask_changelist")
        self.data = {
            "name": "Github releases", "source": "github", "github_url": "https://github.com/demo/project",
            "interval_minutes": "15", "enabled": "on", "checks": ["release"], "include_prereleases": "on",
            "release_notification_fields_present": "1",
        }

    def test_github_release_scan_pages_defaults_and_validates_active_field(self):
        field = "github_release_scan_pages"
        initial = self.client.get(self.add)
        self.assertEqual(initial.context["adminform"].form[field].value(), GITHUB_RELEASE_DEFAULT_SCAN_PAGES)
        self.assertIn(field, initial.context["inactive_task_fields"])
        for invalid_value in ("0", "11", "2.5"):
            with self.subTest(value=invalid_value):
                response = self.client.post(self.add, {**self.data, field: invalid_value})
                self.assertEqual(set(response.context["adminform"].form.errors), {field})
                self.assertNotIn(field, response.context["inactive_task_fields"])
        self.assertFalse(MonitorTask.objects.exists())

        tag_only = {**self.data, "name": "Tag only", "checks": ["tag"], field: "11"}
        self.assertRedirects(self.client.post(self.add, tag_only), self.tasks)
        self.assertEqual(Detection.objects.get(task__name="Tag only").kind, Detection.Kind.TAG)

    def test_github_release_scan_pages_saves_preserves_and_resets_setting(self):
        field = "github_release_scan_pages"
        self.assertRedirects(self.client.post(self.add, {**self.data, field: "10"}), self.tasks)
        release = Detection.objects.get(kind=Detection.Kind.RELEASE)
        self.assertEqual(release.rules["scan_pages"], 10)
        release.rules["scan_pages"] = 100
        release.save(update_fields=["rules"])

        edit = reverse("admin:monitoring_monitortask_change", args=[release.task_id])
        page = self.client.get(edit)
        self.assertEqual(page.context["adminform"].form[field].value(), 10)
        self.assertNotIn(field, page.context["inactive_task_fields"])
        formset = page.context["inline_admin_formsets"][0].formset
        formsets = {field.html_name: field.value() for field in formset.management_form}
        for inline_form in formset.forms:
            formsets.update({field.html_name: field.value() for field in inline_form.hidden_fields()})

        self.assertRedirects(self.client.post(edit, {**self.data, **formsets}), self.tasks)
        release.refresh_from_db()
        self.assertEqual(release.rules["scan_pages"], 10)
        self.assertRedirects(self.client.post(edit, {**self.data, **formsets, field: ""}), self.tasks)
        release.refresh_from_db()
        self.assertEqual(release.rules.get("scan_pages", GITHUB_RELEASE_DEFAULT_SCAN_PAGES), GITHUB_RELEASE_DEFAULT_SCAN_PAGES)
        reset = self.client.get(edit)
        self.assertEqual(reset.context["adminform"].form[field].value(), GITHUB_RELEASE_DEFAULT_SCAN_PAGES)

    def test_independent_switches_default_on_and_remain_selected_after_validation_errors(self):
        initial = self.client.get(self.add)
        form = initial.context["adminform"].form
        self.assertIs(form["notify_release_title"].value(), True)
        self.assertIs(form["notify_release_notes"].value(), True)
        self.assertContains(initial, 'name="release_notification_fields_present"')
        self.assertIn("notify_release_title", initial.context["inactive_task_fields"])

        invalid = self.client.post(self.add, {**self.data, "github_url": "", "notify_release_notes": "on"})
        form = invalid.context["adminform"].form
        self.assertEqual(set(form.errors), {"github_url"})
        self.assertIs(form["notify_release_title"].value(), False)
        self.assertIs(form["notify_release_notes"].value(), True)
        for flag in ("notify_release_title", "notify_release_notes"):
            self.assertNotIn(flag, invalid.context["inactive_task_fields"])

        for title, notes in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(title=title, notes=notes):
                name = f"Candidate {title}/{notes}"
                data = {**self.data, "name": name}
                if title:
                    data["notify_release_title"] = "on"
                if notes:
                    data["notify_release_notes"] = "on"
                self.assertRedirects(self.client.post(self.add, data), self.tasks)
                rules = Detection.objects.get(task__name=name).rules
                self.assertEqual(rules, {
                    "include_prereleases": True, "notify_release_title": title, "notify_release_notes": notes,
                })

    def test_old_rules_default_to_on_and_inactive_release_keeps_saved_switches(self):
        task = MonitorTask.objects.create(name="Legacy", owner="demo", repo="project")
        initialized = timezone.now()
        release = task.detections.create(
            kind=Detection.Kind.RELEASE, initialized_at=initialized, last_value={"count": 2},
            rules={"include_prereleases": True},
        )
        edit = reverse("admin:monitoring_monitortask_change", args=(task.pk,))
        page = self.client.get(edit)
        form = page.context["adminform"].form
        self.assertIs(form["notify_release_title"].value(), True)
        self.assertIs(form["notify_release_notes"].value(), True)
        formset = page.context["inline_admin_formsets"][0].formset
        formsets = {field.html_name: field.value() for field in formset.management_form}
        for inline_form in formset.forms:
            formsets.update({field.html_name: field.value() for field in inline_form.hidden_fields()})

        self.assertRedirects(self.client.post(edit, {**self.data, **formsets, "notify_release_title": "on"}), self.tasks)
        release.refresh_from_db()
        self.assertEqual(release.rules, {
            "include_prereleases": True, "notify_release_title": True, "notify_release_notes": False,
        })
        self.assertEqual((release.initialized_at, release.last_value), (initialized, {"count": 2}))

        older_post = {**self.data, **formsets}
        older_post.pop("release_notification_fields_present")
        self.assertRedirects(self.client.post(edit, older_post), self.tasks)
        release.refresh_from_db()
        self.assertIs(release.rules["notify_release_notes"], False)

        self.assertRedirects(self.client.post(edit, {**self.data, **formsets, "checks": []}), self.tasks)
        release.refresh_from_db()
        self.assertFalse(release.enabled)
        self.assertIs(release.rules["notify_release_title"], True)
        self.assertIs(release.rules["notify_release_notes"], False)
        disabled = self.client.get(edit)
        self.assertIn("notify_release_notes", disabled.context["inactive_task_fields"])
        self.assertIs(disabled.context["adminform"].form["notify_release_notes"].value(), False)

    def test_gitlab_release_exposes_emphasis_and_summary(self):
        provider = LLMProvider.objects.create(name="Model", alias="model", base_url="https://llm.example.test/v1",
                                              model="example-model")
        data = {
            **self.data, "source": "gitlab", "gitlab_project": "demo/project",
            "notify_release_title": "on", "notify_release_notes": "on", "release_include": "v2.*",
            "github_release_scan_pages": "11",
            "emphasis_enabled": "on", "emphasis_mandatory_upgrade": "custom phrase",
            "release_summary_enabled": "on", "release_summary_provider": provider.pk,
        }
        invalid = self.client.post(self.add, {**data, "gitlab_project": "invalid"})
        hidden = invalid.context["inactive_task_fields"]
        self.assertTrue({"github_release_scan_pages", "notify_release_title", "notify_release_notes"} <= set(hidden))
        self.assertFalse({"emphasis_enabled", "emphasis_mandatory_upgrade", "release_summary_enabled",
                          "release_summary_provider"} & set(hidden))
        self.assertEqual(invalid.context["adminform"].form["emphasis_mandatory_upgrade"].value(), "custom phrase")
        self.assertRedirects(self.client.post(self.add, data), self.tasks)
        task = MonitorTask.objects.get()
        self.assertEqual(task.detections.get().rules, {
            "include": "v2.*", "exclude": "", "emphasis_enabled": True,
            "emphasis_keywords": {"mandatory_upgrade": ["custom phrase"]},
        })
        self.assertTrue(task.release_summary_enabled)
        self.assertEqual(task.release_summary_provider, provider)
        saved = self.client.get(reverse("admin:monitoring_monitortask_change", args=[task.pk]))
        self.assertEqual(saved.context["adminform"].form["emphasis_mandatory_upgrade"].value(), "custom phrase")

    def test_emphasis_uses_defaults_and_preserves_overrides_when_switched_off(self):
        initial = self.client.get(self.add)
        form = initial.context["adminform"].form
        self.assertIs(form["emphasis_enabled"].value(), False)
        self.assertIn("emphasis_enabled", initial.context["inactive_task_fields"])
        self.assertIn("emphasis_mandatory_upgrade", initial.context["inactive_task_fields"])
        self.assertEqual(form["emphasis_mandatory_upgrade"].value(), "\n".join(DEFAULT_KEYWORDS["mandatory_upgrade"]))

        custom = {**self.data, "emphasis_enabled": "on", "emphasis_mandatory_upgrade": "Custom upgrade\nCUSTOM UPGRADE",
                  "emphasis_breaking_change": ""}
        invalid = self.client.post(self.add, {**custom, "github_url": ""})
        self.assertNotIn("emphasis_mandatory_upgrade", invalid.context["inactive_task_fields"])
        self.assertEqual(invalid.context["adminform"].form["emphasis_mandatory_upgrade"].value(),
                         custom["emphasis_mandatory_upgrade"])
        self.assertRedirects(self.client.post(self.add, custom), self.tasks)
        release = Detection.objects.get()
        overrides = {"mandatory_upgrade": ["Custom upgrade"], "breaking_change": []}
        self.assertIs(release.rules["emphasis_enabled"], True)
        self.assertEqual(release.rules["emphasis_keywords"], overrides)

        edit = reverse("admin:monitoring_monitortask_change", args=[release.task_id])
        page = self.client.get(edit)
        self.assertEqual(page.context["adminform"].form["emphasis_mandatory_upgrade"].value(), "Custom upgrade")
        formset = page.context["inline_admin_formsets"][0].formset
        formsets = {field.html_name: field.value() for field in formset.management_form}
        for inline_form in formset.forms:
            formsets.update({field.html_name: field.value() for field in inline_form.hidden_fields()})
        self.assertRedirects(self.client.post(edit, {**self.data, **formsets}), self.tasks)
        release.refresh_from_db()
        self.assertFalse(release.rules.get("emphasis_enabled", False))
        self.assertEqual(release.rules["emphasis_keywords"], overrides)
        self.assertIn("emphasis_mandatory_upgrade", self.client.get(edit).context["inactive_task_fields"])

    def test_event_detail_shows_readonly_summary_and_excludes_the_input_snapshot(self):
        task = MonitorTask.objects.create(name="Project", owner="demo", repo="project")
        detection = task.detections.create(kind=Detection.Kind.RELEASE)
        moment = timezone.now()
        event = UpdateEvent.objects.create(
            detection=detection, task_name=task.name, repository=task.repository, kind=Detection.Kind.RELEASE,
            event_type=UpdateEvent.Type.RELEASE_PUBLISHED, new_value="v1.2.3", discovered_at=moment,
        )
        detail = reverse("admin:monitoring_updateevent_change", args=[event.pk])
        self.assertContains(self.client.get(detail), "未生成")
        ReleaseSummary.objects.create(event=event, status=ReleaseSummary.Status.SUCCEEDED, deadline_at=moment,
                                      finished_at=moment, provider_alias="summary-fixture", model_name="fixture-model",
                                      text="<b>摘要示例</b>", input_body="仅存储的输入快照", input_truncated=True)
        response = self.client.get(detail)
        self.assertContains(response, "已生成")
        self.assertContains(response, "summary-fixture")
        self.assertContains(response, "fixture-model")
        self.assertContains(response, "&lt;b&gt;摘要示例&lt;/b&gt;")
        self.assertNotContains(response, "仅存储的输入快照")
