import os
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings
from django.urls import NoReverseMatch, reverse

from sentinel.monitoring.credentials import encrypt_managed_credential, read_managed_credential
from sentinel.monitoring.models import CredentialReference, MonitorTask


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class ManagedCredentialAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("credential-admin")

    def setUp(self):
        self.client.force_login(self.admin)
        self.add_url = reverse("admin:monitoring_credentialreference_add")
        self.list_url = reverse("admin:monitoring_credentialreference_changelist")

    def test_add_form_limits_types_and_encrypts_new_token(self):
        response = self.client.get(self.add_url)
        form = response.context["adminform"].form
        self.assertEqual(form.fields["name"].label, "名称")
        self.assertEqual(form.fields["kind"].label, "类型")
        self.assertEqual(list(form.fields["kind"].choices), [
            ("token", "API Token"), ("ssh_key", "SSH密钥"), ("account", "通用账号密码"),
        ])
        self.assertNotIn("env_name", form.fields)
        self.assertNotIn("alias", form.fields)
        self.assertContains(response, 'data-credential-kind="token"')
        self.assertEqual(form.fields["token"].widget.input_type, "text")
        self.assertEqual(form.fields["password"].widget.input_type, "text")
        self.assertNotContains(response, 'type="password"')

        raw = "manual-token-value-not-for-display"
        response = self.client.post(self.add_url, {
            "name": "Repository token", "kind": "token", "token": f" {raw}\n",
            "env_name": "FORGED_ENV_NAME", "encrypted_data": "forged material", "password": "\x00inactive",
        })
        self.assertRedirects(response, self.list_url)
        credential = CredentialReference.objects.get()
        self.assertEqual(credential.env_name, "")
        self.assertNotIn(raw, credential.encrypted_data)
        self.assertEqual(read_managed_credential(credential), {"token": raw})
        self.assertNotContains(self.client.get(self.list_url), raw)
        edit = self.client.get(self.change_url(credential))
        self.assertContains(edit, f'value="{raw}"')
        self.assertEqual(edit.context["adminform"].form["token"].value(), raw)
        self.assertNotContains(edit, "查看凭据内容")

    def test_invalid_posts_redisplay_the_submitted_active_fields(self):
        private_key = "-----BEGIN TEST PRIVATE KEY-----\nsecret-key-content\n-----END TEST PRIVATE KEY-----\n"
        response = self.client.post(self.add_url, {"name": "", "kind": "ssh_key", "private_key": private_key})
        self.assertIn("name", response.context["adminform"].form.errors)
        self.assertContains(response, "<textarea")
        self.assertContains(response, private_key)
        self.assertEqual(response.context["adminform"].form["kind"].value(), "ssh_key")
        self.assertIn("no-store", response.headers["Cache-Control"])

        response = self.client.post(self.add_url, {"name": "Account", "kind": "account", "username": "sensitive-user"})
        self.assertIn("password", response.context["adminform"].form.errors)
        self.assertContains(response, 'value="sensitive-user"')
        for token in ("   ", "secret token", "密钥"):
            response = self.client.post(self.add_url, {"name": "Token", "kind": "token", "token": token})
            self.assertIn("token", response.context["adminform"].form.errors)
        with override_settings(CREDENTIAL_KEY=""):
            response = self.client.post(self.add_url, {"name": "Token", "kind": "token", "token": "secret-token"})
        self.assertContains(response, "SENTINEL_CREDENTIAL_KEY")
        self.assertContains(response, 'value="secret-token"')
        self.assertFalse(CredentialReference.objects.exists())

        response = self.client.post(self.add_url, {
            "name": "Git SSH key", "kind": "ssh_key", "private_key": private_key,
        })
        self.assertRedirects(response, self.list_url)
        credential = CredentialReference.objects.get()
        self.assertEqual(read_managed_credential(credential), {"private_key": private_key})
        self.assertContains(self.client.get(self.change_url(credential)), private_key)

    def test_account_fields_are_required_and_unchanged_edit_preserves_ciphertext(self):
        original = {"username": "original-user", "password": "original-password"}
        credential = CredentialReference.objects.create(
            name="Account", kind="account", encrypted_data=encrypt_managed_credential(original),
        )
        task = MonitorTask.objects.create(name="Repository", git_username_credential=credential)
        ciphertext = credential.encrypted_data
        url = self.change_url(credential)

        edit = self.client.get(url)
        for value in original.values():
            self.assertContains(edit, f'value="{value}"')
        blank = self.client.post(url, {"name": "Renamed account", "kind": "account"})
        self.assertEqual(set(blank.context["adminform"].form.errors), {"username", "password"})

        invalid = self.client.post(url, {"name": credential.name, "kind": "account", "password": "another-password"})
        self.assertIn("username", invalid.context["adminform"].form.errors)
        self.assertContains(invalid, 'value="another-password"')
        self.assertNotContains(invalid, "original-password")
        invalid = self.client.post(url, {"name": credential.name, "kind": "token"})
        self.assertIn("token", invalid.context["adminform"].form.errors)
        credential.refresh_from_db()
        self.assertEqual(credential.name, "Account")
        self.assertEqual(read_managed_credential(credential), original)

        unchanged = self.client.post(url, {"name": "Renamed account", "kind": "account", **original})
        self.assertRedirects(unchanged, self.list_url)
        credential.refresh_from_db()
        self.assertEqual(credential.name, "Renamed account")
        self.assertEqual(credential.encrypted_data, ciphertext)
        task.refresh_from_db()
        self.assertEqual(task.schedule_revision, 0)

        replacement = {"username": "second-user", "password": " second-password "}
        self.assertRedirects(self.client.post(url, {"name": credential.name, "kind": "account", **replacement}), self.list_url)
        credential.refresh_from_db()
        self.assertEqual(read_managed_credential(credential), replacement)

    def test_legacy_references_keep_identity_and_can_convert_supported_types(self):
        credential = CredentialReference.objects.create(alias="legacy-token", kind="token", env_name="OLD_GIT_TOKEN")
        MonitorTask.objects.create(name="Repository", owner="octocat", repo="project", token_credential=credential)
        url = self.change_url(credential)
        with patch.dict(os.environ, {"OLD_GIT_TOKEN": "old-token-value"}):
            edit = self.client.get(url)
        self.assertNotContains(edit, "OLD_GIT_TOKEN")
        self.assertContains(edit, 'value="old-token-value"')
        blank = self.client.post(url, {"name": "Migrated token", "kind": "token"})
        self.assertIn("token", blank.context["adminform"].form.errors)
        credential.refresh_from_db()
        self.assertEqual(credential.env_name, "OLD_GIT_TOKEN")

        response = self.client.post(url, {"name": "Migrated token", "kind": "ssh_key", "private_key": "test-key"})
        self.assertContains(response, "先解除该凭据的绑定，再修改类型")
        self.assertRedirects(self.client.post(url, {"name": "Migrated token", "kind": "token", "token": "local-token"}), self.list_url)
        credential.refresh_from_db()
        self.assertEqual(credential.alias, "legacy-token")
        self.assertEqual(credential.env_name, "")
        self.assertEqual(read_managed_credential(credential), {"token": "local-token"})

        webhook = CredentialReference.objects.create(alias="legacy-channel", kind="webhook", env_name="LEGACY_CHANNEL_URL")
        form = self.client.get(self.change_url(webhook)).context["adminform"].form
        self.assertIn("webhook", dict(form.fields["kind"].choices))
        self.assertRedirects(self.client.post(self.change_url(webhook), {"name": "Legacy channel", "kind": "webhook"}), self.list_url)
        webhook.refresh_from_db()
        self.assertEqual(webhook.env_name, "LEGACY_CHANNEL_URL")

    def test_legacy_username_is_available_only_for_an_existing_username_record(self):
        forged = self.client.post(self.add_url, {"name": "User", "kind": "username", "username": "old-user"})
        self.assertIn("kind", forged.context["adminform"].form.errors)
        credential = CredentialReference.objects.create(alias="legacy-username", kind="username", env_name="OLD_GIT_USER")
        url = self.change_url(credential)
        with patch.dict(os.environ, {"OLD_GIT_USER": "old-user"}):
            self.assertContains(self.client.get(url), 'value="old-user"')
        self.assertRedirects(self.client.post(url, {"name": "User", "kind": "username", "username": "local-user"}), self.list_url)
        credential.refresh_from_db()
        self.assertEqual(credential.env_name, "")
        self.assertEqual(read_managed_credential(credential), {"username": "local-user"})

    def test_edit_escapes_secret_uses_no_cache_and_requires_both_existing_permissions(self):
        raw = '<script>credential&value</script>'
        credential = CredentialReference.objects.create(
            name="Token to reveal", kind="token", encrypted_data=encrypt_managed_credential({"token": raw}),
        )
        with self.assertRaises(NoReverseMatch):
            reverse("admin:monitoring_credentialreference_reveal", args=[credential.pk])
        url = self.change_url(credential)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        response = client.get(url)
        self.assertContains(response, 'value="&lt;script&gt;credential&amp;value&lt;/script&gt;"')
        self.assertNotContains(response, "查看凭据内容")
        self.assertNotContains(response, raw)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(client.post(url).status_code, 403)

        viewer = get_user_model().objects.create_user("credential-viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_credentialreference"))
        self.client.force_login(viewer)
        metadata = self.client.get(url)
        self.assertContains(metadata, "Token to reveal")
        self.assertNotContains(metadata, "credential&amp;value")
        self.assertNotContains(metadata, 'id="id_token"')
        self.assertEqual(self.client.post(url).status_code, 403)

        updater = get_user_model().objects.create_user("credential-updater", is_staff=True)
        updater.user_permissions.add(Permission.objects.get(codename="change_credentialreference"))
        self.client.force_login(updater)
        editable = self.client.get(url)
        self.assertNotContains(editable, "credential&amp;value")
        self.assertNotContains(editable, raw)

    def change_url(self, credential):
        return reverse("admin:monitoring_credentialreference_change", args=[credential.pk])
