import json
import re
from collections import OrderedDict
from dataclasses import astuple, dataclass, field
from threading import Lock
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

import httpx

from .http_cache import cache_key
from .http_utils import release_notes_excerpt
from .models import Detection, UpdateEvent, WebhookChannel
from .notifiers import (
    TAG_EVENTS, UPDATE_EVENTS, Outcome, _ai_summary_text, _details_link, _event_label, _fit_text,
    _http_failure, _is_release, _message_text, _plain, _response_data,
)


DINGTALK_TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"
DINGTALK_CARD_URL = "https://api.dingtalk.com/v1.0/im/v1.0/robot/interactiveCards/send"
DINGTALK_TOKEN_HEADER = "x-acs-dingtalk-access-token"
DINGTALK_RATE_LIMITS = {
    "Forbidden.AccessDenied.QpsLimitForApi", "Forbidden.AccessDenied.QpsLimitForAppkeyAndApi",
    "Forbidden.AccessDenied.QpmLimitForAppkeyAndApi", "Forbidden.AccessDenied.QpsLimitForSuitekeyAndOrgAndApi",
    "Forbidden.AccessDenied.QpmLimitForSuitekeyAndOrgAndApi",
}
DINGTALK_TEMPORARY_ERRORS = {"system.error", "create.cardInstance.failed", "send.cardMsg.failed", "cardMessage.sendFailed"}
DINGTALK_REJECTIONS = {
    "invalidClientIdOrSecret": "AppKey 或 AppSecret 无效",
    "InvalidAuthentication": "应用访问凭证无效或已过期",
    "Forbidden.AccessDenied.AccessTokenPermissionDenied": "应用缺少企业内机器人发送消息权限",
    "Forbidden.AccessDenied.IpNotInWhiteList": "请求出口不在应用的 IP 白名单内",
    "param.error": "请求参数无效",
    "param.isNotJson": "卡片参数必须为有效 JSON",
    "invalid.openConversationId": "群会话 ID 无效",
    "invalid.robotCode": "机器人标识无效",
    "template.isNotExist": "卡片模板不存在",
    "invalid.bizId": "卡片业务 ID 无效",
    "cardInstance.notExist": "卡片实例不存在",
}
BARK_TEST_URL = "https://github.com/Finb/bark-server/blob/master/docs/API_V2.md"
# A local preview budget, in bytes, leaving room for other push fields.
BARK_BODY_BYTES = 1000
_IDENTIFIER = re.compile(r"[A-Za-z0-9_./+=:-]+")
_TOKENS = OrderedDict()
_TOKEN_LOCK = Lock()
_TOKEN_CACHE_SIZE = 256


@dataclass(frozen=True)
class DingTalkConfig:
    app_key: str
    app_secret: str = field(repr=False)
    robot_code: str
    open_conversation_id: str
    card_template_id: str


@dataclass(frozen=True)
class BarkConfig:
    device_key: str = field(repr=False)
    group: str
    level: str
    sound: str
    icon_url: str


def _utf8_text(text):
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _version(payload):
    event_type = payload.get("event_type")
    if event_type not in UPDATE_EVENTS:
        return ""
    details = payload.get("details") or {}
    version = _plain(payload.get("new_value"), 100)
    if event_type in TAG_EVENTS:
        return _plain(details.get("tag"), 100) or version
    if event_type == UpdateEvent.Type.COMMIT_HEAD_CHANGED or (
        event_type == UpdateEvent.Type.INITIAL_OBSERVATION and payload.get("detection_type") == Detection.Kind.COMMIT
    ):
        return version[:8]
    return version


def _title(payload):
    task = _plain(payload.get("task_name"), 100) or _plain(payload.get("repository"), 100) or "Release Sentinel"
    return _utf8_text(f"{task} · {_version(payload) or _event_label(payload.get('event_type'))}")


def _release_notes(payload):
    return release_notes_excerpt((payload.get("details") or {}).get("release_notes")) if _is_release(payload) else ""


def _dingtalk_card(payload, prefix):
    text = _message_text(payload, prefix)
    event_type = payload.get("event_type")
    if event_type not in UPDATE_EVENTS:
        text = f"类型：{_event_label(event_type)}\n{text}"
    contents = [{"type": "text", "id": "event", "text": _utf8_text(_fit_text(text, lambda s: len(s) <= 1600))}]
    if summary := _ai_summary_text(payload):
        contents.append({"type": "text", "id": "summary", "text": _utf8_text(_fit_text(summary, lambda s: len(s) <= 1800))})
    if notes := _release_notes(payload):
        contents.append({"type": "text", "id": "release_notes", "text": f"Release notes\n{notes}"})
    if link := _details_link(payload):
        label, url = link
        contents.append({"type": "action", "id": "details", "actions": [{
            "type": "button", "id": "details_button", "status": "primary", "actionType": "openLink",
            "label": {"type": "text", "text": label, "id": "details_label"}, "url": {"all": url},
        }]})
    return {
        "config": {"autoLayout": True, "enableForward": True},
        "header": {"title": {"type": "text", "text": _title(payload)}},
        "contents": contents,
    }


def _safe_identifier(value, limit, *secrets):
    if not isinstance(value, str) or len(value) > limit or not _IDENTIFIER.fullmatch(value):
        return ""
    return "" if any(secret and secret in value for secret in secrets) else value


def _dingtalk_failure(response, data, stage, *secrets):
    code = _safe_identifier(data.get("code"), 120, *secrets)
    request_id = _safe_identifier(data.get("requestId"), 200, *secrets)
    status = response.status_code
    rate_limited = status == 429 or code in DINGTALK_RATE_LIMITS
    if rate_limited:
        error = f"rate_limit: 钉钉{stage}请求被限流"
    elif status in (408, 425) or 500 <= status < 600 or code in DINGTALK_TEMPORARY_ERRORS:
        error = f"upstream: 钉钉{stage}请求暂时失败（HTTP {status}）"
    elif reason := DINGTALK_REJECTIONS.get(code):
        error = f"rejected: 钉钉{stage}失败，{reason}"
    elif status in (401, 403):
        error = f"rejected: 钉钉{stage}未通过身份或权限验证（HTTP {status}）"
    elif response.is_success and not code:
        error = f"protocol: 钉钉{stage}响应缺少可识别的业务结果"
    else:
        error = f"rejected: 钉钉拒绝{stage}请求（HTTP {status}）"
    temporary = rate_limited or error.startswith("upstream:")
    return Outcome(status, error, temporary, rate_limited, response.headers.get("Retry-After"),
                   upstream_request_id=request_id, upstream_code=code)


def _get_dingtalk_token(client, config, key):
    now = monotonic()
    with _TOKEN_LOCK:
        if cached := _TOKENS.get(key):
            token, expires = cached
            if expires > now:
                _TOKENS.move_to_end(key)
                return token, None
            _TOKENS.pop(key)

    try:
        with client.stream("POST", DINGTALK_TOKEN_URL, follow_redirects=False, headers={"Accept-Encoding": "identity"},
                           json={"appKey": config.app_key, "appSecret": config.app_secret}) as response:
            data = _response_data(response)
            token = data.get("accessToken")
            seconds = data.get("expireIn")
            if (not response.is_success or data.get("code") or not isinstance(token, str)
                    or not re.fullmatch(r"[!-~]{1,4096}", token) or type(seconds) is not int or seconds <= 0):
                return "", _dingtalk_failure(response, data, "获取应用 Token", config.app_secret)
    except httpx.TimeoutException:
        return "", Outcome(None, "timeout: 钉钉获取应用 Token 超时", True)
    except httpx.RequestError:
        return "", Outcome(None, "network: 钉钉获取应用 Token 请求失败", True)

    ttl = min(seconds, 7200)
    expires = now + ttl - min(60, ttl / 10)
    with _TOKEN_LOCK:
        _TOKENS[key] = (token, expires)
        _TOKENS.move_to_end(key)
        if len(_TOKENS) > _TOKEN_CACHE_SIZE:
            _TOKENS.popitem(last=False)
    return token, None


def _post_dingtalk(client, target, payload, delivery_id):
    config = target.dingtalk
    if config is None or delivery_id is None:
        return Outcome(None, "configuration: 缺少钉钉配置或投递标识")
    proxy = astuple(target.proxy) if target.proxy is not None else None
    key = cache_key(["dingtalk-token", config.app_key, config.app_secret, proxy])
    # The delivery ID separates independently bound channels for the same event.
    card_id = uuid5(NAMESPACE_URL, f"release-sentinel:{payload.get('event_id')}:{delivery_id}").hex
    body = {
        "cardTemplateId": config.card_template_id,
        "cardBizId": card_id,
        "openConversationId": config.open_conversation_id,
        "robotCode": config.robot_code,
        "cardData": json.dumps(_dingtalk_card(payload, target.prefix), ensure_ascii=False, separators=(",", ":")),
        "pullStrategy": False,
    }
    for _ in range(2):
        token, failure = _get_dingtalk_token(client, config, key)
        if failure is not None:
            return failure
        headers = {"Accept-Encoding": "identity", DINGTALK_TOKEN_HEADER: token}
        with client.stream("POST", target.url, json=body, headers=headers, follow_redirects=False) as response:
            data = _response_data(response)
            accepted = data.get("processQueryKey")
            if response.is_success and not data.get("code") and isinstance(accepted, str) and accepted.strip():
                request_id = _safe_identifier(accepted, 200, token, config.app_secret)
                return Outcome(response.status_code, upstream_request_id=request_id, upstream_code="" if request_id else "accepted")
            outcome = _dingtalk_failure(response, data, "发送卡片", token, config.app_secret)
        if outcome.status_code != 401 and outcome.upstream_code != "InvalidAuthentication":
            return outcome
        with _TOKEN_LOCK:
            if (cached := _TOKENS.get(key)) and cached[0] == token:
                _TOKENS.pop(key)
    return outcome


def _bark_message(payload, prefix):
    event_type = payload.get("event_type")
    lines = [f"类型：{_event_label(event_type)}"]
    if prefix:
        lines.insert(0, prefix)
    if new := _version(payload):
        old = _plain(payload.get("old_value"), 100)
        lines.append(f"变化：{old} → {new}" if old else f"版本：{new}")
    if summary := _ai_summary_text(payload):
        lines.append(summary)
    else:
        details = payload.get("details") or {}
        if description := _plain(details.get("error") or details.get("message") or details.get("title"), 350):
            lines.append(description)
        if notes := _release_notes(payload):
            lines.append(f"Release notes\n{notes}")
    return _fit_text(_utf8_text("\n".join(lines)), lambda s: len(s.encode("utf-8")) <= BARK_BODY_BYTES)


def _post_bark(client, target, payload):
    config = target.bark
    if config is None:
        return Outcome(None, "configuration: 缺少 Bark 配置")
    body = {
        "device_key": config.device_key, "title": _title(payload), "body": _bark_message(payload, target.prefix),
        "level": config.level,
    }
    for key, value in (("group", config.group), ("sound", config.sound), ("icon", config.icon_url)):
        if value:
            body[key] = value
    if link := _details_link(payload):
        body["url"] = link[1]
    elif payload.get("event_type") == "test":
        body["url"] = BARK_TEST_URL
    with client.stream("POST", target.url, json=body, headers={"Accept-Encoding": "identity"},
                       follow_redirects=False) as response:
        return _bark_result(response)


def _bark_result(response):
    data = _response_data(response)
    status = response.status_code
    code = data.get("code")
    if type(code) is not int or not 100 <= code < 600:
        if not response.is_success:
            return _http_failure(response, "Bark")
        return Outcome(status, "protocol: Bark 响应缺少可识别的业务状态")
    if code == 200 and response.is_success:
        return Outcome(status, upstream_code="200")
    rate_limited = 429 in (code, status)
    temporary = rate_limited or any(value == 408 or 500 <= value < 600 for value in (status, code))
    message = data.get("message")
    message = message.lower() if isinstance(message, str) else ""
    if rate_limited:
        error = "rate_limit: Bark 限流"
    elif temporary:
        error = "upstream: Bark 暂时无法发送推送"
    elif any(hint in message for hint in ("device key", "device token", "device_key")):
        error = "rejected: Bark Device Key 无效或设备尚未注册"
    elif 401 in (code, status) or 403 in (code, status):
        error = "rejected: Bark 认证失败或服务器禁止推送"
    else:
        error = f"rejected: Bark 拒绝推送，请检查服务地址和通道配置（HTTP {status}，业务码 {code}）"
    return Outcome(status, error, temporary, rate_limited, response.headers.get("Retry-After"), upstream_code=str(code))


def post_provider_notification(client, target, payload, delivery_id):
    if target.kind == WebhookChannel.Kind.DINGTALK:
        return _post_dingtalk(client, target, payload, delivery_id)
    return _post_bark(client, target, payload)
