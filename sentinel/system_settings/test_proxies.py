from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db.models import ProtectedError
from django.test import TestCase, override_settings
from django.urls import reverse

from sentinel.monitoring.models import MonitorTask
from sentinel.monitoring.proxies import get_proxy_config
from sentinel.monitoring.source_errors import SourceError

from .models import ProxyServer


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class ProxyAdminTests(TestCase):
    def test_form_stores_real_values_clears_auth_and_protects_bindings(self):
        self.client.force_login(get_user_model().objects.create_superuser("proxy-admin"))
        add = reverse("admin:system_settings_proxyserver_add")
        fields = {
            "name": "Local relay", "alias": "relay", "scheme": "socks5", "host": "127.0.0.1",
            "port": 1080, "auth": "password", "username": "u@relay", "password": "p@?/%& value",
            "enabled": "on", "notes": "Test only",
        }
        invalid = self.client.post(add, {**fields, "port": 65536})
        self.assertTrue(invalid.context["adminform"].form.has_error("port", "max_value"))
        self.assertContains(invalid, "p@?/%&amp; value")
        self.assertRedirects(self.client.post(add, fields), reverse("admin:system_settings_proxyserver_changelist"))
        proxy = ProxyServer.objects.get()
        self.assertNotIn(fields["password"], proxy.encrypted_password)
        task = MonitorTask.objects.create(name="Using relay", proxy=proxy)
        config = get_proxy_config(task)
        self.assertEqual((config.username, config.password), (fields["username"], fields["password"]))
        self.assertNotIn(config.password, repr(config))

        edit = reverse("admin:system_settings_proxyserver_change", args=[proxy.pk])
        response = self.client.get(edit)
        self.assertContains(response, 'type="text" name="password"')
        self.assertContains(response, "p@?/%&amp; value")
        self.assertContains(response, "u@relay")
        self.assertFalse(ProxyServer.objects.filter(pk=proxy.pk, encrypted_password="").exists())
        protected = self.client.get(reverse("admin:system_settings_proxyserver_delete", args=[proxy.pk]))
        self.assertContains(protected, task.name)
        with self.assertRaises(ProtectedError):
            proxy.delete()

        self.assertEqual(self.client.post(edit, {**fields, "auth": "none", "enabled": ""}).status_code, 302)
        proxy.refresh_from_db()
        self.assertEqual((proxy.username, proxy.encrypted_password), ("", ""))
        self.assertEqual(task.proxy_id, proxy.pk)
        with self.assertRaisesMessage(SourceError, "代理已停用"):
            get_proxy_config(task)
        ProxyServer.objects.filter(pk=proxy.pk).update(enabled=True)
        self.assertEqual(get_proxy_config(task).password, "")

    def test_staff_with_view_only_permission_cannot_see_auth_material(self):
        user = get_user_model().objects.create_user("proxy-viewer", is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename="view_proxyserver"))
        proxy = ProxyServer.objects.create(
            name="Relay", alias="relay", host="::1", port=1080, auth="password",
            username="fixture-name", encrypted_password="fixture-secret",
        )
        self.client.force_login(user)
        edit = reverse("admin:system_settings_proxyserver_change", args=[proxy.pk])
        response = self.client.get(edit)
        self.assertContains(response, "::1")
        self.assertNotContains(response, "fixture-name")
        self.assertNotContains(response, "fixture-secret")
        self.assertEqual(self.client.post(edit, {"auth": "none"}).status_code, 403)


class ProxyConnectivityAdminTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("connectivity-admin")
        self.proxy = ProxyServer.objects.create(name="Relay", alias="relay", host="127.0.0.1", port=8080, enabled=False)
        self.url = reverse("admin:system_settings_proxyserver_changelist")
        self.client.force_login(self.admin)

    def submit(self, *proxies):
        return self.client.post(self.url, {
            "action": "test_proxy_connectivity",
            "_selected_action": [proxy.pk for proxy in proxies],
            "index": 0,
        }, follow=True)

    @patch("sentinel.system_settings.admin.probe_proxy", return_value=42)
    def test_test_action_is_explicit_and_can_check_a_disabled_proxy(self, probe):
        response = self.client.get(self.url)
        self.assertContains(response, 'data-bulk-action="test_proxy_connectivity"')
        self.assertContains(response, "测试代理连通性（Google）")
        self.assertNotContains(response, '<select name="action"')
        probe.assert_not_called()
        self.assertContains(self.submit(self.proxy), "HTTP 204，耗时 42 ms")
        probe.assert_called_once_with(self.proxy)
        self.proxy.refresh_from_db()
        self.assertFalse(self.proxy.enabled)

    @patch("sentinel.system_settings.admin.probe_proxy")
    def test_action_requires_change_permission_and_one_selection(self, probe):
        another = ProxyServer.objects.create(name="Other", alias="other", host="127.0.0.1", port=8081)
        self.assertContains(self.submit(self.proxy, another), "请每次选择一个代理进行测试")
        viewer = get_user_model().objects.create_user("connectivity-viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_proxyserver"))
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(self.url), 'data-bulk-action="test_proxy_connectivity"')
        self.submit(self.proxy)
        probe.assert_not_called()

    @patch("sentinel.system_settings.admin.probe_proxy", side_effect=SourceError("timeout", "连接 Google 超时。"))
    def test_failed_probe_displays_its_result(self, probe):
        self.assertContains(self.submit(self.proxy), "「Relay」测试失败。连接 Google 超时。")
        probe.assert_called_once_with(self.proxy)
