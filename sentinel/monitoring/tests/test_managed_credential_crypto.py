import os
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.test import SimpleTestCase, override_settings

from ..credentials import encrypt_managed_credential, read_managed_credential, resolve_environment
from ..source_errors import SourceError


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class ManagedCredentialCryptoTests(SimpleTestCase):
    def test_payloads_round_trip_without_storing_plaintext(self):
        payloads = {
            "token": {"token": "example-local-token"},
            "ssh_key": {"private_key": "example\nprivate\nkey\n"},
            "account": {"username": "用户名", "password": " example local password "},
        }
        for kind, values in payloads.items():
            with self.subTest(kind=kind):
                ciphertext = encrypt_managed_credential(values)
                self.assertNotEqual(ciphertext, encrypt_managed_credential(values))
                for secret in values.values():
                    self.assertNotIn(secret, ciphertext)
                reference = SimpleNamespace(kind=kind, encrypted_data=ciphertext)
                self.assertEqual(read_managed_credential(reference), values)

    def test_invalid_or_wrong_encryption_key_raises_without_disclosing_token(self):
        values = {"token": "example-local-token"}
        ciphertext = encrypt_managed_credential(values)
        for key in ("", "malformed-key", Fernet.generate_key()):
            with self.subTest(configured=bool(key)), override_settings(CREDENTIAL_KEY=key):
                reference = SimpleNamespace(kind="token", encrypted_data=ciphertext)
                with self.assertRaises(SourceError) as error:
                    read_managed_credential(reference)
                self.assertEqual(error.exception.category, "configuration")
                self.assertNotIn(values["token"], str(error.exception))
                self.assertNotIn(ciphertext, str(error.exception))

    def test_cannot_use_payload_with_different_credential_type(self):
        ciphertext = encrypt_managed_credential({"token": "example-local-token"})
        reference = SimpleNamespace(kind="account", encrypted_data=ciphertext)
        with self.assertRaisesRegex(SourceError, "格式无效"):
            read_managed_credential(reference)

    @patch.dict(os.environ, {"TEST_CAPTURED_TOKEN": "example-legacy-token"})
    def test_resolve_token_prefers_managed_and_keeps_legacy_env_working(self):
        kwargs = {"kind": "token", "purpose": "test token"}
        reference = SimpleNamespace(kind="token", env_name="TEST_CAPTURED_TOKEN", encrypted_data="")
        with override_settings(CREDENTIAL_KEY=""):
            self.assertEqual(resolve_environment(reference, "", **kwargs), "example-legacy-token")
        reference.encrypted_data = encrypt_managed_credential({"token": "example-local-token"})
        self.assertEqual(resolve_environment(reference, "", **kwargs), "example-local-token")
        with override_settings(CREDENTIAL_KEY=""):
            with self.assertRaises(SourceError):
                resolve_environment(reference, "", **kwargs)
