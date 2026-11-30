from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import MAX_RETENTION_DAYS, LogRetentionSettings


class LogRetentionAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("retention-admin")
        cls.viewer = users.create_user("retention-viewer", is_staff=True)
        cls.viewer.user_permissions.add(Permission.objects.get(codename="view_logretentionsettings"))
        cls.unrelated = users.create_user("retention-unrelated", is_staff=True)
        cls.unrelated.user_permissions.add(Permission.objects.get(codename="view_monitortask"))

    def setUp(self):
        self.policy = LogRetentionSettings.objects.get(pk=1)
        self.client.force_login(self.admin)
        self.menu = reverse("admin:system_settings_logretentionsettings_changelist")
        self.settings_page = reverse("admin:system_settings_logretentionsettings_change", args=(self.policy.pk,))

    def test_admin_menu_opens_singleton_with_permanent_default(self):
        index = self.client.get(reverse("admin:index"), follow=True)
        self.assertContains(index, "数据维护")
        self.assertContains(index, self.menu)
        self.assertRedirects(self.client.get(self.menu), self.settings_page)
        page = self.client.get(self.settings_page)
        form = page.context["adminform"].form
        self.assertEqual(form["retention_policy"].value(), "forever")
        self.assertEqual([value for value, _ in form.fields["retention_policy"].choices], ["forever", "7", "30", "90", "custom"])
        self.assertContains(page, "最近完成清理")
        self.assertContains(page, reverse("admin:system_settings_configurationbackup_changelist"))
        self.assertNotContains(page, 'name="last_cleanup_at"')
        add = reverse("admin:system_settings_logretentionsettings_add")
        delete = reverse("admin:system_settings_logretentionsettings_delete", args=(self.policy.pk,))
        self.assertEqual(self.client.get(add).status_code, 403)
        self.assertEqual(self.client.post(delete).status_code, 403)
        self.assertEqual(LogRetentionSettings.objects.count(), 1)

    def test_preset_and_custom_policies_reset_cleanup_schedule_on_effective_change(self):
        last_cleanup = timezone.now()
        LogRetentionSettings.objects.filter(pk=1).update(retention_days=7, last_cleanup_at=last_cleanup)

        unchanged = self.client.post(self.settings_page, {"retention_policy": "7", "retention_days": "ignored"})
        self.assertRedirects(unchanged, self.menu, fetch_redirect_response=False)
        self.policy.refresh_from_db()
        self.assertEqual((self.policy.retention_days, self.policy.last_cleanup_at), (7, last_cleanup))

        for mode, value, expected in (("30", None, 30), ("custom", "11", 11), ("forever", None, None)):
            with self.subTest(mode=mode):
                LogRetentionSettings.objects.filter(pk=1).update(last_cleanup_at=last_cleanup)
                data = {"retention_policy": mode}
                if value is not None:
                    data["retention_days"] = value
                result = self.client.post(self.settings_page, data)
                self.assertRedirects(result, self.menu, fetch_redirect_response=False)
                self.policy.refresh_from_db()
                self.assertEqual((self.policy.retention_days, self.policy.last_cleanup_at), (expected, None))
                form = self.client.get(self.settings_page).context["adminform"].form
                self.assertEqual(form["retention_policy"].value(), mode)

    def test_invalid_custom_days_are_rejected_without_changing_the_policy(self):
        for value in ("", "0", "-1", "1.5", str(MAX_RETENTION_DAYS + 1), "invalid"):
            with self.subTest(value=value):
                response = self.client.post(self.settings_page, {"retention_policy": "custom", "retention_days": value})
                self.assertEqual(response.status_code, 200)
                form = response.context["adminform"].form
                self.assertIn("retention_days", form.errors)
                self.assertEqual(form["retention_policy"].value(), "custom")
        self.policy.refresh_from_db()
        self.assertIsNone(self.policy.retention_days)

    def test_view_permission_is_readonly_and_unrelated_staff_are_denied(self):
        self.client.force_login(self.viewer)
        self.assertRedirects(self.client.get(self.menu), self.settings_page)
        page = self.client.get(self.settings_page)
        self.assertContains(page, "永久保留")
        self.assertNotContains(page, reverse("admin:system_settings_configurationbackup_changelist"))
        self.assertNotContains(page, 'id="id_retention_policy"')
        self.assertEqual(self.client.post(self.settings_page, {"retention_policy": "7"}).status_code, 403)

        self.client.force_login(self.unrelated)
        self.assertEqual(self.client.get(self.menu).status_code, 403)
        self.assertEqual(self.client.get(self.settings_page).status_code, 403)

    def test_only_a_change_authorized_visit_repairs_the_missing_singleton(self):
        self.policy.delete()
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(self.menu).status_code, 404)
        self.assertFalse(LogRetentionSettings.objects.exists())

        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(self.menu), self.settings_page)
        self.assertIsNone(LogRetentionSettings.objects.get(pk=1).retention_days)
