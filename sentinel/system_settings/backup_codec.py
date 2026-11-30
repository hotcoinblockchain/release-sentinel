import json
from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from math import isfinite
from secrets import token_bytes

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from django.views.decorators.debug import sensitive_variables


MAX_BACKUP_BYTES = 16 * 1024 * 1024
MIN_BACKUP_PASSWORD_LENGTH = 10
MAX_BACKUP_PASSWORD_LENGTH = 256

# Version 1 consists of the magic, a fixed-length salt, and a Fernet token.
_MAGIC = b"release-sentinel-backup\x00\x01"
_SALT_BYTES = 16
_HEADER_BYTES = len(_MAGIC) + _SALT_BYTES
_FERNET_OVERHEAD = 1 + 8 + 16 + 32  # Version, timestamp, IV and authentication tag.
_FERNET_BLOCK_BYTES = 16


class BackupError(ValueError):
    pass


@sensitive_variables()
def validate_backup_password(password):
    if not isinstance(password, str) or not MIN_BACKUP_PASSWORD_LENGTH <= len(password) <= MAX_BACKUP_PASSWORD_LENGTH:
        raise BackupError(f"备份密码长度须为 {MIN_BACKUP_PASSWORD_LENGTH} 至 {MAX_BACKUP_PASSWORD_LENGTH} 个字符。")
    try:
        password.encode("utf-8")
    except UnicodeEncodeError:
        raise BackupError("备份密码格式无效。") from None


@sensitive_variables()
def _cipher(password, salt):
    kdf = Scrypt(salt=salt, length=32, n=2**17, r=8, p=1)
    return Fernet(urlsafe_b64encode(kdf.derive(password.encode("utf-8"))))


@sensitive_variables()
def _check_json_value(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError
            key.encode("utf-8")
            _check_json_value(item)
    elif isinstance(value, list):
        for item in value:
            _check_json_value(item)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, float):
        if not isfinite(value):
            raise ValueError
    elif value is not None and not isinstance(value, int):
        raise ValueError


@sensitive_variables()
def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


@sensitive_variables()
def seal_backup(document: dict, password: str) -> bytes:
    validate_backup_password(password)
    try:
        if not isinstance(document, dict):
            raise ValueError
        _check_json_value(document)
        plaintext = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise BackupError("备份内容格式无效。") from None

    padded_bytes = (len(plaintext) // _FERNET_BLOCK_BYTES + 1) * _FERNET_BLOCK_BYTES
    token_size = 4 * ((_FERNET_OVERHEAD + padded_bytes + 2) // 3)
    if _HEADER_BYTES + token_size > MAX_BACKUP_BYTES:
        raise BackupError("备份文件超过允许的大小。")

    salt = token_bytes(_SALT_BYTES)
    return _MAGIC + salt + _cipher(password, salt).encrypt(plaintext)


def _open_envelope(raw):
    if not isinstance(raw, bytes) or not raw.startswith(_MAGIC):
        raise BackupError("备份文件格式无效或版本不受支持。")
    if len(raw) > MAX_BACKUP_BYTES:
        raise BackupError("备份文件超过允许的大小。")
    token = raw[_HEADER_BYTES:]
    try:
        decoded = b64decode(token, altchars=b"-_", validate=True)
    except Base64Error:
        raise BackupError("备份文件格式无效或已损坏。") from None
    block_bytes = len(decoded) - _FERNET_OVERHEAD
    if (
        block_bytes < _FERNET_BLOCK_BYTES or block_bytes % _FERNET_BLOCK_BYTES
        or decoded[0] != 0x80 or urlsafe_b64encode(decoded) != token
    ):
        raise BackupError("备份文件格式无效或已损坏。")
    return raw[len(_MAGIC):_HEADER_BYTES], token


@sensitive_variables()
def read_backup(raw: bytes, password: str) -> dict:
    salt, token = _open_envelope(raw)
    validate_backup_password(password)
    try:
        plaintext = _cipher(password, salt).decrypt(token)
    except InvalidToken:
        raise BackupError("备份密码不正确或文件已损坏。") from None

    try:
        document = json.loads(plaintext.decode("utf-8"), object_pairs_hook=_unique_json_object)
        if not isinstance(document, dict):
            raise ValueError
        _check_json_value(document)
    except (ValueError, RecursionError):
        raise BackupError("备份内容格式无效。") from None
    return document
