import httpx

from .credentials import decrypt_secret
from .source_errors import SourceError


def _bark_url(value):
    try:
        url = httpx.URL(value.strip())
    except (AttributeError, ValueError, httpx.InvalidURL):
        raise ValueError("请输入有效的 HTTP 或 HTTPS URL。") from None
    if url.scheme not in ("http", "https") or not url.host or url.userinfo:
        raise ValueError("请输入不含账号或密码的 HTTP 或 HTTPS URL。")
    return url


def normalize_bark_server_url(value):
    url = _bark_url(value)
    if b"?" in url.raw_path or "#" in value:
        raise ValueError("Bark Server URL 不能包含查询参数或片段。")
    return str(url).rstrip("/")


def normalize_bark_icon_url(value):
    return str(_bark_url(value)) if value else ""


def valid_native_channel_secret(value):
    return bool(value) and not any(character.isspace() or ord(character) < 32 or character == "\x7f" for character in value)


def _channel_secret(ciphertext, purpose, required):
    if ciphertext:
        value = decrypt_secret(ciphertext)
        if value.strip():
            return value
        raise SourceError("configuration", f"已保存的 {purpose} 为空。")
    if required:
        raise SourceError("configuration", f"尚未保存 {purpose}。")
    return ""


def channel_dingtalk_app_secret(channel, *, required=True):
    return _channel_secret(channel.encrypted_dingtalk_app_secret, "DingTalk AppSecret", required)


def channel_bark_device_key(channel, *, required=True):
    return _channel_secret(channel.encrypted_bark_device_key, "Bark Device Key", required)
