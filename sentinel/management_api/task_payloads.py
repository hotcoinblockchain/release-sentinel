from copy import copy
from uuid import UUID

from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import ValidationError

from sentinel.monitoring.admin import MonitorTaskForm, RELEASE_NOTIFICATION_MARKER
from sentinel.monitoring.configuration import GITHUB_RELEASE_NOTIFICATION_FIELDS, detection_scope
from sentinel.monitoring.models import MonitorTask, WebhookChannel
from sentinel.monitoring.source_config import github_release_scan_pages
from sentinel.monitoring.task_config_io import (
    CREDENTIAL_FIELDS,
    DETECTION_RULES,
    TARGET_FIELDS,
    TASK_FIELDS,
    ReleaseEmphasisConfigError,
    ReleaseSummaryConfigError,
    TaskConfigError,
    _detection_data,
    _export_task,
    _source_fields,
    _target_data,
    release_summary_fields,
    normalize_detection_rule_value,
)
from sentinel.system_settings.models import ProxyServer


WRITABLE_FIELDS = TASK_FIELDS | {"enabled"}
LEGACY_FIELDS = set(CREDENTIAL_FIELDS.values())
SECRET_SOURCES = (MonitorTask.Source.DOCKER, MonitorTask.Source.NPM)
SCALAR_DEFAULTS = {
    "name": "",
    "software_group": "",
    "enabled": False,
    "interval_minutes": 15,
    "failure_alerts_enabled": False,
    "failure_threshold": 3,
    "notify_on_first_check": True,
}


def object_value(value, name="non_field_errors"):
    if not isinstance(value, dict):
        raise ValidationError({name: ["必须为 JSON 对象。"]})
    return value


def check_keys(value, allowed, prefix=""):
    unknown = set(value) - set(allowed)
    if unknown:
        raise ValidationError({f"{prefix}{key}": ["不支持的字段。"] for key in sorted(unknown)})


def parse_identity(value):
    try:
        return UUID(value) if isinstance(value, str) else UUID("")
    except ValueError:
        raise ValidationError({"config_id": ["必须为 UUID 字符串。"]}) from None


def exported_config(task):
    try:
        return _export_task(task)
    except TaskConfigError as error:
        raise ValidationError({"detections": [str(error)]}) from None


def describe_task(task):
    config = exported_config(task)
    for field in LEGACY_FIELDS:
        config["target"].pop(field, None)
    config.setdefault("release_summary", {"enabled": False, "provider": None})
    config.update(id=task.pk, enabled=task.enabled)
    config["runtime"] = {
        "status": task.status,
        "next_check_at": task.next_check_at,
        "last_checked_at": task.last_checked_at,
        "check_requested_at": task.check_requested_at,
        "connection_requested_at": task.connection_requested_at,
        "connection_status": task.connection_status,
        "connection_checked_at": task.connection_checked_at,
        "connection_error": task.connection_error,
        "connection_preview": task.connection_preview,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }
    return config


def resolve_channels(payload, original):
    if "channels" not in payload:
        if original is not None:
            return list(original.channels.all())
        return list(WebhookChannel.objects.filter(enabled=True, is_default=True))
    aliases = payload["channels"]
    if not isinstance(aliases, list) or any(not isinstance(alias, str) or not alias for alias in aliases):
        raise ValidationError({"channels": ["必须为通道别名数组。"]})
    if len(aliases) != len(set(aliases)):
        raise ValidationError({"channels": ["通道别名不能重复。"]})
    channels = WebhookChannel.objects.in_bulk(aliases, field_name="alias")
    if any(alias not in channels for alias in aliases):
        raise ValidationError({
            f"channels.{index}": ["通道别名不存在。"] for index, alias in enumerate(aliases) if alias not in channels
        })
    return list(channels.values())


def resolve_proxy(payload, original):
    if "proxy" not in payload:
        return original.proxy_id if original is not None else None
    alias = payload["proxy"]
    if alias is None:
        return None
    if not isinstance(alias, str) or not alias:
        raise ValidationError({"proxy": ["必须为有效代理别名或 null（直连）。"]})
    if original is not None and original.proxy_id and original.proxy.alias == alias:
        return original.proxy_id
    try:
        return ProxyServer.objects.values_list("pk", flat=True).get(alias=alias, enabled=True)
    except (ProxyServer.DoesNotExist, ProxyServer.MultipleObjectsReturned):
        raise ValidationError({"proxy": ["代理别名不存在、不唯一或代理已停用。"]}) from None


@sensitive_variables()
def target_input(payload, source, previous_target):
    supplied = object_value(payload.get("target", {}), "target")
    allowed = set(TARGET_FIELDS[source]) - LEGACY_FIELDS
    if source in SECRET_SOURCES:
        allowed.add("registry_token")
    check_keys(supplied, allowed, "target.")
    errors = {f"target.{key}": ["必须为字符串。"] for key, value in supplied.items() if not isinstance(value, str)}
    if errors:
        raise ValidationError(errors)
    target = {**previous_target, **supplied}
    for reference, env_field in CREDENTIAL_FIELDS.items():
        if reference in supplied:
            target.pop(env_field, None)
    if source == MonitorTask.Source.DOCKER and target.get("registry_auth") != "token" and "registry_username" not in supplied:
        target.pop("registry_username", None)
    # Changing Git authentication must not retain credentials from another mode.
    if source == MonitorTask.Source.GIT and "git_auth" in supplied and supplied["git_auth"] != previous_target.get("git_auth"):
        required = {
            "https_token": {"token_credential", "git_username_credential"},
            "ssh_key": {"ssh_key_credential"},
        }.get(supplied["git_auth"], set())
        for reference, env_field in CREDENTIAL_FIELDS.items():
            if reference not in required and reference not in supplied:
                target.pop(reference, None)
                target.pop(env_field, None)
    token = target.pop("registry_token", "")
    if token and target.get("registry_auth") != "token":
        raise ValidationError({"target.registry_token": ["仅令牌认证可填写访问令牌。"]})
    try:
        return {**_target_data(target, source), "registry_token": token}
    except TaskConfigError as error:
        raise ValidationError({"target": [str(error)]}) from None


def detection_input(detections, source):
    detections = object_value(detections, "detections")
    check_keys(detections, DETECTION_RULES[source], "detections.")
    errors = {}
    for kind, values in detections.items():
        values = object_value(values, f"detections.{kind}")
        allowed = DETECTION_RULES[source][kind]
        check_keys(values, allowed, f"detections.{kind}.")
        for key, value in values.items():
            try:
                normalize_detection_rule_value(value, allowed[key][1])
            except ValueError as error:
                errors[f"detections.{kind}.{key}"] = [str(error)]
    if errors:
        raise ValidationError(errors)
    try:
        return _detection_data(detections, source)
    except ReleaseEmphasisConfigError as error:
        raise ValidationError({"detections.release.emphasis_keywords": [str(error)]}) from None
    except TaskConfigError as error:
        raise ValidationError({"detections": [str(error)]}) from None


def form_errors(form, source, detections):
    reverse_rules = {
        form_name: f"detections.{kind}.{field}"
        for kind in detections for field, (form_name, _) in DETECTION_RULES[source][kind].items()
    }
    errors = {}
    summary_fields = {"release_summary_enabled": "release_summary.enabled",
                      "release_summary_provider": "release_summary.provider"}
    for field, messages in form.errors.items():
        if field in (*TARGET_FIELDS[source], "registry_token"):
            key = f"target.{field}"
        elif field in summary_fields:
            key = summary_fields[field]
        else:
            key = reverse_rules.get(field, {"checks": "detections", "__all__": "non_field_errors"}.get(field, field))
        errors[key] = list(messages)
    return errors


@sensitive_variables()
def prepare_task(payload, original, identity):
    payload = object_value(payload)
    check_keys(payload, WRITABLE_FIELDS)
    previous = exported_config(original) if original is not None else {}
    source = payload.get("source", previous.get("source"))
    if not isinstance(source, str) or source not in TARGET_FIELDS:
        raise ValidationError({"source": ["必须为受支持的数据源。"]})
    same_source = source == previous.get("source")
    if not same_source:
        missing = {field: ["新建或切换数据源时必须提供。"] for field in ("target", "detections") if field not in payload}
        if missing:
            raise ValidationError(missing)
    if "config_id" in payload and parse_identity(payload["config_id"]) != identity:
        raise ValidationError({"config_id": ["已存在任务的 config_id 不可修改。"]})
    values = {"source": source}
    errors = {}
    for key, default in SCALAR_DEFAULTS.items():
        old = original.enabled if key == "enabled" and original is not None else previous.get(key, default)
        value = payload.get(key, old)
        if type(value) is not type(default):
            errors[key] = ["字段类型不正确。"]
        values[key] = value
    if errors:
        raise ValidationError(errors)

    previous_target = previous["target"] if same_source else {}
    values.update(target_input(payload, source, previous_target))
    detections = payload.get("detections", previous.get("detections"))
    values.update(detection_input(detections, source))
    try:
        values.update(release_summary_fields(payload.get("release_summary", {}), original=original))
    except ReleaseSummaryConfigError as error:
        raise ValidationError({error.field: [str(error)]}) from None
    if source == MonitorTask.Source.GITHUB and "release" in detections:
        values[RELEASE_NOTIFICATION_MARKER] = True
        for key in GITHUB_RELEASE_NOTIFICATION_FIELDS:
            values.setdefault(key, True)
        if same_source and (previous_release := previous["detections"].get("release")) is not None:
            values.setdefault("github_release_scan_pages", previous_release["scan_pages"])
    channels = resolve_channels(payload, original)
    values.update(channels=[channel.pk for channel in channels], proxy=resolve_proxy(payload, original))

    task = copy(original) if original is not None else MonitorTask()
    if not same_source:
        task.registry_token_encrypted = ""
        task.git_auth = MonitorTask.GitAuth.ANONYMOUS
    form = MonitorTaskForm(
        data=values, instance=task,
        allow_empty_checks=original is not None and "detections" not in payload,
        allow_missing_registry_token=(
            same_source and original.registry_auth == "token" and "registry_token" not in payload.get("target", {})
        ),
    )
    if not form.is_valid():
        raise ValidationError(form_errors(form, source, detections))
    task = form.save(commit=False)
    task.config_id = identity
    rules = form.detection_rules()
    if same_source and "detections" not in payload:
        rules = {item.kind: item.rules for item in original.detections.all() if item.enabled}
        if source == MonitorTask.Source.GITHUB and "scan_pages" in rules.get("release", {}):
            rules["release"] = {**rules["release"], "scan_pages": previous["detections"]["release"]["scan_pages"]}
    return task, rules, channels


def effective_task(task, rules, channels):
    config = {key: getattr(task, key) for key in SCALAR_DEFAULTS}
    config.update(source=task.source, proxy=task.proxy_id, channels=sorted(channel.pk for channel in channels))
    config["release_summary"] = (task.release_summary_enabled, task.release_summary_provider_id)
    target = {}
    for field in _source_fields(task):
        value = getattr(task, f"{field}_id" if field in CREDENTIAL_FIELDS else field)
        if value:
            target[field] = value
    for reference, env_field in CREDENTIAL_FIELDS.items():
        if reference in target:
            target.pop(env_field, None)
    if task.is_registry_source and task.registry_auth == "token":
        target["registry_token"] = task.registry_token_encrypted
    scopes = {kind: detection_scope(task.source, kind, rule) for kind, rule in rules.items()}
    if task.source in MonitorTask.RELEASE_SOURCES and "release" in scopes:
        release_rules = rules["release"]
        if task.source == MonitorTask.Source.GITHUB:
            scopes["release"].update({key: release_rules.get(key, True) for key in GITHUB_RELEASE_NOTIFICATION_FIELDS})
            scopes["release"]["scan_pages"] = github_release_scan_pages(release_rules, allow_legacy=True)
        scopes["release"].update(
            emphasis_enabled=release_rules.get("emphasis_enabled", False),
            emphasis_keywords=release_rules.get("emphasis_keywords", {}),
        )
    return {**config, "target": target, "detections": scopes}
