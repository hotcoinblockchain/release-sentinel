from time import perf_counter

import httpx
from django.views.decorators.debug import sensitive_variables

from .proxies import proxy_config
from .source_errors import SourceError
from .source_http import PROXY_AUTHENTICATION_ERROR, PROXY_CONNECTION_ERROR, SOCKS_DEPENDENCY_ERROR, source_http_options


PROBE_URL = "https://www.google.com/generate_204"
PROBE_TIMEOUT = 5.0


@sensitive_variables("proxy", "options", "response")
def probe_proxy(record) -> int:
    proxy = proxy_config(record)
    options = source_http_options(proxy)
    try:
        with httpx.Client(timeout=PROBE_TIMEOUT, **options) as http:
            start = perf_counter()
            with http.stream("GET", PROBE_URL) as response:
                status = response.status_code
                elapsed = round((perf_counter() - start) * 1000)
    except ImportError:
        raise SourceError("configuration", SOCKS_DEPENDENCY_ERROR) from None
    except httpx.TimeoutException:
        raise SourceError("timeout", "代理连通测试超时。") from None
    except httpx.ProxyError:
        raise SourceError("proxy", PROXY_CONNECTION_ERROR) from None
    except httpx.RequestError:
        raise SourceError("network", "代理连通测试请求失败。") from None

    if status == httpx.codes.NO_CONTENT:
        return elapsed
    if status == httpx.codes.PROXY_AUTHENTICATION_REQUIRED:
        raise SourceError("proxy", PROXY_AUTHENTICATION_ERROR)
    if 300 <= status < 400:
        raise SourceError("redirect", f"代理连通测试收到重定向（HTTP {status}）。")
    raise SourceError("http", f"代理连通测试预期 HTTP 204，实际收到 HTTP {status}。")
