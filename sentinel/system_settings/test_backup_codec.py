from unittest.mock import patch

from cryptography.fernet import Fernet
from django.test import SimpleTestCase, override_settings

from . import backup_codec
from .backup_codec import BackupError, read_backup, seal_backup, validate_backup_password


class BackupCodecTests(SimpleTestCase):
    password = "  备份口令 Unicode fixture  "
    document = {"version": 1, "credentials": [{"name": "Fixture", "token": "secret-fixture-token"}]}

    def test_portable_authenticated_encryption_preserves_unicode_and_password_whitespace(self):
        with override_settings(CREDENTIAL_KEY="export-side-key"):
            raw = seal_backup(self.document, self.password)
            another = seal_backup(self.document, self.password)
        self.assertNotEqual(raw, another)
        self.assertNotIn(b"secret-fixture-token", raw)
        self.assertNotIn(self.password.encode(), raw)
        with override_settings(CREDENTIAL_KEY="import-side-key"):
            self.assertEqual(read_backup(raw, self.password), self.document)
        with self.assertRaisesRegex(BackupError, "备份密码不正确或文件已损坏"):
            read_backup(raw, self.password.strip())

    def test_changed_salt_and_ciphertext_fail_authentication_without_echo(self):
        raw = seal_backup(self.document, self.password)
        salt_offset = len(backup_codec._MAGIC)
        bad_salt = raw[:salt_offset] + bytes([raw[salt_offset] ^ 1]) + raw[salt_offset + 1:]
        position = len(raw) - 20
        replacement = b"B" if raw[position:position + 1] == b"A" else b"A"
        bad_token = raw[:position] + replacement + raw[position + 1:]
        for damaged in (bad_salt, bad_token):
            with self.subTest(damaged_length=len(damaged)):
                with self.assertRaisesRegex(BackupError, "备份密码不正确或文件已损坏") as error:
                    read_backup(damaged, self.password)
                self.assertNotIn(self.password, str(error.exception))
                self.assertNotIn("secret-fixture-token", str(error.exception))

    def test_invalid_envelopes_and_oversized_exports_are_rejected_before_deriving_keys(self):
        prefix = backup_codec._MAGIC + b"0" * backup_codec._SALT_BYTES
        with patch.object(backup_codec, "_cipher") as derive, patch.object(backup_codec, "MAX_BACKUP_BYTES", 200):
            malformed = (b"{}", prefix, prefix + b"!", prefix + b"A" * 200)
            for raw in malformed:
                with self.subTest(raw_length=len(raw)), self.assertRaises(BackupError):
                    read_backup(raw, self.password)
            with self.assertRaisesRegex(BackupError, "超过允许的大小"):
                seal_backup({"value": "a" * 300}, self.password)
            derive.assert_not_called()

    def test_authenticated_payload_must_be_a_strict_json_object(self):
        cipher = Fernet(Fernet.generate_key())
        prefix = backup_codec._MAGIC + b"0" * backup_codec._SALT_BYTES
        malformed = (
            b'[{"version":1}]',
            b'{"credential":{"token":"first","token":"second"}}',
            b'{"number":NaN}',
            b'{"overflow":1e999}',
            b'{"surrogate":"\\ud800"}',
            b'{"invalid_utf8":"\xff"}',
        )
        with patch.object(backup_codec, "_cipher", return_value=cipher):
            for plaintext in malformed:
                with self.subTest(plaintext=plaintext), self.assertRaisesRegex(BackupError, "备份内容格式无效"):
                    read_backup(prefix + cipher.encrypt(plaintext), self.password)

    def test_sealing_rejects_invalid_data_and_passwords(self):
        for document in ({1: "not a string key"}, {"surrogate": "\ud800"}, {"number": float("inf")}, {"tuple": (1,)}):
            with self.subTest(document=document), self.assertRaisesRegex(BackupError, "备份内容格式无效"):
                seal_backup(document, self.password)
        for password in ("short", "a" * (backup_codec.MAX_BACKUP_PASSWORD_LENGTH + 1), "\ud800" * 10):
            with self.subTest(password_length=len(password)), self.assertRaises(BackupError):
                validate_backup_password(password)
