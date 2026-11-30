from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from ..models import Detection, MonitorTask, UpdateEvent


class TaskRuntimeAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        accounts = get_user_model().objects
        cls.operator = accounts.create_user("runtime-operator", is_staff=True)
        cls.operator.user_permissions.add(*Permission.objects.filter(codename__in=(
            "view_monitortask", "operate_monitortask", "view_detection", "view_observedobject", "view_updateevent", "view_delivery",
        )))
        cls.reader = accounts.create_user("runtime-reader", is_staff=True)
        cls.reader.user_permissions.add(*Permission.objects.filter(codename__in=("view_monitortask", "view_updateevent")))
        cls.editor = accounts.create_superuser("runtime-editor")
        cls.task = MonitorTask.objects.create(name="Runtime fixture", software_group="Tools", owner="demo", repo="source")
        cls.other = MonitorTask.objects.create(name="Other fixture", owner="demo", repo="other")
        cls.check = cls.task.detections.create(
            kind=Detection.Kind.TAG, rules={"include": "v*", "exclude": ""},
            initialized_at=timezone.now(), last_value={"count": 1},
        )

    def setUp(self):
        self.detail = reverse("admin:monitoring_monitortask_change", args=(self.task.pk,))

    def operation(self, action):
        return reverse("admin:monitoring_monitortask_operation", args=(self.task.pk, action))

    def test_runtime_tab_lists_actions_and_links_only_for_authorized_models(self):
        self.client.force_login(self.operator)
        page = self.client.get(self.detail)
        self.assertContains(page, 'href="#general"')
        self.assertContains(page, 'href="#task-runtime"')
        self.assertContains(page, 'id="task-runtime-group"')
        self.assertContains(page, self.operation("check"))
        for model in ("detection", "observedobject", "updateevent", "delivery"):
            self.assertContains(page, reverse(f"admin:monitoring_{model}_changelist") + f"?task={self.task.pk}")

        self.client.force_login(self.reader)
        read_only = self.client.get(self.detail)
        self.assertNotContains(read_only, self.operation("check"))
        self.assertNotContains(read_only, reverse("admin:monitoring_delivery_changelist") + f"?task={self.task.pk}")
        self.assertContains(read_only, reverse("admin:monitoring_updateevent_changelist") + f"?task={self.task.pk}")
        self.assertEqual(self.client.post(self.operation("check")).status_code, 403)

    def test_single_task_actions_are_post_only_and_reuse_existing_queue_and_state(self):
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(self.operation("check")).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.operator)
        self.assertEqual(csrf.post(self.operation("connection")).status_code, 403)
        for action in ("check", "pause", "connection", "enable"):
            self.assertRedirects(self.client.post(self.operation(action)), self.detail + "#task-runtime",
                                 fetch_redirect_response=False)
        self.other.refresh_from_db()
        self.task.refresh_from_db()
        self.check.refresh_from_db()
        self.assertIsNone(self.other.check_requested_at)
        self.assertIsNone(self.other.connection_requested_at)
        self.assertIsNotNone(self.task.check_requested_at)
        self.assertIsNotNone(self.task.connection_requested_at)
        self.assertTrue(self.task.enabled)
        self.assertEqual(self.check.last_value, {"count": 1})
        self.assertFalse(UpdateEvent.objects.exists())

    def test_group_edit_preserves_current_observation(self):
        self.client.force_login(self.editor)
        page = self.client.get(self.detail)
        self.assertEqual(page.context["adminform"].form["software_group"].value(), "Tools")
        inline = page.context["inline_admin_formsets"][0].formset
        data = {field.html_name: field.value() for field in inline.management_form}
        for form in inline.forms:
            data.update({field.html_name: field.value() for field in form.hidden_fields()})
        response = self.client.post(self.detail, {
            **data, "name": self.task.name, "software_group": "Tooling", "source": "github", "enabled": "on",
            "github_url": "https://github.com/demo/source", "checks": ["tag"], "tag_include": "v*", "interval_minutes": 15,
        })
        self.assertRedirects(response, reverse("admin:monitoring_monitortask_changelist"), fetch_redirect_response=False)
        self.task.refresh_from_db()
        self.check.refresh_from_db()
        self.assertEqual(self.task.software_group, "Tooling")
        self.assertIsNotNone(self.check.initialized_at)
        self.assertEqual(self.check.last_value, {"count": 1})

    def test_unchanged_configuration_keeps_legacy_rules_with_implicit_defaults_observed(self):
        self.client.force_login(self.editor)
        now = timezone.now()
        pattern = r"(?P<version>\d+)"
        for source, target, kind, rules, inputs in (
            ("github", {"owner": "demo", "repo": "legacy"}, Detection.Kind.TAG, {"include": "v*"},
             {"github_url": "https://github.com/demo/legacy", "checks": ["tag"], "tag_include": "v*"}),
            ("directory", {"web_url": "https://example.test/releases/"}, Detection.Kind.VERSION, {"pattern": pattern},
             {"web_url": "https://example.test/releases/", "version_pattern": pattern}),
            ("docker", {"registry_target": "library/nginx"}, Detection.Kind.VERSION, {"mode": "new", "include": "v*"},
             {"registry_target": "library/nginx", "registry_mode": "new", "registry_include": "v*"}),
        ):
            with self.subTest(source=source):
                task = MonitorTask.objects.create(name=source, source=source, schedule_revision=3, **target)
                detection = task.detections.create(kind=kind, rules=rules, generation=4, initialized_at=now, last_value={"count": 1})
                url = reverse("admin:monitoring_monitortask_change", args=(task.pk,))
                page = self.client.get(url)
                inline = page.context["inline_admin_formsets"][0].formset
                data = {field.html_name: field.value() for field in inline.management_form}
                for form in inline.forms:
                    data.update({field.html_name: field.value() for field in form.hidden_fields()})
                response = self.client.post(url, {
                    **data, **inputs, "name": source, "source": source, "enabled": "on", "interval_minutes": 15,
                })
                self.assertEqual(response.status_code, 302)
                task.refresh_from_db()
                detection.refresh_from_db()
                self.assertEqual(task.schedule_revision, 3)
                self.assertEqual((detection.initialized_at, detection.generation, detection.last_value), (now, 4, {"count": 1}))
