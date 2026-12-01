from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.views.decorators.debug import sensitive_variables

from sentinel.monitoring.credentials import (
    MANAGED_FIELDS,
    decrypt_secret,
    encrypt_managed_credential,
    encrypt_secret,
    read_managed_credential,
)
from sentinel.monitoring.models import CredentialReference, WebhookChannel
from sentinel.monitoring.notifiers import normalize_telegram_bot_token, normalize_webhook_url
from sentinel.monitoring.source_errors import SourceError

from .backup_codec import BackupError, read_backup, seal_backup
from .backup_resources import export_provider_rows, export_proxy_rows, restore_provider_rows, restore_proxy_rows
from .backup_tasks import REFERENCE_KINDS, export_task_rows, restore_task_rows


FORMAT_VERSION = 2
LEGACY_SECTIONS = ("credentials", "channels", "tasks")
BACKUP_SECTIONS = ("proxies", "llm_providers", *LEGACY_SECTIONS)
CREDENTIAL_FIELDS = ("alias", "name", "kind", "env_name", "description")
CHANNEL_TEXT_FIELDS = ("alias", "name", "kind", "url_env", "signing_secret_env", "bot_token_env", "message_prefix", "chat_id")
CHANNEL_BOOLEAN_FIELDS = ("enabled", "is_default", "direct_webhook_config")
CHANNEL_FIELDS = (*CHANNEL_TEXT_FIELDS, *CHANNEL_BOOLEAN_FIELDS, "message_thread_id")
CHANNEL_VALUES = {
    "webhook_url": "encrypted_webhook_url",
    "signing_secret": "encrypted_signing_secret",
    "bot_token": "encrypted_bot_token",
}
CHANNEL_REFERENCES = {
    "url_credential": CredentialReference.Kind.WEBHOOK,
    "signing_credential": CredentialReference.Kind.SIGNING_SECRET,
    "bot_token_credential": CredentialReference.Kind.BOT_TOKEN,
}


@dataclass(frozen=True, slots=True)
class RestoreResult:
    credentials: int
    channels: int
    tasks: int
    proxies: int = 0
    llm_providers: int = 0


@sensitive_variables()
def _credential_row(credential):
    row = {field: getattr(credential, field) for field in CREDENTIAL_FIELDS}
    row["values"] = read_managed_credential(credential) if credential.encrypted_data else None
    return row


@sensitive_variables()
def _channel_row(channel):
    row = {field: getattr(channel, field) for field in CHANNEL_FIELDS}
    for field in CHANNEL_REFERENCES:
        reference = getattr(channel, field)
        row[field] = reference.alias if reference else None
    for name, field in CHANNEL_VALUES.items():
        ciphertext = getattr(channel, field)
        row[name] = decrypt_secret(ciphertext) if ciphertext else ""
    return row


@sensitive_variables()
def _export_credentials():
    return [_credential_row(credential) for credential in CredentialReference.objects.order_by("alias")]


@sensitive_variables()
def _export_channels():
    return [_channel_row(channel) for channel in WebhookChannel.objects.select_related(*CHANNEL_REFERENCES).order_by("alias")]


@transaction.atomic
@sensitive_variables()
def _configuration_document(sections):
    exporters = {
        "proxies": export_proxy_rows,
        "llm_providers": export_provider_rows,
        "credentials": _export_credentials,
        "channels": _export_channels,
        "tasks": export_task_rows,
    }
    return {
        "format_version": FORMAT_VERSION,
        **{name: export() if name in sections else [] for name, export in exporters.items()},
    }


@sensitive_variables()
def create_backup(password: str, *, sections=None) -> bytes:
    if sections is None:
        sections = BACKUP_SECTIONS
    if not sections or any(name not in BACKUP_SECTIONS for name in sections):
        raise BackupError("请选择至少一项有效的备份内容。")
    try:
        document = _configuration_document(sections)
    except SourceError:
        raise BackupError("无法读取数据库中已加密的配置，请检查当前服务的凭据加密密钥。") from None
    return seal_backup(document, password)


@sensitive_variables()
def _by_alias(rows, fields, label):
    records = {}
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or set(row) != fields:
            raise BackupError(f"备份中的第 {index} 条{label}格式无效。")
        alias = row["alias"]
        if not isinstance(alias, str) or not alias or len(alias) > 80:
            raise BackupError(f"备份中的第 {index} 条{label}别名无效。")
        if alias in records:
            raise BackupError(f"备份中存在重复的{label}别名。")
        records[alias] = row
    return records


def _validate_record(record, label):
    try:
        record.full_clean(validate_unique=False)
    except ValidationError:
        raise BackupError(f"备份中的{label}包含无效字段。") from None


@sensitive_variables()
def _restore_credentials(rows):
    records = _by_alias(rows, {*CREDENTIAL_FIELDS, "values"}, "凭据")
    credentials = CredentialReference.objects.in_bulk(records, field_name="alias")
    created = 0
    for alias, row in records.items():
        if any(not isinstance(row[field], str) for field in CREDENTIAL_FIELDS):
            raise BackupError("备份中的凭据包含无效字段。")
        values = row["values"]
        if values is not None and (
            not isinstance(values, dict) or values.keys() != MANAGED_FIELDS.get(row["kind"])
            or any(not isinstance(value, str) or not value for value in values.values())
        ):
            raise BackupError("备份中的凭据值格式无效。")
        existing = credentials.get(alias)
        if existing is not None:
            if _credential_row(existing) != row:
                raise BackupError(f"已存在配置不同的凭据 {alias}。")
            continue
        credential = CredentialReference(**{field: row[field] for field in CREDENTIAL_FIELDS})
        _validate_record(credential, "凭据")
        if values is not None:
            credential.encrypted_data = encrypt_managed_credential(values)
        credential.save(force_insert=True)
        credentials[alias] = credential
        created += 1
    return credentials, created


@sensitive_variables()
def _channel_configuration(row, credentials):
    if (
        any(not isinstance(row[field], str) for field in (*CHANNEL_TEXT_FIELDS, *CHANNEL_VALUES))
        or any(type(row[field]) is not bool for field in CHANNEL_BOOLEAN_FIELDS)
        or (row["message_thread_id"] is not None and type(row["message_thread_id"]) is not int)
    ):
        raise BackupError("备份中的通知通道包含无效字段。")
    config = {field: row[field] for field in CHANNEL_FIELDS}
    for field, kind in CHANNEL_REFERENCES.items():
        alias = row[field]
        if alias is None:
            continue
        reference = credentials.get(alias) if isinstance(alias, str) else None
        if reference is None or reference.kind != kind:
            raise BackupError("备份中的通知通道凭据引用缺失或类型不符。")
        config[field] = reference
    try:
        if row["webhook_url"]:
            normalize_webhook_url(row["webhook_url"])
        if row["bot_token"]:
            normalize_telegram_bot_token(row["bot_token"])
    except ValueError:
        raise BackupError("备份中的 Webhook URL 或 Telegram Bot Token 无效。") from None
    return config


@sensitive_variables()
def _restore_channels(rows, credentials):
    records = _by_alias(rows, {*CHANNEL_FIELDS, *CHANNEL_REFERENCES, *CHANNEL_VALUES}, "通知通道")
    channels = WebhookChannel.objects.select_related(*CHANNEL_REFERENCES).in_bulk(records, field_name="alias")
    created = 0
    for alias, row in records.items():
        config = _channel_configuration(row, credentials)
        existing = channels.get(alias)
        if existing is not None:
            if _channel_row(existing) != row:
                raise BackupError(f"已存在配置不同的通知通道 {alias}。")
            continue
        channel = WebhookChannel(**config)
        if channel.is_default and WebhookChannel.objects.filter(is_default=True).exists():
            raise BackupError("备份中的全局默认通道与当前设置冲突。")
        _validate_record(channel, "通知通道")
        for name, field in CHANNEL_VALUES.items():
            if value := row[name]:
                setattr(channel, field, encrypt_secret(value))
        channel.save(force_insert=True)
        channels[alias] = channel
        created += 1
    return channels, created


def _add_existing_references(model, records, aliases):
    missing = {alias for alias in aliases if isinstance(alias, str) and alias} - records.keys()
    records.update(model.objects.in_bulk(missing, field_name="alias"))


@sensitive_variables()
def _restore_associations(document):
    credentials, credential_count = _restore_credentials(document["credentials"])
    task_rows = [row for row in document["tasks"] if isinstance(row, dict)]
    channel_rows = [row for row in document["channels"] if isinstance(row, dict)]
    _add_existing_references(CredentialReference, credentials, (
        row.get(field) for rows, fields in ((task_rows, REFERENCE_KINDS), (channel_rows, CHANNEL_REFERENCES))
        for row in rows for field in fields
    ))
    channels, channel_count = _restore_channels(document["channels"], credentials)
    _add_existing_references(WebhookChannel, channels, (
        alias for row in task_rows if isinstance(row.get("channels"), list) for alias in row["channels"]
    ))
    task_count = restore_task_rows(document["tasks"], credentials, channels)
    return credential_count, channel_count, task_count


@transaction.atomic
@sensitive_variables()
def _restore_document(document):
    version = document.get("format_version")
    sections = LEGACY_SECTIONS if version == 1 else BACKUP_SECTIONS
    if (
        type(version) is not int or version not in (1, FORMAT_VERSION)
        or document.keys() != {"format_version", *sections}
        or any(not isinstance(document[group], list) for group in sections)
    ):
        raise BackupError("备份配置格式或版本无效。")
    proxy_count = restore_proxy_rows(document.get("proxies", []))
    provider_count = restore_provider_rows(document.get("llm_providers", []))
    return RestoreResult(*_restore_associations(document), proxies=proxy_count, llm_providers=provider_count)


@sensitive_variables()
def restore_backup(raw: bytes, password: str) -> RestoreResult:
    document = read_backup(raw, password)
    try:
        return _restore_document(document)
    except SourceError:
        raise BackupError("无法读取或保存加密配置，请检查目标服务的凭据加密密钥。") from None
    except (ValidationError, IntegrityError):
        raise BackupError("备份包含无效或冲突配置，整份备份未写入。") from None
