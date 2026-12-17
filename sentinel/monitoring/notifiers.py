import base64
import hmac
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx

from sentinel.presentation_time import local_timestamp

from .channel_config import (
    channel_bark_device_key, channel_dingtalk_app_secret, normalize_bark_icon_url, normalize_bark_server_url,
)
from .credentials import decrypt_secret, resolve_environment
from .http_cache import cache_key
from .http_utils import release_notes_excerpt, retry_after_at
from .models import DINGTALK_STANDARD_CARD, CredentialReference, Detection, MonitorTask, UpdateEvent, WebhookChannel
from .proxies import ProxyConfig, proxy_config
from .registry_config import REGISTRY_SOURCES
from .source_errors import SourceError
from .source_http import SOCKS_DEPENDENCY_ERROR, source_http_options

if TYPE_CHECKING:
    from .provider_notifications import BarkConfig, DingTalkConfig


TELEGRAM_API_BASE = "https://api.telegram.org"
LARK_MAX_BYTES = 20_000
TELEGRAM_MAX_CHARACTERS = 4096
MAX_DETAILS_URL_LENGTH = 2048
MAX_REPLY_BYTES = 65536

RELEASE_EVENTS = (UpdateEvent.Type.RELEASE_PUBLISHED, UpdateEvent.Type.RELEASE_PRERELEASED)
RELEASE_EMPHASIS_ICONS = {"red": "🚨", "orange": "⚠️", "blue": "🔄"}
TAG_EVENTS = (UpdateEvent.Type.TAG_CREATED, UpdateEvent.Type.TAG_TARGET_CHANGED)
UPDATE_EVENTS = (
    *RELEASE_EVENTS, *TAG_EVENTS, UpdateEvent.Type.COMMIT_HEAD_CHANGED, UpdateEvent.Type.VERSION_CHANGED,
    UpdateEvent.Type.VERSION_DISCOVERED, UpdateEvent.Type.DIST_TAG_CHANGED, UpdateEvent.Type.IMAGE_DIGEST_CHANGED,
    UpdateEvent.Type.INITIAL_OBSERVATION,
)
LARK_REJECTIONS = {
    19001: "Webhook 地址无效",
    19021: "签名校验失败或时间戳不在允许范围内",
    19022: "发送方 IP 地址不在允许列表",
    19024: "消息缺少该机器人要求的关键词",
    9499: "机器人拒绝消息参数",
}
LARK_RATE_LIMITS = {11232, 99991400}


def normalize_telegram_chat_id(value):
    value = str(value).strip() if type(value) in (str, int) else ""
    if re.fullmatch(r"@[A-Za-z0-9_]{1,32}", value):
        return value
    if re.fullmatch(r"-?[0-9]{1,16}", value) and 0 < abs(int(value)) < 2**52:
        return str(int(value))
    raise ValueError("请输入 Telegram 的非零数字会话 ID 或 @用户名。")


def normalize_telegram_bot_token(token: str) -> str:
    if not isinstance(token, str) or len(token) > 256 or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("Telegram Bot Token 格式无效")
    return token


def normalize_webhook_url(address: str) -> httpx.URL:
    try:
        url = httpx.URL(address.strip()).copy_with(fragment=None)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("Webhook 地址格式无效") from None
    if url.scheme not in ("http", "https") or not url.host:
        raise ValueError("Webhook 地址必须使用 HTTP 或 HTTPS")
    return url


def _stored_channel_secret(ciphertext, purpose):
    value = decrypt_secret(ciphertext)
    if not value.strip():
        raise SourceError("configuration", f"已保存的{purpose}为空")
    return value


def channel_webhook_address(channel, *, required=True) -> str:
    if channel.encrypted_webhook_url:
        return _stored_channel_secret(channel.encrypted_webhook_url, "Webhook 地址")
    if channel.direct_webhook_config:
        if required:
            raise SourceError("configuration", "尚未保存 Webhook 地址")
        return ""
    return resolve_environment(
        channel.url_credential, channel.url_env, kind=CredentialReference.Kind.WEBHOOK,
        purpose="Webhook 地址", required=required,
    )


def channel_signing_secret(channel) -> str:
    purpose = "飞书／Lark 签名密钥"
    if channel.encrypted_signing_secret:
        return _stored_channel_secret(channel.encrypted_signing_secret, purpose)
    if channel.direct_webhook_config:
        return ""
    return resolve_environment(
        channel.signing_credential, channel.signing_secret_env, kind=CredentialReference.Kind.SIGNING_SECRET,
        purpose=purpose, required=False,
    )


def channel_bot_token(channel, *, required=True) -> str:
    purpose = "Telegram Bot Token"
    if channel.encrypted_bot_token:
        return _stored_channel_secret(channel.encrypted_bot_token, purpose)
    return resolve_environment(
        channel.bot_token_credential, channel.bot_token_env, kind=CredentialReference.Kind.BOT_TOKEN,
        purpose=purpose, required=required,
    )


@dataclass(frozen=True)
class Target:
    kind: str
    url: httpx.URL = field(repr=False)
    cooldown_key: str
    signing_secret: str = field(default="", repr=False)
    chat_id: str = ""
    thread_id: int | None = None
    prefix: str = ""
    dingtalk: "DingTalkConfig | None" = field(default=None, repr=False)
    bark: "BarkConfig | None" = field(default=None, repr=False)
    proxy: ProxyConfig | None = None


@dataclass(frozen=True)
class Outcome:
    status_code: int | None
    error: str = ""
    temporary: bool = False
    rate_limited: bool = False
    retry_after: str | None = None
    retry_seconds: int | None = None
    upstream_request_id: str = ""
    upstream_code: str = ""

    def retry_at(self, now):
        dates = [retry_after_at(self.retry_after, now)]
        if self.retry_seconds is not None:
            dates.append(retry_after_at(str(self.retry_seconds), now))
        return max((date for date in dates if date and date > now), default=None)


def resolve_target(channel):
    kind = WebhookChannel.Kind
    if channel.kind in (kind.DINGTALK, kind.BARK):
        return _resolve_provider_target(channel)
    if channel.kind == kind.TELEGRAM:
        try:
            token = normalize_telegram_bot_token(channel_bot_token(channel))
            chat_id = normalize_telegram_chat_id(channel.chat_id)
        except ValueError as error:
            raise SourceError("configuration", str(error)) from None
        if channel.message_thread_id is not None and channel.message_thread_id < 1:
            raise SourceError("configuration", "Telegram 话题 ID 必须为正整数")
        bot_id = token.partition(":")[0]
        return Target(
            kind.TELEGRAM, httpx.URL(f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"), cache_key(["telegram-bot", bot_id]),
            chat_id=chat_id, thread_id=channel.message_thread_id, prefix=channel.message_prefix,
        )
    if channel.kind not in (kind.WEBHOOK, kind.LARK):
        raise SourceError("configuration", "未知通知通道类型")
    try:
        url = normalize_webhook_url(channel_webhook_address(channel))
    except ValueError as error:
        raise SourceError("configuration", str(error)) from None
    secret = channel_signing_secret(channel) if channel.kind == kind.LARK else ""
    return Target(channel.kind, url, cache_key(["webhook", str(url)]), secret, prefix=channel.message_prefix)


def _resolve_provider_target(channel):
    from .provider_notifications import DINGTALK_CARD_URL, BarkConfig, DingTalkConfig

    proxy = None
    if channel.proxy_id is not None:
        if not channel.proxy.enabled:
            raise SourceError("configuration", "通知通道关联的代理已停用。")
        proxy = proxy_config(channel.proxy)
    kind = WebhookChannel.Kind
    if channel.kind == kind.DINGTALK:
        if not all((channel.dingtalk_app_key.strip(), channel.dingtalk_robot_code.strip(),
                    channel.dingtalk_open_conversation_id.strip())):
            raise SourceError("configuration", "DingTalk 应用、机器人或群会话配置不完整。")
        if channel.dingtalk_card_template_id != DINGTALK_STANDARD_CARD:
            raise SourceError("configuration", "DingTalk 普通版互动卡片要求使用 StandardCard。")
        config = DingTalkConfig(
            app_key=channel.dingtalk_app_key, app_secret=channel_dingtalk_app_secret(channel),
            robot_code=channel.dingtalk_robot_code, open_conversation_id=channel.dingtalk_open_conversation_id,
            card_template_id=channel.dingtalk_card_template_id,
        )
        return Target(kind.DINGTALK, httpx.URL(DINGTALK_CARD_URL), cache_key(["dingtalk", config.app_key]),
                      dingtalk=config, proxy=proxy)

    try:
        url = httpx.URL(f"{normalize_bark_server_url(channel.bark_server_url)}/push")
        icon_url = normalize_bark_icon_url(channel.bark_icon_url)
    except ValueError as error:
        raise SourceError("configuration", str(error)) from None
    if channel.bark_level not in WebhookChannel.BarkLevel.values:
        raise SourceError("configuration", "Bark 通知优先级无效。")
    config = BarkConfig(
        device_key=channel_bark_device_key(channel), group=channel.bark_group, level=channel.bark_level,
        sound=channel.bark_sound, icon_url=icon_url,
    )
    return Target(kind.BARK, url, cache_key(["bark", str(url), config.device_key]), bark=config, proxy=proxy)


def _one_line(value, limit):
    if not isinstance(value, str):
        return ""
    value = " ".join(value.split())
    return value if len(value) <= limit else f"{value[:limit - 1]}…"


def _plain(value, limit, *, allow_at=False):
    value = _one_line(value, limit).replace("<", "＜").replace(">", "＞")
    if not allow_at:
        value = value.replace("@", "＠")
    return value


def _display_time(value):
    label = _plain(value, 80)
    timestamp = local_timestamp(label)
    return timestamp.isoformat(sep=" ") if timestamp is not None else label


def _event_label(event_type):
    return "测试通知" if event_type == "test" else dict(UpdateEvent.Type.choices).get(event_type, "监控通知")


def _message_heading(payload):
    event_type = payload.get("event_type")
    if event_type in UPDATE_EVENTS:
        version = _one_line(payload.get("new_value"), 260)
        if event_type in TAG_EVENTS:
            tag = _one_line((payload.get("details") or {}).get("tag"), 260)
            if tag:
                version = tag
            elif (payload.get("source") != MonitorTask.Source.DOCKER
                  and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", version, re.IGNORECASE)):
                version = ""
        elif event_type == UpdateEvent.Type.COMMIT_HEAD_CHANGED or (
            event_type == UpdateEvent.Type.INITIAL_OBSERVATION and payload.get("detection_type") == Detection.Kind.COMMIT
        ):
            version = version[:8]
        task = _one_line(payload.get("task_name"), 150) or _one_line(payload.get("repository"), 150) or "Release Sentinel"
        if version:
            return f"{task} · {version}(Release Sentinel)"
    return f"Release Sentinel · {_event_label(event_type)}"


def _is_release(payload):
    event_type = payload.get("event_type")
    return event_type in RELEASE_EVENTS or (
        event_type == UpdateEvent.Type.INITIAL_OBSERVATION and payload.get("detection_type") == Detection.Kind.RELEASE
    )


def _is_repository_release(payload):
    source = payload.get("source") or MonitorTask.Source.GITHUB
    return source in MonitorTask.RELEASE_SOURCES and _is_release(payload)


def _notification_header(payload):
    heading = _message_heading(payload)
    if not _is_repository_release(payload):
        return heading, "blue"

    emphasis = (payload.get("details") or {}).get("release_emphasis")
    if not isinstance(emphasis, dict):
        return heading, "blue"
    severity = emphasis.get("severity")
    if not isinstance(severity, str) or severity not in RELEASE_EMPHASIS_ICONS:
        return heading, "blue"

    prefix = RELEASE_EMPHASIS_ICONS[severity]
    labels = emphasis.get("labels")
    if severity != "blue" and isinstance(labels, list):
        names = [label for value in labels[:2] if (label := _plain(value, 40))]
        if names:
            prefix += f" [{' · '.join(names)}]"
    return f"{prefix} {heading}", severity


def _details_link(payload):
    url = payload.get("details_url")
    if not isinstance(url, str) or not url or len(url) > MAX_DETAILS_URL_LENGTH:
        return None
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, ValueError):
        return None
    if parsed.scheme not in ("http", "https") or not parsed.host:
        return None
    label = "查看发布详情" if _is_release(payload) else "查看详情"
    return label, url


def _message_text(payload, prefix):
    event_type = payload.get("event_type")
    initial = event_type == UpdateEvent.Type.INITIAL_OBSERVATION
    is_release = _is_release(payload)
    lines = []
    if prefix:
        lines.append(prefix.replace("<", "＜").replace(">", "＞"))
    lines.append(f"事件 ID：{_plain(payload.get('event_id'), 80)}")
    if event_type in UPDATE_EVENTS:
        lines.append(f"类型：{_event_label(event_type)}")
    if initial:
        lines.append("这是首次正式检查观察到的当前版本。")
    if task := _plain(payload.get("task_name"), 150):
        lines.append(f"任务：{task}")
    if event_type != "test":
        source = payload.get("source") or MonitorTask.Source.GITHUB
        source_name = dict(MonitorTask.Source.choices).get(source, _plain(source, 32))
        lines.append(f"来源：{source_name} · {_plain(payload.get('detection_type'), 32)}")
        if source in REGISTRY_SOURCES and (target := _plain(payload.get("repository"), 512, allow_at=True)):
            lines.append(f"项目：{target}")
    if observed := _display_time(payload.get("discovered_at")):
        lines.append(f"{'观测时间' if initial else '发生时间'}：{observed}")
    if (initial or is_release) and (upstream := _display_time(payload.get("upstream_at"))):
        lines.append(f"{'发布时间' if is_release else '上游时间'}：{upstream}")
    if new := _plain(payload.get("new_value"), 260):
        old = _plain(payload.get("old_value"), 260)
        lines.append(f"变化：{old} → {new}" if old else f"{'当前值' if initial else '新值'}：{new}")
    url = payload.get("details_url")
    if isinstance(url, str) and len(url) > MAX_DETAILS_URL_LENGTH:
        lines.append("详情链接过长，可按事件 ID 查看记录。")

    details = payload.get("details") or {}
    if initial or event_type in (*TAG_EVENTS, UpdateEvent.Type.IMAGE_DIGEST_CHANGED, UpdateEvent.Type.DIST_TAG_CHANGED):
        if tag := _plain(details.get("tag"), 130):
            lines.append(f"标签：{tag}")
    if incident := _plain(payload.get("incident_id"), 80):
        lines.append(f"故障周期：{incident}")
        if replay := payload.get("delivery_context"):
            replay_state = "仍在故障" if replay["incident_active"] else "周期已结束"
            lines.append(f"历史故障补发（{replay_state}）")
        if first := _display_time(details.get("first_failed_at")):
            lines.append(f"首次失败：{first}")
        if count := details.get("consecutive_failures"):
            lines.append(f"连续失败次数：{count}")
        if details.get("initialized") is False:
            lines.append("故障发生时尚未建立有效监控")
    if isinstance(details.get("links"), list) and len(details["links"]) > 1:
        lines.append(f"关联链接：{len(details['links'])} 条")
    if title := _plain(details.get("title"), 400):
        lines.append(f"标题：{title}")
    if summary := _plain(details.get("error") or details.get("message"), 20_000):
        lines.append(f"摘要：{summary}")
    return "\n".join(lines)


def _fit_text(text, fits):
    if fits(text):
        return text
    start, end = 0, len(text)
    while start < end:
        middle = (start + end + 1) // 2
        if fits(f"{text[:middle]}…"):
            start = middle
        else:
            end = middle - 1
    return f"{text[:start]}…"


def _lark_plain_text(content):
    return {"tag": "plain_text", "content": content}


def _ai_summary_text(payload):
    summary = payload.get("release_summary") or {}
    if not (text := summary.get("text")):
        return ""
    label = "AI 摘要（基于截断后的原文）" if summary.get("input_truncated") else "AI 摘要"
    return f"{label}\n{text.replace('<', '＜').replace('>', '＞').replace('@', '＠')}"


def _lark_summary_text(payload):
    if text := _ai_summary_text(payload):
        return text
    summary = payload.get("release_summary") or {}
    labels = {"failed": "生成失败", "skipped": "未生成", "canceled": "已取消"}
    if not (label := labels.get(summary.get("status"))):
        return ""
    # Show only known reasons in group chats. Diagnostic details stay on the event.
    reasons = {
        "timeout": "等待超时", "rate_limited": "模型服务限流", "authorization": "模型认证失败",
        "empty_input": "Release Notes 为空", "empty_output": "模型未返回文本",
        "configuration": "模型接入不可用", "invalid_response": "模型响应无效",
        "http": "模型服务请求失败", "network": "无法连接模型服务",
    }
    reason = reasons.get(summary.get("category"))
    return f"AI 摘要\n{label}" + (f"：{reason}" if reason else "")


def _lark_body(payload, target, now):
    heading, template = _notification_header(payload)
    summary = _lark_plain_text("")
    elements = [{"tag": "div", "text": summary}]
    if _is_release(payload):
        details = payload.get("details") or {}
        if notes := release_notes_excerpt(details.get("release_notes")):
            elements.extend({"tag": "div", "text": _lark_plain_text(content)} for content in ("Release notes", notes))
    if link := _details_link(payload):
        label, url = link
        elements.append({
            "tag": "div", "text": _lark_plain_text("详情："),
            "extra": {"tag": "button", "text": _lark_plain_text(label), "url": url},
        })

    body = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"template": template, "title": _lark_plain_text(heading)},
            "elements": elements,
        },
    }
    if target.signing_secret:
        timestamp = str(int(now.timestamp()))
        key = f"{timestamp}\n{target.signing_secret}".encode()
        signature = base64.b64encode(hmac.digest(key, b"", "sha256")).decode("ascii")
        body.update(timestamp=timestamp, sign=signature)

    def encode(candidate):
        summary["content"] = candidate
        return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    text = _message_text(payload, target.prefix)
    text = _fit_text(text, lambda candidate: len(encode(candidate)) <= LARK_MAX_BYTES)
    if ai := _lark_summary_text(payload):
        ai_element = {"tag": "div", "text": _lark_plain_text("")}
        elements.insert(1, ai_element)

        def fits(candidate):
            ai_element["text"]["content"] = candidate
            return len(encode(text)) <= LARK_MAX_BYTES

        ai = _fit_text(ai, fits)
        if fits(ai):
            return encode(text)
        elements.remove(ai_element)
    return encode(text)


def _utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def _telegram_body(payload, target):
    notes_block = ""
    if _is_repository_release(payload):
        details = payload.get("details") or {}
        if notes := release_notes_excerpt(details.get("release_notes")):
            notes = notes.replace("<", "＜").replace(">", "＞").replace("@", "＠")
            notes_block = f"\nRelease notes\n{notes}"

    heading, _ = _notification_header(payload)
    link = _details_link(payload)
    link_block = f"\n详情：{link[0]}" if link else ""

    def fits(candidate):
        return _utf16_length(f"{heading}\n{candidate}{notes_block}{link_block}") <= TELEGRAM_MAX_CHARACTERS

    text = _fit_text(_message_text(payload, target.prefix), fits)
    if ai := _ai_summary_text(payload):
        ai = _fit_text(ai, lambda candidate: fits(f"{text}\n{candidate}"))
        if fits(f"{text}\n{ai}"):
            text += f"\n{ai}"
    text = f"{heading}\n{text}{notes_block}{link_block}"
    entities = [{"type": "bold", "offset": 0, "length": _utf16_length(heading)}]
    if link:
        label, url = link
        length = _utf16_length(label)
        entities.append({"type": "text_link", "offset": _utf16_length(text) - length, "length": length, "url": url})
    chat_id = target.chat_id
    body = {"text": text, "entities": entities, "chat_id": chat_id if chat_id.startswith("@") else int(chat_id)}
    if target.thread_id is not None:
        body["message_thread_id"] = target.thread_id
    return body


def _response_data(response):
    body = bytearray()
    for piece in response.iter_bytes(chunk_size=4096):
        if len(body) + len(piece) > MAX_REPLY_BYTES:
            return {}
        body.extend(piece)
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _http_failure(response, service):
    status = response.status_code
    return Outcome(
        status, f"http: {service} 返回 HTTP {status}", status in (408, 429) or 500 <= status < 600,
        status == 429, response.headers.get("Retry-After"),
    )


def _lark_result(response):
    if not response.is_success:
        return _http_failure(response, "飞书／Lark")
    data = _response_data(response)
    codes = [data[key] for key in ("code", "StatusCode") if key in data]
    status = response.status_code
    if not codes or any(type(code) is not int for code in codes):
        return Outcome(status, "protocol: 飞书／Lark 响应缺少可识别的业务状态")
    if not any(codes):
        return Outcome(status)
    code = next(code for code in codes if code)
    if code in LARK_RATE_LIMITS:
        return Outcome(status, f"rate_limit: 飞书／Lark 限流（{code}）", True, True, response.headers.get("Retry-After"))
    reason = LARK_REJECTIONS.get(code)
    if reason:
        return Outcome(status, f"rejected: 飞书／Lark {reason}（{code}）")
    return Outcome(status, "rejected: 飞书／Lark 报告业务发送失败")


def _telegram_rejection(code, description):
    if code in (401, 404):
        return "Telegram Bot Token 无效或机器人端点不存在"
    if code == 403:
        return "Telegram 机器人无权向该会话发消息"
    if "chat not found" in description:
        return "Telegram 目标会话不存在或机器人无法访问"
    if "thread not found" in description or "topic_closed" in description:
        return "Telegram 话题不存在或已关闭"
    return "Telegram 拒绝发送消息，请检查机器人、会话和话题配置"


def _telegram_result(response):
    data = _response_data(response)
    status = response.status_code
    if response.is_success and data.get("ok") is True:
        return Outcome(status)
    code = data.get("error_code")
    code = code if type(code) is int else status
    if status in (408, 429) or 500 <= status < 600 or code in (408, 429) or 500 <= code < 600:
        parameters = data.get("parameters")
        delay = parameters.get("retry_after") if isinstance(parameters, dict) else None
        delay = delay if type(delay) is int and 0 < delay <= 2**31 - 1 else None
        rate_limited = 429 in (status, code)
        error = "rate_limit: Telegram 限流" if rate_limited else "upstream: Telegram 暂时无法发送消息"
        return Outcome(status, error, True, rate_limited, response.headers.get("Retry-After"), delay)
    if data.get("ok") is False or status in (400, 401, 403, 404):
        description = data.get("description")
        description = description.lower() if isinstance(description, str) else ""
        return Outcome(status, f"rejected: {_telegram_rejection(code, description)}")
    if not response.is_success:
        return _http_failure(response, "Telegram")
    return Outcome(status, "protocol: Telegram 响应缺少可识别的 ok 状态")


def post_notification(client, target, payload, now, *, delivery_id=None):
    kind = WebhookChannel.Kind
    try:
        if target.kind in (kind.DINGTALK, kind.BARK):
            from .provider_notifications import post_provider_notification

            if target.proxy is None:
                return post_provider_notification(client, target, payload, delivery_id)
            try:
                options = source_http_options(target.proxy)
                with httpx.Client(timeout=client.timeout, **options) as proxied:
                    return post_provider_notification(proxied, target, payload, delivery_id)
            except SourceError:
                return Outcome(None, "configuration: 通知通道的代理或 TLS 信任配置无效。")
            except ImportError:
                return Outcome(None, f"configuration: {SOCKS_DEPENDENCY_ERROR}")
        if target.kind == kind.WEBHOOK:
            request = {"json": payload}
        else:
            headers = {"Accept-Encoding": "identity"}
            if target.kind == kind.LARK:
                headers["Content-Type"] = "application/json"
                request = {"content": _lark_body(payload, target, now), "headers": headers}
            else:
                request = {"json": _telegram_body(payload, target), "headers": headers}
        with client.stream("POST", target.url, follow_redirects=False, **request) as response:
            if target.kind == kind.WEBHOOK:
                return Outcome(response.status_code) if response.is_success else _http_failure(response, "Webhook")
            return _lark_result(response) if target.kind == kind.LARK else _telegram_result(response)
    except httpx.TimeoutException:
        return Outcome(None, "timeout: 通知请求超时", True)
    except httpx.RequestError:
        return Outcome(None, "network: 通知请求失败", True)
    except httpx.InvalidURL:
        return Outcome(None, "configuration: 通知地址无效")
    except ValueError:
        return Outcome(None, "format: 通知内容无法编码")
