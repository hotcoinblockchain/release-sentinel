from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from sentinel.build_info import BuildInfo
from sentinel.monitoring.models import WebhookChannel


class AdminNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.superuser = users.create_superuser("menu-admin")
        cls.viewer = users.create_user("menu-channel-viewer", is_staff=True)
        cls.viewer.user_permissions.add(Permission.objects.get(codename="view_webhookchannel"))
        cls.staff = users.create_user("menu-staff", is_staff=True)
        cls.non_staff = users.create_user("menu-non-staff")
        cls.inactive_staff = users.create_user("menu-inactive", is_staff=True, is_active=False)

    def setUp(self):
        self.client.force_login(self.superuser)
        self.system_settings = reverse("admin:app_list", kwargs={"app_label": "system_settings"})
        self.monitoring = reverse("admin:app_list", kwargs={"app_label": "monitoring"})
        self.channels = reverse("admin:monitoring_webhookchannel_changelist")
        self.about = reverse("admin:system_settings_about")

    def app_models(self, response, app_label, context_key="app_list"):
        return next(app["models"] for app in response.context[context_key] if app["app_label"] == app_label)

    def test_index_sidebar_and_app_listing_move_the_channel_and_keep_about_last(self):
        for response, context_key in (
            (self.client.get(reverse("admin:index")), "app_list"),
            (self.client.get(self.system_settings), "app_list"),
            (self.client.get(self.channels), "available_apps"),
        ):
            with self.subTest(path=response.request["PATH_INFO"], context_key=context_key):
                system_models = self.app_models(response, "system_settings", context_key)
                channels = [entry for entry in system_models if entry.get("model") is WebhookChannel]
                self.assertEqual(len(channels), 1)
                self.assertEqual(channels[0]["admin_url"], self.channels)
                self.assertEqual(system_models[-1]["name"], "关于版本")
                self.assertEqual(system_models[-1]["admin_url"], self.about)

        monitoring = self.client.get(self.monitoring)
        self.assertFalse(any(entry.get("model") is WebhookChannel for entry in self.app_models(monitoring, "monitoring")))
        self.assertEqual(self.channels, "/admin/monitoring/webhookchannel/")

    def test_channel_navigation_keeps_native_permissions_for_staff(self):
        self.client.force_login(self.viewer)
        models = self.app_models(self.client.get(self.system_settings), "system_settings")
        self.assertEqual([entry["admin_url"] for entry in models], [self.channels, self.about])
        self.assertTrue(models[0]["view_only"])
        self.assertFalse(models[0]["add_url"])
        self.assertEqual(self.client.get(self.channels).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:monitoring_webhookchannel_add")).status_code, 403)
        self.assertEqual(self.client.get(self.monitoring).status_code, 404)

        self.client.force_login(self.staff)
        models = self.app_models(self.client.get(self.system_settings), "system_settings")
        self.assertEqual([entry["admin_url"] for entry in models], [self.about])
        self.assertEqual(self.client.get(self.channels).status_code, 403)

    @override_settings(SYSTEM_TIME_ZONE=ZoneInfo("Asia/Singapore"))
    @patch("sentinel.admin_site.get_build_info")
    def test_about_is_read_only_and_shows_build_time_in_system_timezone(self, build_info):
        commit = "a" * 40
        build_info.return_value = BuildInfo(
            version="1.2.3", commit=commit, built_at=datetime(2026, 2, 3, 19, 24, 30, tzinfo=UTC), packaged=True,
        )
        self.client.force_login(self.staff)
        response = self.client.get(self.about)
        self.assertContains(response, "版本号")
        self.assertContains(response, "1.2.3")
        self.assertContains(response, "Commit ID")
        self.assertContains(response, commit)
        self.assertContains(response, "打包发布时间")
        self.assertContains(response, "2026-02-04 03:24:30 +0800")
        self.assertContains(response, 'datetime="2026-02-04T03:24:30+08:00"')
        self.assertEqual(self.client.post(self.about).status_code, 405)

        self.client.logout()
        self.assertEqual(self.client.get(self.about).status_code, 302)
        for user in (self.non_staff, self.inactive_staff):
            with self.subTest(user=user):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.about).status_code, 302)

    @patch("sentinel.admin_site.get_build_info")
    def test_about_displays_missing_metadata_and_local_changes_explicitly(self, build_info):
        build_info.return_value = BuildInfo(version="0.1.0", commit="b" * 40, dirty=True)
        source = self.client.get(self.about)
        self.assertContains(source, "未打包（源码运行）")
        self.assertContains(source, "工作区有未提交的改动")
        self.assertNotContains(source, "<time ")

        build_info.return_value = BuildInfo(version=None, packaged=True)
        package = self.client.get(self.about)
        self.assertContains(package, "版本号不可用")
        self.assertContains(package, "提交号不可用")
        self.assertContains(package, "安装包未记录打包发布时间")
        self.assertNotContains(package, "<time ")
