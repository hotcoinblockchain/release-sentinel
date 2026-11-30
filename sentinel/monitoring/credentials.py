import json
import os
from base64 import urlsafe_b64decode, urlsafe_b64encode
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

from .source_errors import SourceError


MANAGED_FIELDS = {
    "token": {"token"},
    "ssh_key": {"private_key"},
    "account": {"username", "password"},
    "username": {"username"},
}


def _credential_cipher():
    key = settings.CREDENTIAL_KEY
    if not key:
        raise SourceError("configuration", "未配置凭据加密密钥 SENTINEL_CREDENTIAL_KEY。")
    try:
        encoded = key.encode("ascii") if isinstance(key, str) else key
        if urlsafe_b64encode(urlsafe_b64decode(encoded)) != encoded:
            raise ValueError
        return Fernet(encoded)
    except (TypeError, ValueError):
        raise SourceError("configuration", "凭据加密密钥 SENTINEL_CREDENTIAL_KEY 格式无效。") from None


def _has_credential_values(values, fields):
    return (
        isinstance(values, dict)
        and values.keys() == fields
        and all(isinstance(value, str) and value for value in values.values())
    )


def encrypt_secret(value):
    return _credential_cipher().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext):
    cipher = _credential_cipher()
    try:
        return cipher.decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, TypeError, ValueError):
        raise SourceError("configuration", "无法解密已保存的凭据，请检查凭据加密密钥。") from None


def encrypt_managed_credential(values):
    if not any(_has_credential_values(values, fields) for fields in MANAGED_FIELDS.values()):
        raise SourceError("configuration", "凭据字段不完整或格式无效。")
    return encrypt_secret(json.dumps(values))


def read_managed_credential(reference):
    try:
        values = json.loads(decrypt_secret(reference.encrypted_data))
    except ValueError:
        raise SourceError("configuration", "已保存的凭据格式无效。") from None
    if not _has_credential_values(values, MANAGED_FIELDS.get(reference.kind)):
        raise SourceError("configuration", "已保存的凭据格式无效。")
    return values


def read_access_credential(reference):
    if reference.encrypted_data:
        return read_managed_credential(reference)
    value = os.environ.get(reference.env_name, "")
    if value.strip():
        if reference.kind in ("token", "username"):
            return {reference.kind: value}
        if reference.kind == "ssh_key":
            try:
                path = Path(value).expanduser()
                if not path.is_file():
                    raise ValueError
                with path.open(encoding="ascii") as key_file:
                    private_key = key_file.read(65537)
            except (OSError, ValueError, RuntimeError):
                pass
            else:
                header = private_key.partition("\n")[0]
                if len(private_key) <= 65536 and header.startswith("-----BEGIN ") and header.endswith("PRIVATE KEY-----"):
                    footer = header.replace("-----BEGIN ", "-----END ", 1)
                    if private_key.rstrip().endswith(footer):
                        return {"private_key": private_key}
    raise SourceError("configuration", "无法读取旧凭据，请填写实际值。")


def credential_environment_name(reference, legacy_env, *, kind, purpose):
    if reference is None:
        return legacy_env or ""
    if reference.kind != kind:
        raise SourceError("configuration", f"Invalid credential type for {purpose}")
    return reference.env_name


def resolve_environment(reference, legacy_env, *, kind, purpose, required=True):
    name = credential_environment_name(reference, legacy_env, kind=kind, purpose=purpose)
    if reference is not None and reference.encrypted_data:
        if kind not in ("token", "username"):
            raise SourceError("configuration", f"Invalid credential type for {purpose}")
        return read_managed_credential(reference)[kind]
    if name:
        value = os.environ.get(name)
        if not value or not value.strip():
            raise SourceError("configuration", f"{purpose} environment variable {name} is missing or empty")
        return value
    if required:
        raise SourceError("configuration", f"No environment variable configured for {purpose}")
    return ""
