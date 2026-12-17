from cryptography.fernet import Fernet
from django.test import TestCase, override_settings

from sentinel.monitoring.credentials import decrypt_secret, encrypt_secret

from .backup_codec import BackupError
from .backup_resources import export_provider_rows, export_proxy_rows, restore_provider_rows, restore_proxy_rows
from .models import LLMProvider, ProxyServer


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class BackupResourceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.proxy = ProxyServer.objects.create(
            name="Fixture proxy", alias="p" * 100, scheme="socks5", host="proxy.example.test", port=1080,
            auth="password", username="fixture-user", encrypted_password=encrypt_secret("代理密码"),
            enabled=False, notes="Fixture notes",
        )
        cls.provider = LLMProvider.objects.create(
            name="Fixture model", alias="model", proxy=cls.proxy, enabled=False, model="test-model",
            base_url="https://models.example.test/gateway/v1", timeout_seconds=33, wait_seconds=57,
            max_input_chars=500, max_output_tokens=1000, output_token_parameter="max_completion_tokens",
            encrypted_api_key=encrypt_secret("fixture-model-key"),
        )

    def test_restore_preserves_settings_and_encrypts_secrets_with_target_key(self):
        LLMProvider.objects.create(name="Local model", alias="local", model="local", base_url="http://model.test/v1")
        proxies = export_proxy_rows()
        providers = export_provider_rows()
        self.assertEqual(proxies[0]["password"], "代理密码")
        self.assertEqual(providers[1]["api_key"], "fixture-model-key")
        self.assertNotIn("fallback_model", providers[1])
        self.assertEqual(providers[1]["proxy"], self.proxy.alias)

        LLMProvider.objects.all().delete()
        ProxyServer.objects.all().delete()
        with override_settings(CREDENTIAL_KEY=Fernet.generate_key()):
            self.assertEqual(restore_proxy_rows(proxies), 1)
            self.assertEqual(restore_provider_rows(providers), 2)
            self.assertEqual(restore_proxy_rows(proxies), 0)
            self.assertEqual(restore_provider_rows(providers), 0)
            restored_proxy = ProxyServer.objects.get(alias=self.proxy.alias)
            restored_provider = LLMProvider.objects.get(alias=self.provider.alias)
            self.assertEqual(restored_provider.proxy_id, restored_proxy.pk)
            self.assertEqual(decrypt_secret(restored_proxy.encrypted_password), "代理密码")
            self.assertEqual(decrypt_secret(restored_provider.encrypted_api_key), "fixture-model-key")
            self.assertNotEqual(restored_proxy.encrypted_password, self.proxy.encrypted_password)
            self.assertNotEqual(restored_provider.encrypted_api_key, self.provider.encrypted_api_key)
            self.assertEqual(export_proxy_rows(), proxies)
            self.assertEqual(export_provider_rows(), providers)

    def test_provider_resolves_preexisting_proxy_and_reports_missing_alias(self):
        providers = export_provider_rows()
        LLMProvider.objects.all().delete()
        with self.assertRaisesRegex(BackupError, "代理别名不存在"):
            restore_provider_rows([{**providers[0], "proxy": "missing"}])
        self.assertFalse(LLMProvider.objects.exists())
        self.assertEqual(restore_provider_rows(providers), 1)
        self.assertEqual(LLMProvider.objects.get().proxy_id, self.proxy.pk)

    def test_conflicts_and_invalid_resource_configurations_are_rejected(self):
        proxy, = export_proxy_rows()
        provider, = export_provider_rows()
        with self.assertRaisesRegex(BackupError, "配置不同的代理"):
            restore_proxy_rows([{**proxy, "password": "different"}])
        with self.assertRaisesRegex(BackupError, "配置不同的LLM 接入"):
            restore_provider_rows([{**provider, "api_key": "different"}])
        with self.assertRaisesRegex(BackupError, "重复的代理别名"):
            restore_proxy_rows([proxy, proxy])
        cases = (
            (restore_proxy_rows, {**proxy, "alias": "new-proxy", "port": True}),
            (restore_proxy_rows, {**proxy, "alias": "new-proxy", "port": 65536}),
            (restore_proxy_rows, {**proxy, "alias": "new-proxy", "password": ""}),
            (restore_provider_rows, {**provider, "alias": "new-model", "base_url": "ftp://model.test"}),
            (restore_provider_rows, {**provider, "alias": "new-model", "api_key": "bad\nkey"}),
            (restore_provider_rows, {**provider, "alias": "new-model", "output_token_parameter": "invalid"}),
        )
        for restore, row in cases:
            with self.subTest(id=row["alias"]), self.assertRaises(BackupError):
                restore([row])
        self.assertEqual(export_proxy_rows(), [proxy])
        self.assertEqual(export_provider_rows(), [provider])
