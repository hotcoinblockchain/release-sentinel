import os
import ssl
from dataclasses import dataclass, field

import certifi
from django.core.exceptions import ValidationError
from django.views.decorators.debug import sensitive_variables

from sentinel.system_settings.models import ProxyServer, validate_proxy_credentials, validate_proxy_host

from .credentials import decrypt_secret
from .source_errors import SourceError


@dataclass(frozen=True)
class ProxyConfig:
    scheme: str
    host: str
    port: int
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)


def tls_context():
    """Keep the HTTPX CA overrides while opting out of environment proxy discovery."""
    if cafile := os.environ.get("SSL_CERT_FILE"):
        return ssl.create_default_context(cafile=cafile)
    if capath := os.environ.get("SSL_CERT_DIR"):
        return ssl.create_default_context(capath=capath)
    return ssl.create_default_context(cafile=certifi.where())


def proxy_for_alias(alias):
    if alias is None:
        return None
    if not isinstance(alias, str) or not alias or len(alias) > 100:
        raise ValueError("代理引用必须是有效别名或 null（直连）。")
    result = ProxyServer.objects.filter(alias=alias, enabled=True).first()
    if result is None:
        raise ValueError("引用的代理别名不存在或代理已停用。")
    return result


def get_proxy_config(task):
    if task.proxy_id is None:
        return None
    # Read the current row once per execution, even if the task instance cached an older relation.
    record = ProxyServer.objects.filter(pk=task.proxy_id).first()
    if record is None:
        raise SourceError("configuration", "任务关联的代理不存在。")
    if not record.enabled:
        raise SourceError("configuration", "任务关联的代理已停用。")
    return proxy_config(record)


@sensitive_variables("username", "password")
def proxy_config(record):
    try:
        validate_proxy_host(record.host)
        if record.scheme not in ProxyServer.Scheme or record.auth not in ProxyServer.Auth:
            raise ValueError
        if not 1 <= record.port <= 65535:
            raise ValueError
    except (TypeError, ValidationError, ValueError):
        raise SourceError("configuration", "代理参数无效。") from None
    username = password = ""
    if record.auth == ProxyServer.Auth.PASSWORD:
        username = record.username
        if not record.encrypted_password:
            raise SourceError("configuration", "代理认证信息不完整。")
        password = decrypt_secret(record.encrypted_password)
        try:
            validate_proxy_credentials(record.scheme, username, password)
        except ValidationError:
            raise SourceError("configuration", "代理认证信息无效。") from None
    return ProxyConfig(record.scheme, record.host.encode("idna").decode("ascii"), record.port, username, password)
