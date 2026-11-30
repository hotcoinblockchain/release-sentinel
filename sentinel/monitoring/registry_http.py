import time
import zlib
from datetime import timedelta

import httpx
from django.conf import settings
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .http_cache import cache_key, conditional_headers, refresh_cached_validators, store_cached_result
from .http_utils import retry_after_at
from .models import MonitorTask, RequestCache
from .source_errors import SourceError
from .source_http import PROXY_AUTHENTICATION_ERROR, PROXY_CONNECTION_ERROR


def _bounded_body(response, limit, deadline):
    if response.is_stream_consumed:
        # In-memory transports may already have decoded the representation.
        if len(response.content) > limit:
            raise OverflowError
        return response.content

    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in ("", "identity", "gzip"):
        raise ValueError("unsupported encoding")
    gzip = encoding == "gzip"
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if gzip else None
    body = bytearray()
    for chunk in response.iter_raw():
        if time.monotonic() >= deadline:
            raise TimeoutError
        if not gzip:
            if len(chunk) > limit - len(body):
                raise OverflowError
            body.extend(chunk)
            continue
        while chunk:
            if decoder.eof:
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            body.extend(decoder.decompress(chunk, limit - len(body) + 1))
            if len(body) > limit:
                raise OverflowError
            chunk = decoder.unused_data
    if gzip and not decoder.eof:
        raise ValueError("incomplete gzip")
    return bytes(body)


class RegistryHTTP:
    def __init__(self, http, source, *, auth_context="", preview=False):
        self.http = http
        self.source = source
        self.label = dict(MonitorTask.Source.choices).get(source, source)
        self.auth_context = auth_context
        self.preview = preview

    @sensitive_variables("headers", "params", "response")
    def request(self, method, url, *, headers=None, params=None):
        timeout = settings.REGISTRY_TIMEOUT
        deadline = time.monotonic() + timeout
        try:
            # A client is scoped to one task. Avoid cookies also carrying state between
            # the registry and a separate bearer-token endpoint.
            self.http.cookies.clear()
            with self.http.stream(
                method, url, headers={"Accept-Encoding": "gzip, identity", **(headers or {})},
                params=params, timeout=timeout, follow_redirects=False,
            ) as response:
                body = b""
                if response.is_success and method.upper() != "HEAD":
                    body = _bounded_body(response, settings.REGISTRY_MAX_BYTES, deadline)
                # Preserve validators/challenge/link headers and return decoded bytes.
                raw_headers = [(name, value) for name, value in response.headers.multi_items()
                               if name not in ("content-encoding", "content-length")]
                return httpx.Response(response.status_code, headers=raw_headers, content=body, request=response.request)
        except httpx.ProxyError:
            raise SourceError("proxy", PROXY_CONNECTION_ERROR) from None
        except (httpx.TimeoutException, TimeoutError):
            raise SourceError("timeout", f"{self.label} 元数据请求超时。") from None
        except (httpx.RequestError, httpx.InvalidURL):
            raise SourceError("network", f"{self.label} 元数据请求失败。") from None
        except OverflowError:
            raise SourceError("limit", f"{self.label} 元数据超过解压后正文上限。") from None
        except (ValueError, zlib.error):
            raise SourceError("parse", f"{self.label} 元数据正文编码无效。") from None

    def require_success(self, response):
        status = response.status_code
        if status == 200:
            return response
        if status == 429:
            now = timezone.now()
            retry_at = retry_after_at(response.headers.get("Retry-After"), now) or now + timedelta(minutes=1)
            raise SourceError("rate_limit", f"{self.label} 请求受限（HTTP 429）。", retry_at)
        if status == 407:
            raise SourceError("proxy", PROXY_AUTHENTICATION_ERROR)
        if status in (401, 403):
            raise SourceError("authorization", f"{self.label} 认证失败或拒绝读取（HTTP {status}）。")
        if status == 404:
            raise SourceError("resource", f"{self.label} 项目或指定标签不存在（HTTP 404）。")
        if 300 <= status < 400:
            raise SourceError("redirect", f"{self.label} 返回了不支持的重定向（HTTP {status}）。")
        raise SourceError("http", f"{self.label} 元数据请求失败（HTTP {status}）。")

    @sensitive_variables("headers", "response", "payload")
    def read(self, url, *, parse, headers=None, method="GET", request=None, validate=None, reuse=None):
        headers = headers or {}
        key = cache_key(["registry-v1", self.source, method, str(url), sorted(headers.items()), self.auth_context])
        cached = RequestCache.objects.filter(key=key).first()
        conditional = conditional_headers(cached)
        if request is None:
            def request(validators):
                return self.request(method, url, headers={**headers, **validators})

        response = request(conditional)
        if response.status_code == 304:
            if conditional and _valid(cached.payload, validate):
                try:
                    payload = cached.payload if reuse is None else reuse(cached.payload, response)
                except (ValueError, TypeError):
                    payload = None
                if _valid(payload, validate):
                    if not self.preview:
                        if payload != cached.payload:
                            RequestCache.objects.filter(pk=cached.pk).update(payload=payload)
                        refresh_cached_validators(cached, response.headers, timezone.now)
                    return payload, True
            response = request({})
            if response.status_code == 304:
                raise SourceError("cache", f"{self.label} 返回 304，但没有可用的条件缓存。")

        self.require_success(response)
        try:
            payload = parse(response)
            if not _valid(payload, validate):
                raise ValueError
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise SourceError("parse", f"{self.label} 元数据格式无效。") from None
        if not self.preview:
            store_cached_result(key, response.headers, payload)
        return payload, False


def _valid(payload, validate):
    return isinstance(payload, dict) and (validate is None or validate(payload))
