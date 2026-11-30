from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from sentinel.monitoring.credentials import encrypt_managed_credential, encrypt_secret
from sentinel.monitoring.models import CredentialReference, MonitorTask, WebhookChannel

from .backup_codec import BackupError


class ConfigurationBackupAdminTests(TestCase):
    password = "backup password with trailing spaces  "

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.superuser = users.create_superuser("backup-admin")
        cls.staff = users.create_user("backup-staff", is_staff=True)
        cls.staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="system_settings", content_type__model="configurationbackup",
        ))

    def setUp(self):
        self.url = reverse("admin:system_settings_configurationbackup_changelist")
        self.client.force_login(self.superuser)

    def export(self, confirmation=None, **kwargs):
        return self.client.post(self.url, {
            "action": "export", "export-password": self.password,
            "export-password_confirmation": self.password if confirmation is None else confirmation,
        }, **kwargs)

    def restore(self, content=b"example encrypted backup", *, follow=False, **kwargs):
        return self.client.post(self.url, {
            "action": "restore", "restore-password": self.password,
            "restore-file": SimpleUploadedFile("configuration.rsbackup", content),
        }, follow=follow, **kwargs)

    def test_page_in_system_settings_is_only_available_to_superusers(self):
        menu = reverse("admin:system_settings_logretentionsettings_changelist")
        maintenance = self.client.get(menu, follow=True)
        self.assertContains(maintenance, "数据维护")
        self.assertContains(maintenance, self.url)
        page = self.client.get(self.url)
        self.assertContains(page, "备份与还原")
        self.assertContains(page, "下载备份")
        self.assertContains(page, "还原配置")
        self.assertContains(page, 'type="password"', count=3)
        self.assertEqual(self.client.get(f"{self.url}1/change/").status_code, 404)

        self.client.force_login(self.staff)
        self.assertNotContains(self.client.get(reverse("admin:index"), follow=True), self.url)
        for response in (self.client.get(self.url), self.export(), self.restore()):
            self.assertEqual(response.status_code, 403)

    @patch("sentinel.system_settings.admin.create_backup")
    def test_export_requires_matching_password_and_returns_uncacheable_attachment(self, create):
        mismatch = self.export(confirmation=self.password.rstrip())
        self.assertContains(mismatch, "两次输入的备份密码不一致")
        self.assertNotContains(mismatch, self.password)
        create.assert_not_called()

        create.return_value = b"example encrypted backup"
        result = self.export()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.content, create.return_value)
        self.assertEqual(result["Content-Type"], "application/octet-stream")
        self.assertEqual(result["Content-Disposition"], 'attachment; filename="release-sentinel-configuration.rsbackup"')
        self.assertIn("no-store", result["Cache-Control"])
        create.assert_called_once_with(self.password)

    @patch("sentinel.system_settings.admin.restore_backup")
    def test_restore_reports_counts_after_post_redirect_and_handles_backup_errors(self, restore):
        restore.side_effect = BackupError("备份文件无效或密码不正确。")
        failed = self.restore()
        self.assertContains(failed, "备份文件无效或密码不正确。")
        self.assertNotContains(failed, self.password)
        self.assertIn("no-store", failed["Cache-Control"])

        restore.reset_mock(side_effect=True)
        restore.return_value = SimpleNamespace(credentials=2, channels=1, tasks=3)
        success = self.restore(follow=True)
        self.assertRedirects(success, self.url)
        self.assertContains(success, "新增凭据 2 项、通知通道 1 个、监控任务 3 个")
        restore.assert_called_once_with(b"example encrypted backup", self.password)

    @patch("sentinel.system_settings.admin.restore_backup")
    def test_oversized_upload_does_not_reach_service(self, restore):
        with patch("sentinel.system_settings.admin.MAX_BACKUP_BYTES", 4):
            response = self.restore(content=b"too large")
        self.assertContains(response, "备份文件超过大小限制")
        restore.assert_not_called()

    @override_settings(CREDENTIAL_KEY=Fernet.generate_key())
    def test_downloaded_file_restores_all_configuration_through_admin(self):
        credential = CredentialReference.objects.create(
            alias="backup-smoke-token", name="Repository credential", kind=CredentialReference.Kind.TOKEN,
            encrypted_data=encrypt_managed_credential({"token": "isolated-smoke-fixture-token"}),
        )
        channel = WebhookChannel.objects.create(
            alias="backup-smoke-channel", name="Notification channel",
            encrypted_webhook_url=encrypt_secret("https://example.test/webhook"),
        )
        task = MonitorTask.objects.create(name="Monitored repository", owner="example", repo="project",
                                          token_credential=credential)
        task.channels.add(channel)
        task.detections.create(kind="tag")

        exported = self.export()
        self.assertEqual(exported["Content-Type"], "application/octet-stream")
        self.assertNotIn(b"isolated-smoke-fixture-token", exported.content)
        MonitorTask.objects.all().delete()
        WebhookChannel.objects.all().delete()
        CredentialReference.objects.all().delete()

        restored = self.restore(content=exported.content, follow=True)
        self.assertContains(restored, "新增凭据 1 项、通知通道 1 个、监控任务 1 个")
        task = MonitorTask.objects.get(config_id=task.config_id)
        self.assertFalse(task.enabled)
        self.assertEqual(task.token_credential.alias, credential.alias)
        self.assertEqual(task.channels.get().alias, channel.alias)

    @patch("sentinel.system_settings.admin.create_backup")
    @patch("sentinel.system_settings.admin.restore_backup")
    def test_both_post_operations_require_csrf(self, restore, create):
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.superuser)
        self.assertEqual(self.export().status_code, 403)
        self.assertEqual(self.restore().status_code, 403)
        create.assert_not_called()
        restore.assert_not_called()

        self.assertEqual(self.client.get(self.url).status_code, 200)
        create.return_value = b"example encrypted backup"
        restore.return_value = SimpleNamespace(credentials=0, channels=0, tasks=0)
        csrf_token = self.client.cookies["csrftoken"].value
        self.assertEqual(self.export(headers={"X-CSRFToken": csrf_token}).status_code, 200)
        self.assertEqual(self.restore(headers={"X-CSRFToken": csrf_token}).status_code, 302)
