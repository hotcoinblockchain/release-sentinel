import re

from django.core.exceptions import ValidationError
from django.core.validators import validate_slug
from django.views.decorators.debug import sensitive_variables

from sentinel.monitoring.credentials import decrypt_secret, encrypt_secret

from .backup_codec import BackupError
from .models import LLMProvider, ProxyServer, validate_proxy_credentials


PROXY_FIELDS = {
    "alias": str, "name": str, "scheme": str, "host": str, "port": int,
    "auth": str, "username": str, "enabled": bool, "notes": str,
}
PROVIDER_FIELDS = {
    "alias": str, "name": str, "enabled": bool, "base_url": str, "model": str, "fallback_model": str,
    "timeout_seconds": int, "wait_seconds": int, "max_input_chars": int,
    "max_output_tokens": int, "output_token_parameter": str,
}


def backup_proxy_for_alias(alias):
    if alias is None:
        return None
    field = ProxyServer._meta.get_field("alias")
    if not isinstance(alias, str) or not alias or len(alias) > field.max_length:
        raise BackupError("代理引用必须是有效别名或 null（直连）。")
    try:
        validate_slug(alias)
    except ValidationError:
        raise BackupError("代理引用必须是有效别名或 null（直连）。") from None
    try:
        return ProxyServer.objects.get(alias=alias)
    except ProxyServer.DoesNotExist:
        raise BackupError("引用的代理别名不存在。请同时备份该代理，或在目标环境创建同别名的代理。") from None


@sensitive_variables()
def _proxy_row(proxy):
    return {
        **{field: getattr(proxy, field) for field in PROXY_FIELDS},
        "password": decrypt_secret(proxy.encrypted_password) if proxy.encrypted_password else "",
    }


@sensitive_variables()
def _provider_row(provider):
    return {
        **{field: getattr(provider, field) for field in PROVIDER_FIELDS},
        "proxy": provider.proxy.alias if provider.proxy_id is not None else None,
        "api_key": decrypt_secret(provider.encrypted_api_key) if provider.encrypted_api_key else "",
    }


@sensitive_variables()
def export_proxy_rows():
    return [_proxy_row(row) for row in ProxyServer.objects.order_by("alias")]


@sensitive_variables()
def export_provider_rows():
    rows = [_provider_row(row) for row in LLMProvider.objects.select_related("proxy").order_by("alias")]
    # Keep the legacy wire format when the optional feature is not used.
    for row in rows:
        if not row["fallback_model"]:
            del row["fallback_model"]
    return rows


@sensitive_variables()
def _proxy_from_row(row):
    password = row["password"]
    proxy = ProxyServer(**{field: row[field] for field in PROXY_FIELDS})
    if proxy.auth == ProxyServer.Auth.PASSWORD:
        validate_proxy_credentials(proxy.scheme, proxy.username, password)
    elif proxy.username or password:
        raise ValidationError("无认证的代理不能包含用户名或密码。")
    if password:
        proxy.encrypted_password = encrypt_secret(password)
    return proxy


@sensitive_variables()
def _provider_from_row(row):
    api_key = row["api_key"]
    if len(api_key) > 4096 or (api_key and re.fullmatch(r"[!-~]+", api_key) is None):
        raise ValidationError("API Key 格式无效。")
    provider = LLMProvider(
        **{field: row[field] for field in PROVIDER_FIELDS}, proxy=backup_proxy_for_alias(row["proxy"]),
    )
    if api_key:
        provider.encrypted_api_key = encrypt_secret(api_key)
    return provider


@sensitive_variables()
def _restore_rows(rows, *, queryset, fields, label, export_row, build_record):
    records = {}
    for index, row in enumerate(rows, start=1):
        if (not isinstance(row, dict) or row.keys() != fields.keys()
                or any(not isinstance(row[key], kind) if isinstance(kind, tuple) else type(row[key]) is not kind
                       for key, kind in fields.items())
                or any(isinstance(value, str) and "\x00" in value for value in row.values())):
            raise BackupError(f"备份中的第 {index} 条{label}格式无效。")
        alias = row["alias"]
        if alias in records:
            raise BackupError(f"备份中存在重复的{label}别名。")
        records[alias] = row

    existing = queryset.in_bulk(records, field_name="alias")
    created = 0
    for alias, row in records.items():
        if alias in existing:
            if export_row(existing[alias]) != row:
                raise BackupError(f"已存在配置不同的{label} {alias}。")
            continue
        try:
            record = build_record(row)
            record.full_clean(validate_unique=False)
        except ValidationError:
            raise BackupError(f"备份中的{label}包含无效字段。") from None
        record.save(force_insert=True)
        created += 1
    return created


def restore_proxy_rows(rows):
    return _restore_rows(
        rows, queryset=ProxyServer.objects.all(), fields={**PROXY_FIELDS, "password": str},
        label="代理", export_row=_proxy_row, build_record=_proxy_from_row,
    )


def restore_provider_rows(rows):
    # Older encrypted backups have no fallback. Apply the default before schema and conflict checks.
    rows = [{"fallback_model": "", **row} if isinstance(row, dict) else row for row in rows]
    return _restore_rows(
        rows, queryset=LLMProvider.objects.select_related("proxy"),
        fields={**PROVIDER_FIELDS, "proxy": (str, type(None)), "api_key": str},
        label="LLM 接入", export_row=_provider_row, build_record=_provider_from_row,
    )
