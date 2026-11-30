import httpx

from .proxies import tls_context
from .source_errors import SourceError


PROXY_CONNECTION_ERROR = "无法建立代理连接或代理拒绝了认证。"
PROXY_AUTHENTICATION_ERROR = "代理要求认证或拒绝了代理凭据（HTTP 407）。"
SOCKS_DEPENDENCY_ERROR = "无法加载 SOCKS5 运行依赖。"


def source_http_options(proxy=None):
    try:
        context = tls_context()
        options = {"trust_env": False, "verify": context, "follow_redirects": False}
        if proxy is not None:
            scheme = "socks5h" if proxy.scheme == "socks5" else proxy.scheme
            options["proxy"] = httpx.Proxy(
                httpx.URL(scheme=scheme, host=proxy.host, port=proxy.port),
                auth=(proxy.username, proxy.password) if proxy.username else None,
                ssl_context=context if scheme == "https" else None,
            )
        return options
    except (OSError, ValueError, httpx.InvalidURL):
        raise SourceError("configuration", "数据源 TLS 信任或任务代理配置无效。") from None
