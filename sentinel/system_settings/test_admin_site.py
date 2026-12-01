from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from sentinel.build_info import BuildInfo
from sentinel.monitoring.roles import OVERVIEW_PERMISSIONS


class AdminNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.superuser = users.create_superuser("menu-admin")
        cls.viewer = users.create_user("menu-channel-viewer", is_staff=True)
        cls.viewer.user_permissions.add(Permission.objects.get(codename="view_webhookchannel"))
        cls.staff = users.create_user("menu-staff", is_staff=True)
        cls.group_viewer = users.create_user("menu-group-viewer", is_staff=True)
        cls.group_viewer.user_permissions.add(Permission.objects.get(content_type__app_label="auth", codename="view_group"))
        cls.operator = users.create_user("menu-overview-user", is_staff=True)
        cls.operator.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="monitoring", codename__in=[perm.split(".")[1] for perm in OVERVIEW_PERMISSIONS],
        ))
        cls.non_staff = users.create_user("menu-non-staff")
        cls.inactive_staff = users.create_user("menu-inactive", is_staff=True, is_active=False)

    def setUp(self):
        self.client.force_login(self.superuser)
        self.index = reverse("admin:index")
        self.overview = reverse("admin:monitoring_overview")
        self.channels = reverse("admin:monitoring_webhookchannel_changelist")
        self.about = reverse("admin:system_settings_about")

    def menu(self, response):
        return {
            group.get("title"): [item["title"] for item in group["items"]]
            for group in response.context["sidebar_navigation"]
        }

    def test_index_routes_to_overview_and_sidebar_shows_only_business_pages(self):
        response = self.client.get(self.index, follow=True)
        self.assertEqual(response.redirect_chain, [(self.overview, 302)])
        self.assertEqual(self.menu(response), {
            None: ["运行概览"],
            "监控管理": ["监控任务", "事件记录", "队列记录"],
            "通知管理": ["通知通道", "投递记录"],
            "系统设置": ["代理管理", "LLM 接入", "访问凭据", "API 管理", "用户与权限", "数据维护", "系统信息"],
        })
        self.assertFalse(response.context["sidebar_navigation"][0].get("collapsible"))
        self.assertTrue(all(group["collapsible"] for group in response.context["sidebar_navigation"][1:]))
        self.assertContains(response, 'aria-controls="nav-sidebar"')
        self.assertEqual(self.channels, "/admin/monitoring/webhookchannel/")
        for model in ("detection", "observedobject", "workerheartbeat"):
            with self.subTest(model=model):
                self.assertEqual(self.client.get(reverse(f"admin:monitoring_{model}_changelist")).status_code, 200)

    def test_homepage_fallback_and_navigation_follow_staff_permissions(self):
        self.client.force_login(self.viewer)
        response = self.client.get(self.index, follow=True)
        self.assertEqual(response.redirect_chain, [(self.channels, 302)])
        self.assertEqual(self.menu(response), {"通知管理": ["通知通道"], "系统设置": ["系统信息"]})
        self.assertEqual(self.client.get(reverse("admin:monitoring_webhookchannel_add")).status_code, 403)
        self.assertEqual(self.client.get(self.overview).status_code, 403)

        self.client.force_login(self.staff)
        response = self.client.get(self.index, follow=True)
        self.assertEqual(response.redirect_chain, [(self.about, 302)])
        self.assertEqual(self.menu(response), {"系统设置": ["系统信息"]})
        self.assertEqual(self.client.get(self.channels).status_code, 403)

        self.client.force_login(self.operator)
        response = self.client.get(self.index, follow=True)
        self.assertEqual(response.redirect_chain, [(self.overview, 302)])
        self.assertEqual(self.menu(response)["通知管理"], ["投递记录"])

    def test_user_and_group_tabs_keep_native_permissions(self):
        user_list = reverse("admin:auth_user_changelist")
        group_list = reverse("admin:auth_group_changelist")
        for path in (user_list, group_list):
            response = self.client.get(path)
            self.assertContains(response, f'href="{user_list}"')
            self.assertContains(response, f'href="{group_list}"')

        self.client.force_login(self.group_viewer)
        response = self.client.get(self.index, follow=True)
        self.assertEqual(response.redirect_chain, [(group_list, 302)])
        self.assertEqual(self.menu(response), {"系统设置": ["用户与权限", "系统信息"]})
        self.assertNotContains(response, f'href="{user_list}"')
        self.assertEqual(self.client.get(user_list).status_code, 403)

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
