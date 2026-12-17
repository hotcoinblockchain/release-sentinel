import asyncio
import json
from contextlib import aclosing, closing
from dataclasses import dataclass, field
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
MAX_MODEL_LIST_BYTES = 4 * 1024 * 1024
MAX_TEXT_CHARS = 32000


class LLMError(SourceError):
    def __init__(self, category, message, *, status_code=None, retry_after=None):
        super().__init__(category, message)
        self.message = message
        self.elapsed_ms = 0
        self.status_code = status_code
        self.retry_after = retry_after

    @property
    def allows_model_switch(self):
        # The alternate model uses the same endpoint. Respect explicit backpressure.
        if self.retry_after:
            return False
        if self.category == "http":
            return self.status_code in (408, 500, 502, 503, 504)
        return self.category in ("empty_output", "invalid_response", "network", "rate_limited", "timeout")


@dataclass(frozen=True)
class ModelConfig:
    endpoint: str
    model: str
    api_key: str = field(repr=False)
    proxy: ProxyConfig | None = field(repr=False)
    timeout_seconds: int
    max_input_chars: int
    max_output_tokens: int
    output_token_parameter: str
    fallback_model: str = ""


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    elapsed_ms: int


@dataclass(frozen=True)
class ModelList:
    models: tuple[str, ...]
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
    if provider.output_token_parameter not in LLMProvider.OutputTokenParameter.values:
        raise LLMError("configuration", "输出上限参数无效。")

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
        provider.max_output_tokens, provider.output_token_parameter, provider.fallback_model,
    )


def _check_status(status, *, retry_after=None):
    if 200 <= status < 300:
        return
    if status in (401, 403):
        raise LLMError("authorization", f"模型服务认证失败（HTTP {status}）。")
    if status == 407:
        raise LLMError("proxy", "模型服务的代理要求认证（HTTP 407）。")
    if status == 429:
        raise LLMError("rate_limited", "模型服务限流（HTTP 429）。", status_code=status, retry_after=retry_after)
    if 300 <= status < 400:
        raise LLMError("redirect", f"模型服务返回重定向（HTTP {status}）。")
    raise LLMError("http", f"模型服务返回 HTTP {status}。", status_code=status, retry_after=retry_after)


@sensitive_variables()
async def _request(method, endpoint, *, proxy, api_key, timeout, max_reply_bytes, **request_options):
    options = source_http_options(proxy)
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout, **options) as http:
        async with http.stream(method, endpoint, headers=headers, **request_options) as response:
            _check_status(response.status_code, retry_after=response.headers.get("Retry-After"))
            body = bytearray()
            async with aclosing(response.aiter_bytes(chunk_size=8192)) as chunks:
                async for chunk in chunks:
                    if len(body) + len(chunk) > max_reply_bytes:
                        raise LLMError("invalid_response", "模型响应超出大小限制。")
                    body.extend(chunk)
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
def _read_response(method, endpoint, *, proxy, api_key, timeout, max_reply_bytes, parse, **request_options):
    start = perf_counter()
    try:
        try:
            if timeout <= 0:
                raise TimeoutError
            # Closing the loop does not wait for a canceled DNS lookup's executor thread.
            with closing(asyncio.new_event_loop()) as loop:
                body = loop.run_until_complete(_request(
                    method, endpoint, proxy=proxy, api_key=api_key, timeout=timeout,
                    max_reply_bytes=max_reply_bytes, **request_options,
                ))
        except (TimeoutError, httpx.TimeoutException):
            raise LLMError("timeout", "模型请求超时。") from None
        except httpx.ProxyError:
            raise LLMError("proxy", "无法通过配置的代理调用模型。") from None
        except (httpx.RequestError, httpx.InvalidURL):
            raise LLMError("network", "无法连接模型服务或读取响应。") from None
        except (ImportError, UnicodeError, ValueError):
            raise LLMError("configuration", "模型连接参数或代理依赖无效。") from None
        parsed = parse(body)
    except SourceError as error:
        failure = error if isinstance(error, LLMError) else LLMError("configuration", "模型连接或代理配置无效。")
        failure.elapsed_ms = round((perf_counter() - start) * 1000)
        raise failure from None
    return parsed, round((perf_counter() - start) * 1000)


@sensitive_variables()
def generate(config, *, system_message, user_message, timeout_seconds=None):
    timeout = config.timeout_seconds if timeout_seconds is None else min(config.timeout_seconds, timeout_seconds)
    payload = {
        "model": config.model,
        "messages": [{"role": "system", "content": system_message}, {"role": "user", "content": user_message}],
        "stream": False,
        config.output_token_parameter: config.max_output_tokens,
    }
    (text, model), elapsed = _read_response(
        "POST", config.endpoint, proxy=config.proxy, api_key=config.api_key, timeout=timeout,
        max_reply_bytes=MAX_REPLY_BYTES, parse=lambda body: _read_completion(body, config), json=payload,
    )
    return Completion(text, model, elapsed)


@sensitive_variables()
def _read_models(body, api_key, proxy):
    try:
        entries = json.loads(body)["data"]
        if not isinstance(entries, list):
            raise ValueError
    except (KeyError, RecursionError, TypeError, ValueError):
        raise LLMError("invalid_response", "模型响应不是有效的模型列表。") from None

    max_length = LLMProvider._meta.get_field("model").max_length
    secrets = (api_key, proxy.password if proxy else "")
    models = set()
    for entry in entries:
        model = entry.get("id") if isinstance(entry, dict) else None
        if (isinstance(model, str) and 0 < len(model) <= max_length and model == model.strip()
                and model.isprintable() and not any(secret and secret in model for secret in secrets)):
            models.add(model)
    return tuple(sorted(models, key=lambda model: (model.casefold(), model)))


@sensitive_variables()
def get_model_list(base_url, *, api_key, proxy, timeout_seconds):
    base = str(httpx.URL(base_url)).rstrip("/").removesuffix("/chat/completions")
    models, elapsed = _read_response(
        "GET", f"{base}/models", proxy=proxy, api_key=api_key, timeout=timeout_seconds,
        max_reply_bytes=MAX_MODEL_LIST_BYTES, parse=lambda body: _read_models(body, api_key, proxy),
    )
    return ModelList(models, elapsed)


def probe_provider(provider):
    return generate(
        snapshot_provider(provider), system_message="请用一句简短的中文回复。", user_message="请确认你可以生成文本。",
    )
