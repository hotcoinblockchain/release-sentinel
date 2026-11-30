from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from ..credentials import decrypt_secret
from ..models import MonitorTask
from ..task_config_io import export_task_configs


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class RegistryAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("registry-admin")
        cls.reader = users.create_user("registry-reader", is_staff=True)
        cls.reader.user_permissions.add(Permission.objects.get(codename="view_monitortask"))

    def setUp(self):
        self.client.force_login(self.admin)
        self.add = reverse("admin:monitoring_monitortask_add")
        self.list = reverse("admin:monitoring_monitortask_changelist")
        self.data = {"name": "Fixture", "enabled": "on", "interval_minutes": "15"}

    def test_registry_visibility_depends_on_source_and_mode(self):
        cases = (
            ("docker", "new", {"registry_auth", "registry_mode", "registry_include"}, {"registry_tag", "registry_url"}),
            ("docker", "digest", {"registry_mode", "registry_tag"}, {"registry_include", "registry_include_yanked"}),
            ("pypi", "new", {"registry_include_prereleases", "registry_include_yanked"}, {"registry_mode", "registry_auth"}),
            ("npm", "new", {"registry_url", "registry_mode", "registry_include_prereleases"}, {"registry_tag", "maven_group"}),
            ("npm", "dist_tag", {"registry_tag", "registry_auth"}, {"registry_include", "registry_include_prereleases"}),
            ("maven", "new", {"maven_group", "registry_include"}, {"registry_mode", "registry_auth", "registry_include_prereleases"}),
        )
        for source, mode, shown, hidden in cases:
            with self.subTest(source=source, mode=mode):
                page = self.client.get(self.add, {"source": source, "registry_mode": mode})
                inactive = set(page.context["inactive_task_fields"])
                self.assertFalse(inactive & (shown | {"registry_target", "extraction_preview"}))
                self.assertTrue(hidden | {"checks", "version_pattern", "github_url", "registry_token"} <= inactive)

    def test_registry_credentials_are_encrypted_but_round_trip_as_text_on_authorized_edit(self):
        token = "fixture-pat+398/TEST"
        data = {
            **self.data, "source": "docker", "registry_target": "nginx", "registry_auth": "token",
            "registry_username": "alice", "registry_token": token, "registry_mode": "digest",
            "registry_include": "x" * 1000, "registry_url": "file:///ignored", "maven_group": "invalid",
        }
        self.assertRedirects(self.client.post(self.add, data), self.list)
        task = MonitorTask.objects.get()
        self.assertEqual(task.registry_target, "library/nginx")
        self.assertNotEqual(task.registry_token_encrypted, token)
        self.assertEqual(decrypt_secret(task.registry_token_encrypted), token)
        self.assertEqual(task.detections.get().rules, {"mode": "digest", "tag": "latest"})
        exported = export_task_configs(MonitorTask.objects.filter(pk=task.pk))
        self.assertNotIn(token.encode(), exported)
        self.assertNotIn(task.registry_token_encrypted.encode(), exported)
        self.assertIn(b'"registry_auth": "token"', exported)

        edit = reverse("admin:monitoring_monitortask_change", args=(task.pk,))
        page = self.client.get(edit)
        form = page.context["adminform"].form
        self.assertEqual(form["registry_token"].value(), token)
        self.assertEqual(form.fields["registry_token"].widget.input_type, "text")
        self.assertIn("no-store", page["Cache-Control"])
        self.assertNotContains(self.client.get(self.list), token)

        management = page.context["inline_admin_formsets"][0].formset
        formsets = {field.html_name: field.value() for field in management.management_form}
        for inline_form in management.forms:
            formsets.update({field.html_name: field.value() for field in inline_form.hidden_fields()})
        invalid = self.client.post(edit, {**data, **formsets, "registry_token": ""})
        self.assertEqual(set(invalid.context["adminform"].form.errors), {"registry_token"})
        self.assertNotContains(invalid, token)
        task.refresh_from_db()
        self.assertEqual(decrypt_secret(task.registry_token_encrypted), token)

        self.client.force_login(self.reader)
        self.assertNotContains(self.client.get(edit), token)
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.post(edit, {**data, **formsets, "registry_auth": "anonymous"}), self.list)
        task.refresh_from_db()
        self.assertEqual((task.registry_auth, task.registry_username, task.registry_token_encrypted), ("anonymous", "", ""))

    def test_source_specific_modes_validate_and_preview_reports_results(self):
        npm_data = {
            **self.data, "source": "npm", "registry_target": "@scope/package", "registry_auth": "anonymous",
            "registry_url": "https://registry.example.test/npm", "registry_mode": "dist_tag", "registry_tag": "next",
        }
        invalid = self.client.post(self.add, {**npm_data, "registry_mode": "digest"})
        self.assertEqual(set(invalid.context["adminform"].form.errors), {"registry_mode"})
        invalid = self.client.post(self.add, {**npm_data, "registry_tag": "@invalid"})
        self.assertEqual(set(invalid.context["adminform"].form.errors), {"registry_tag"})
        self.assertRedirects(self.client.post(self.add, npm_data), self.list)
        task = MonitorTask.objects.get()
        self.assertEqual(task.registry_url, "https://registry.example.test/npm/")
        task.connection_preview = {
            "request_ok": True, "target": "@scope/package", "mode": "dist_tag", "network": "Fixture proxy",
            "received": 3, "eligible": 1, "excluded": {"prerelease": 2}, "samples": ["<candidate>"],
            "current": "2.1.0", "tag": "next", "cached": True, "complete": True, "rate_limited": False,
        }
        task.save(update_fields=["connection_preview"])
        page = self.client.get(reverse("admin:monitoring_monitortask_change", args=(task.pk,)))
        for expected in ("@scope/package", "dist-tag 指向变化", "Fixture proxy", "获取 3", "符合条件 1", "预发布或开发版 2",
                         "&lt;candidate&gt;", "next", "2.1.0", "使用缓存", "完整读取", "未触发限流"):
            self.assertContains(page, expected)

    def test_public_sources_ignore_authentication_and_inapplicable_modes(self):
        forged = {"registry_token": "invalid token" * 1000, "registry_username": "x" * 1000,
                  "registry_auth": "invalid", "registry_mode": "invalid", "checks": ["wrong"]}
        for source, target, extras, normalized in (
            ("pypi", "Fixture_Pkg", {"registry_include_yanked": "on"}, "fixture-pkg"),
            ("maven", "Demo-Artifact", {"maven_group": "Org.Example", "registry_exclude": "*-RC*"}, "Demo-Artifact"),
        ):
            with self.subTest(source=source):
                self.assertRedirects(self.client.post(self.add, {
                    **self.data, **forged, **extras, "source": source, "registry_target": target,
                }), self.list)
                task = MonitorTask.objects.get(source=source)
                self.assertEqual(task.registry_target, normalized)
                self.assertEqual(task.registry_auth, "anonymous")
                rules = task.detections.get().rules
                self.assertEqual(rules["mode"], "new")
                if source == "pypi":
                    self.assertIs(rules["include_yanked"], True)
                    self.assertIs(rules["include_prereleases"], False)
                else:
                    self.assertEqual(task.maven_group, "Org.Example")
                    self.assertEqual(rules["exclude"], "*-RC*")
