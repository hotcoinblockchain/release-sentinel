import asyncio
import time
import zlib
from dataclasses import dataclass

import httpx
from django.conf import settings
from django.utils import timezone

from .http_cache import cache_key, conditional_headers, refresh_cached_validators, store_cached_result
from .http_utils import retry_after_at
from .models import RequestCache
from .source_config import normalize_web_url
from .source_errors import SourceError
from .source_http import PROXY_AUTHENTICATION_ERROR, PROXY_CONNECTION_ERROR, SOCKS_DEPENDENCY_ERROR, source_http_options
from .web_versions import extract_versions


REDIRECTS = {301, 302, 303, 307, 308}
HEADERS = {
    "Accept": "text/html, text/plain, application/xhtml+xml",
    "Accept-Encoding": "gzip, identity",
    "User-Agent": "release-sentinel/0.1",
}


@dataclass(frozen=True)
class Page:
    status: int
    url: str
    headers: httpx.Headers
    text: str = ""


def _error(category, message, *, url="", request_ok=False, retry_at=None):
    return SourceError(category, message, retry_at, preview={"request_ok": request_ok, "final_url": url})


async def _body(response, limit):
    if response.is_stream_consumed:
        # An in-memory transport can return an already decoded response.
        if len(response.content) > limit:
            raise OverflowError
        return response.content

    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in ("", "identity", "gzip"):
        raise ValueError("Unsupported HTTP content encoding")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    output = bytearray()
    async for chunk in response.aiter_raw():
        if decoder is None:
            if len(chunk) > limit - len(output):
                raise OverflowError
            output.extend(chunk)
            continue
        while chunk:
            if decoder.eof:
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            output.extend(decoder.decompress(chunk, limit - len(output) + 1))
            if len(output) > limit:
                raise OverflowError
            chunk = decoder.unused_data
    if decoder is not None and not decoder.eof:
        raise ValueError("Incomplete gzip response")
    return output


def _valid_result(result, page, expected_strategy):
    if not isinstance(result, dict) or result.get("request_ok") is not True:
        return False
    if result.get("final_url") != page.url or result.get("strategy") != expected_strategy:
        return False
    counts = ("merged", "eligible", "valid", "matches")
    if any(type(result.get(key)) is not int or result[key] < 0 for key in counts):
        return False
    if not 0 <= result["merged"] <= result["eligible"] <= result["valid"] <= result["matches"]:
        return False

    versions = result.get("versions")
    samples = result.get("samples")
    if not isinstance(versions, list) or not isinstance(samples, list) or not result["valid"]:
        return False
    expected = result["merged"] if expected_strategy == "all" else min(result["merged"], 1)
    if len(versions) != expected or (expected_strategy == "single" and result["merged"] > 1):
        return False
    if any(not isinstance(sample, dict) or not all(
        isinstance(sample.get(key), str) for key in ("raw", "version", "url")
    ) for sample in samples):
        return False
    if any(
        not isinstance(entry, dict) or not isinstance(entry.get("version"), str) or not entry["version"]
        or not _nonempty_strings(entry.get("raw_versions")) or not _nonempty_strings(entry.get("links"))
        for entry in versions
    ):
        return False
    return len({entry["version"] for entry in versions}) == len(versions)


def _nonempty_strings(values):
    return isinstance(values, list) and bool(values) and all(isinstance(value, str) and value for value in values)


class WebSourceClient:
    def __init__(self, *, transport=None, http_options=None):
        self.transport = transport
        self.http_options = http_options

    def scan(self, task, detection):
        url = self._url(task.web_url)
        rules = detection.rules
        limits = (settings.WEB_MAX_BYTES, settings.WEB_MAX_MATCHES, settings.WEB_MAX_CANDIDATES)
        key = cache_key([
            "web-versions-v1", str(url), task.source, sorted(rules.items()), sorted(HEADERS.items()), limits,
        ])
        cached = RequestCache.objects.filter(key=key).first()
        conditional = {
            name: value for name, value in conditional_headers(cached).items()
            if value.isascii() and "\r" not in value and "\n" not in value
        }
        scope = cached.payload.get("final_url") if conditional and isinstance(cached.payload, dict) else None
        deadline = time.monotonic() + settings.WEB_TOTAL_TIMEOUT
        page = self._request(url, deadline, conditional, scope)
        if page.status == 304:
            strategy = rules.get("strategy", "single" if task.source == "web" else "all")
            if conditional and page.url == scope and _valid_result(cached.payload, page, strategy):
                refresh_cached_validators(cached, page.headers, timezone.now)
                return cached.payload
            page = self._request(url, deadline, {}, None)

        result = self._extract(task.source, rules, page)
        store_cached_result(key, page.headers, result)
        return result

    def preview(self, task, detection):
        deadline = time.monotonic() + settings.WEB_TOTAL_TIMEOUT
        page = self._request(self._url(task.web_url), deadline, {}, None)
        return self._extract(task.source, detection.rules, page)

    @staticmethod
    def _url(value):
        try:
            return httpx.URL(normalize_web_url(value))
        except (ValueError, httpx.InvalidURL) as exc:
            raise _error("configuration", "Invalid HTTP or HTTPS web source URL") from exc

    @staticmethod
    def _extract(source, rules, page):
        if page.status == 304:
            raise _error("cache", "Web source returned HTTP 304 without a usable cached response", url=page.url)
        return extract_versions(page.text, page.url, source, rules)

    def _request(self, url, deadline, conditional, scope):
        # Closing this loop does not wait for a stalled system DNS lookup after the HTTP deadline.
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(self._get_page(url, deadline, conditional, scope))
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    async def _get_page(self, url, deadline, conditional, scope):
        final_url, request_ok = "", False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _error("timeout", "Web request exceeded the total HTTP deadline")
        try:
            options = source_http_options() if self.http_options is None else self.http_options
            async with asyncio.timeout(remaining), httpx.AsyncClient(
                timeout=settings.WEB_TIMEOUT, transport=self.transport, **options,
            ) as client:
                for redirect in range(settings.WEB_MAX_REDIRECTS + 1):
                    client.cookies.clear()
                    headers = {**HEADERS, **conditional} if str(url) == scope else HEADERS
                    async with client.stream("GET", url, headers=headers) as response:
                        final_url, request_ok = str(response.url), response.status_code == 200
                        if response.status_code in REDIRECTS:
                            if redirect == settings.WEB_MAX_REDIRECTS:
                                raise _error("limit", "Web request exceeded the redirect limit", url=final_url)
                            url = self._redirect_url(response)
                            continue
                        return await self._read_page(response)
        except ImportError:
            raise _error("configuration", SOCKS_DEPENDENCY_ERROR, url=final_url) from None
        except httpx.ProxyError:
            raise _error("proxy", PROXY_CONNECTION_ERROR, url=final_url) from None
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise _error("timeout", "Web request timed out", url=final_url, request_ok=request_ok) from exc
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            raise _error("network", "Web request failed", url=final_url, request_ok=request_ok) from exc

    @staticmethod
    def _redirect_url(response):
        location = response.headers.get("Location")
        try:
            if not location:
                raise ValueError("Missing redirect location")
            return httpx.URL(normalize_web_url(str(response.url.join(location))))
        except (ValueError, httpx.InvalidURL) as exc:
            raise _error("resource", "Invalid HTTP redirect location", url=str(response.url)) from exc

    @staticmethod
    async def _read_page(response):
        status, url = response.status_code, str(response.url)
        if status == 304:
            return Page(status, url, response.headers)
        if status == 407:
            raise _error("proxy", PROXY_AUTHENTICATION_ERROR, url=url)
        if status == 429:
            retry_at = retry_after_at(response.headers.get("Retry-After"), timezone.now())
            raise _error("rate_limit", "Web source rate limited the request (HTTP 429)", url=url, retry_at=retry_at)
        if status != 200:
            raise _error("upstream", f"Unexpected web response (HTTP {status})", url=url)
        try:
            body = await _body(response, settings.WEB_MAX_BYTES)
            encoding = response.encoding or "utf-8"
            text = body.decode("utf-8-sig" if encoding.lower() == "utf-8" else encoding)
        except OverflowError as exc:
            raise _error("limit", "Web response exceeded the decoded body size limit", url=url, request_ok=True) from exc
        except (LookupError, UnicodeError, ValueError, zlib.error) as exc:
            raise _error("parse", "Web response body could not be decoded", url=url, request_ok=True) from exc
        return Page(status, url, response.headers, text)
