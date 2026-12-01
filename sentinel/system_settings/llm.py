import asyncio
import json
from contextlib import closing
from dataclasses import dataclass, field, replace
from time import perf_counter

import httpx
from django.core.exceptions import ValidationError
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from sentinel.monitoring.credentials import decrypt_secret
from sentinel.monitoring.proxies import ProxyConfig, proxy_config
from sentinel.monitoring.source_errors import SourceError
from sentinel.monitoring.source_http import source_http_options

from .models import LLMProvider, validate_llm_base_url


MAX_REPLY_BYTES = 512 * 1024
MAX_TEXT_CHARS = 32000


class LLMError(SourceError):
    def __init__(self, category, message):
        super().__init__(category, message)
        self.message = message
        self.elapsed_ms = 0


@dataclass(frozen=True)
class ModelConfig:
    endpoint: str
    model: str
    api_key: str = field(repr=False)
    proxy: ProxyConfig | None = field(repr=False)
    timeout_seconds: int
    max_input_chars: int
    max_output_tokens: int


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    elapsed_ms: int


@transaction.atomic
def save_provider(provider):
    was_enabled = provider.pk is not None and LLMProvider.objects.select_for_update().filter(
        pk=provider.pk, enabled=True,
    ).exists()
    provider.save()
    if was_enabled and not provider.enabled:
        from sentinel.monitoring.release_summaries import cancel_provider_summaries

        cancel_provider_summaries(provider.pk)


@sensitive_variables("api_key", "proxy")
def snapshot_provider(provider):
    try:
        validate_llm_base_url(provider.base_url)
    except ValidationError as error:
        raise LLMError("configuration", error.messages[0]) from None

    proxy = None
    try:
        if provider.proxy_id is not None:
            record = provider.proxy
            if record is None or not record.enabled:
                raise SourceError("configuration", "LLM 接入引用的代理不存在或已停用。")
            proxy = proxy_config(record)
        api_key = decrypt_secret(provider.encrypted_api_key) if provider.encrypted_api_key else ""
    except SourceError as error:
        raise LLMError(error.category, str(error)) from None

    endpoint = str(httpx.URL(provider.base_url)).rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint = f"{endpoint}/chat/completions"
    return ModelConfig(
        endpoint, provider.model, api_key, proxy, provider.timeout_seconds, provider.max_input_chars,
        provider.max_output_tokens,
    )


def _check_status(status):
    if 200 <= status < 300:
        return
    if status in (401, 403):
        raise LLMError("authorization", f"模型服务认证失败（HTTP {status}）。")
    if status == 407:
        raise LLMError("proxy", "模型服务的代理要求认证（HTTP 407）。")
    if status == 429:
        raise LLMError("rate_limited", "模型服务限流（HTTP 429）。")
    if 300 <= status < 400:
        raise LLMError("redirect", f"模型服务返回重定向（HTTP {status}）。")
    raise LLMError("http", f"模型服务返回 HTTP {status}。")


@sensitive_variables()
async def _request(config, system_message, user_message, timeout):
    options = source_http_options(config.proxy)
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    payload = {
        "model": config.model,
        "messages": [{"role": "system", "content": system_message}, {"role": "user", "content": user_message}],
        "stream": False,
        "max_tokens": config.max_output_tokens,
    }
    async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout, **options) as http:
        async with http.stream("POST", config.endpoint, headers=headers, json=payload) as response:
            _check_status(response.status_code)
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                body.extend(chunk)
                if len(body) > MAX_REPLY_BYTES:
                    raise LLMError("invalid_response", "模型响应超出大小限制。")
    return body


@sensitive_variables()
def _read_completion(body, config):
    try:
        payload = json.loads(body)
        text = payload["choices"][0]["message"]["content"]
    except (IndexError, KeyError, RecursionError, TypeError, ValueError):
        raise LLMError("invalid_response", "模型响应不是有效的 Chat Completions 文本。") from None
    if text is None or (isinstance(text, str) and not text.strip()):
        raise LLMError("empty_output", "模型没有返回文本。")
    if not isinstance(text, str):
        raise LLMError("invalid_response", "模型响应不是有效的 Chat Completions 文本。")
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        model = config.model
    return (
        _safe_text(text, config)[:MAX_TEXT_CHARS],
        _safe_text(model, config)[:200],
    )


@sensitive_variables()
def _safe_text(value, config):
    secrets = [config.api_key]
    if config.proxy:
        secrets.append(config.proxy.password)
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[已隐藏]")
    return value.strip().encode("utf-8", errors="replace").decode("utf-8")


@sensitive_variables()
def generate(config, *, system_message, user_message, timeout_seconds=None):
    start = perf_counter()
    timeout = config.timeout_seconds if timeout_seconds is None else min(config.timeout_seconds, timeout_seconds)
    try:
        try:
            if timeout <= 0:
                raise TimeoutError
            # Closing the loop does not wait for a canceled DNS lookup's executor thread.
            with closing(asyncio.new_event_loop()) as loop:
                body = loop.run_until_complete(_request(config, system_message, user_message, timeout))
        except (TimeoutError, httpx.TimeoutException):
            raise LLMError("timeout", "模型请求超时。") from None
        except httpx.ProxyError:
            raise LLMError("proxy", "无法通过配置的代理调用模型。") from None
        except (httpx.RequestError, httpx.InvalidURL):
            raise LLMError("network", "无法连接模型服务或读取响应。") from None
        except (ImportError, UnicodeError, ValueError):
            raise LLMError("configuration", "模型连接参数或代理依赖无效。") from None
        text, model = _read_completion(body, config)
    except SourceError as error:
        failure = error if isinstance(error, LLMError) else LLMError("configuration", "模型连接或代理配置无效。")
        failure.elapsed_ms = round((perf_counter() - start) * 1000)
        raise failure from None
    return Completion(text, model, round((perf_counter() - start) * 1000))


def probe_provider(provider):
    config = replace(snapshot_provider(provider), max_output_tokens=min(provider.max_output_tokens, 64))
    return generate(
        config, system_message="请用一句简短的中文回复。", user_message="请确认你可以生成文本。",
    )
