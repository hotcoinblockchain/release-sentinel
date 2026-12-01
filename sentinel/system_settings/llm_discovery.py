import re

from django.core.exceptions import ValidationError
from django.views.decorators.debug import sensitive_variables

from sentinel.monitoring.credentials import decrypt_secret
from sentinel.monitoring.proxies import proxy_config, proxy_for_alias
from sentinel.monitoring.source_errors import SourceError

from .llm import LLMError, get_model_list
from .models import LLMProvider


CONNECTION_FIELDS = {"base_url", "api_key", "proxy", "timeout_seconds"}


@sensitive_variables()
def discover_provider_models(payload, *, provider=None):
    if not isinstance(payload, dict):
        raise ValidationError({"body": ["请求正文必须为 JSON 对象。"]})

    errors = {name: ["不支持的字段。"] for name in sorted(payload.keys() - CONNECTION_FIELDS)}
    base_url = payload.get("base_url", provider.base_url if provider is not None else "")
    if not isinstance(base_url, str) or not base_url.strip():
        errors["base_url"] = ["请输入 API Base URL。"]
    else:
        base_url = base_url.strip()
        try:
            LLMProvider._meta.get_field("base_url").clean(base_url, provider)
        except ValidationError as error:
            errors["base_url"] = error.messages

    api_key = payload.get("api_key", "")
    if not isinstance(api_key, str):
        errors["api_key"] = ["API Key 必须为字符串。"]
    elif len(api_key) > 4096 or (api_key and re.fullmatch(r"[!-~]+", api_key) is None):
        errors["api_key"] = ["API Key 最多 4096 个字符，且不能含有空白或非 ASCII 字符。"]

    timeout_field = LLMProvider._meta.get_field("timeout_seconds")
    timeout = payload.get("timeout_seconds", provider.timeout_seconds if provider is not None else timeout_field.get_default())
    if type(timeout) is not int:
        errors["timeout_seconds"] = ["请求超时必须为整数。"]
    else:
        try:
            timeout_field.clean(timeout, provider)
        except ValidationError as error:
            errors["timeout_seconds"] = error.messages

    proxy = None
    if "proxy" in payload:
        try:
            proxy = proxy_for_alias(payload["proxy"])
        except ValueError as error:
            errors["proxy"] = [str(error)]
    if errors:
        raise ValidationError(errors)

    if "proxy" not in payload and provider is not None:
        proxy = provider.proxy
    try:
        if proxy is not None and not proxy.enabled:
            raise LLMError("configuration", "LLM 接入引用的代理不存在或已停用。")
        if "api_key" not in payload and provider is not None and provider.encrypted_api_key:
            api_key = decrypt_secret(provider.encrypted_api_key)
        proxy = proxy_config(proxy) if proxy is not None else None
    except SourceError as error:
        raise LLMError(error.category, str(error)) from None
    return get_model_list(base_url, api_key=api_key, proxy=proxy, timeout_seconds=timeout)
