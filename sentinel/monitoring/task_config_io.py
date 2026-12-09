import json
from dataclasses import dataclass
from uuid import UUID
from .pattern_filters import serialize_patterns
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from sentinel.system_settings.models import LLMProvider

from .configuration import GITHUB_RELEASE_NOTIFICATION_FIELDS, save_task_configuration
from .models import CredentialReference, Detection, MonitorTask, WebhookChannel
from .proxies import proxy_for_alias
from .registry_config import REGISTRY_SOURCES, normalize_registry_rules
from .release_emphasis import normalize_emphasis_keywords
from .source_config import github_release_scan_pages


FORMAT_VERSION = 1
MAX_TASKS = 100
MAX_BYTES = 512 * 1024

Source = MonitorTask.Source
Kind = Detection.Kind
PATTERN_RULE = object()


def normalize_detection_rule_value(value, expected_type):
    if expected_type is PATTERN_RULE:
        return serialize_patterns(value)
    if type(value) is not expected_type:
        raise ValueError("检测规则字段类型不正确。")
    return value

TARGET_FIELDS = {
    Source.GITHUB: ("owner", "repo", "auth_scope", "token_env", "token_credential"),
    Source.GITLAB: ("gitlab_api_url", "gitlab_project", "auth_scope", "token_env", "token_credential"),
    Source.GIT: (
        "git_remote_url", "git_auth", "token_env", "token_credential", "git_username_env",
        "git_username_credential", "ssh_key_env", "ssh_key_credential",
    ),
    Source.WEB: ("web_url",),
    Source.DIRECTORY: ("web_url",),
    Source.DOCKER: ("registry_target", "registry_auth", "registry_username"),
    Source.PYPI: ("registry_target",),
    Source.NPM: ("registry_target", "registry_url", "registry_auth"),
    Source.MAVEN: ("maven_group", "registry_target"),
}
TASK_FIELDS = {
    "config_id", "name", "software_group", "source", "interval_minutes", "failure_alerts_enabled",
    "failure_threshold", "target", "detections", "channels", "proxy", "release_summary", "notify_on_first_check",
}
CREDENTIAL_FIELDS = {
    "token_credential": "token_env",
    "git_username_credential": "git_username_env",
    "ssh_key_credential": "ssh_key_env",
}
COMMIT_RULES = {"branch": ("commit_branch", str)}
TAG_RULES = {"include": ("tag_include", PATTERN_RULE), "exclude": ("tag_exclude", PATTERN_RULE)}
RELEASE_RULES = {
    "include": ("release_include", PATTERN_RULE), "exclude": ("release_exclude", PATTERN_RULE),
    "emphasis_enabled": ("emphasis_enabled", bool), "emphasis_keywords": ("emphasis_keywords", dict),
}
VERSION_RULES = {
    "pattern": ("version_pattern", str), "strategy": ("version_strategy", str),
    "strip_v": ("version_strip_v", bool),
    "include": ("version_include", PATTERN_RULE), "exclude": ("version_exclude", PATTERN_RULE),
}
REGISTRY_VERSION_RULES = {
    "mode": ("registry_mode", str),
    "include": ("registry_include", PATTERN_RULE),
    "exclude": ("registry_exclude", PATTERN_RULE),
}
REGISTRY_PRERELEASE_RULE = {"include_prereleases": ("registry_include_prereleases", bool)}
REGISTRY_TAG_RULE = {"tag": ("registry_tag", str)}
DETECTION_RULES = {
    Source.GITHUB: {
        Kind.COMMIT: COMMIT_RULES,
        Kind.RELEASE: {
            "include_prereleases": ("include_prereleases", bool),
            "scan_pages": ("github_release_scan_pages", int),
            **RELEASE_RULES,
            **{key: (key, bool) for key in GITHUB_RELEASE_NOTIFICATION_FIELDS},
        },
        Kind.TAG: TAG_RULES,
    },
    Source.GITLAB: {
        Kind.COMMIT: COMMIT_RULES,
        Kind.RELEASE: RELEASE_RULES,
        Kind.TAG: TAG_RULES,
    },
    Source.GIT: {Kind.COMMIT: COMMIT_RULES, Kind.TAG: TAG_RULES},
    Source.WEB: {Kind.VERSION: VERSION_RULES},
    Source.DIRECTORY: {Kind.VERSION: {
        **VERSION_RULES,
        "entry_type": ("entry_type", str),
        "entry_include": ("entry_include", PATTERN_RULE), "entry_exclude": ("entry_exclude", PATTERN_RULE),
    }},
    Source.DOCKER: {Kind.VERSION: {**REGISTRY_VERSION_RULES, **REGISTRY_TAG_RULE}},
    Source.PYPI: {Kind.VERSION: {
        **REGISTRY_VERSION_RULES, **REGISTRY_PRERELEASE_RULE, "include_yanked": ("registry_include_yanked", bool),
    }},
    Source.NPM: {Kind.VERSION: {**REGISTRY_VERSION_RULES, **REGISTRY_PRERELEASE_RULE, **REGISTRY_TAG_RULE}},
    Source.MAVEN: {Kind.VERSION: REGISTRY_VERSION_RULES},
}


class TaskConfigError(ValueError):
    pass


class ReleaseEmphasisConfigError(TaskConfigError):
    pass


class ReleaseSummaryConfigError(TaskConfigError):
    def __init__(self, field, message):
        self.field = field
        super().__init__(message)


def release_summary_settings(task):
    return {
        "enabled": task.release_summary_enabled,
        "provider": task.release_summary_provider.alias if task.release_summary_provider_id else None,
    }


def release_summary_fields(value, *, original=None):
    if not isinstance(value, dict):
        raise ReleaseSummaryConfigError("release_summary", "摘要配置必须为 JSON 对象。")
    if unknown := value.keys() - {"enabled", "provider"}:
        name = sorted(unknown)[0]
        raise ReleaseSummaryConfigError(f"release_summary.{name}", "不支持的摘要配置字段。")
    enabled = value.get("enabled", original.release_summary_enabled if original is not None else False)
    if type(enabled) is not bool:
        raise ReleaseSummaryConfigError("release_summary.enabled", "必须为布尔值。")
    provider = value.get("provider")
    provider_id = None
    if "provider" not in value and original is not None:
        provider_id = original.release_summary_provider_id
    elif provider is not None:
        alias_field = LLMProvider._meta.get_field("alias")
        if not isinstance(provider, str) or not provider:
            raise ReleaseSummaryConfigError("release_summary.provider", "必须为有效的接入别名或 null。")
        try:
            alias_field.run_validators(provider)
        except ValidationError:
            raise ReleaseSummaryConfigError("release_summary.provider", "必须为有效的接入别名或 null。") from None
        try:
            provider_id = LLMProvider.objects.values_list("pk", flat=True).get(alias=provider)
        except (LLMProvider.DoesNotExist, LLMProvider.MultipleObjectsReturned):
            raise ReleaseSummaryConfigError("release_summary.provider", "LLM 接入别名不存在或不唯一。") from None
    return {"release_summary_enabled": enabled, "release_summary_provider": provider_id}


@dataclass(frozen=True)
class NewTask:
    task: MonitorTask
    rules: dict
    channels: tuple

    @property
    def requires_registry_token(self):
        return self.task.is_registry_source and self.task.registry_auth == MonitorTask.RegistryAuth.TOKEN


def _source_fields(task):
    fields = TARGET_FIELDS[task.source]
    if task.source == Source.GIT:
        base = ("git_remote_url", "git_auth")
        if task.git_auth == MonitorTask.GitAuth.HTTPS_TOKEN:
            return (*base, "token_env", "token_credential", "git_username_env", "git_username_credential")
        if task.git_auth == MonitorTask.GitAuth.SSH_KEY:
            return (*base, "ssh_key_env", "ssh_key_credential")
        return base
    if task.source == Source.DOCKER and task.registry_auth != MonitorTask.RegistryAuth.TOKEN:
        return tuple(field for field in fields if field != "registry_username")
    return fields


def _export_task(task):
    target = {}
    for name in _source_fields(task):
        value = getattr(task, name)
        if value:
            target[name] = value.alias if name in CREDENTIAL_FIELDS else value
    for reference, env_name in CREDENTIAL_FIELDS.items():
        if reference in target:
            target.pop(env_name, None)
    rules = {}
    for detection in task.detections.all():
        if not detection.enabled:
            continue
        allowed_rules = DETECTION_RULES[task.source].get(detection.kind)
        if allowed_rules is None or not isinstance(detection.rules, dict):
            raise TaskConfigError("选中任务有不支持的检测项或规则。")
        try:
            selected = {
                key: normalize_detection_rule_value(detection.rules[key], expected_type)
                for key, (_, expected_type) in allowed_rules.items()
                if key in detection.rules
            }
        except ValueError as error:
            raise TaskConfigError(str(error)) from None
        if task.source == Source.GITHUB and detection.kind == Kind.RELEASE:
            try:
                selected["scan_pages"] = github_release_scan_pages(selected, allow_legacy=True)
            except ValueError as error:
                raise TaskConfigError(str(error)) from None
        rules[detection.kind] = selected
    aliases = sorted(channel.alias for channel in task.channels.all())
    if not all(aliases):
        raise TaskConfigError("选中任务绑定的通道缺少别名。")
    config = {
        "config_id": str(task.config_id), "name": task.name, "software_group": task.software_group,
        "source": task.source, "interval_minutes": task.interval_minutes, "target": target,
        "detections": rules, "channels": aliases, "proxy": task.proxy.alias if task.proxy_id else None,
        "failure_alerts_enabled": task.failure_alerts_enabled, "failure_threshold": task.failure_threshold,
        "notify_on_first_check": task.notify_on_first_check,
    }
    if task.release_summary_enabled or task.release_summary_provider_id:
        config["release_summary"] = release_summary_settings(task)
    return config


def export_task_configs(queryset):
    tasks = list(
        queryset.select_related(*CREDENTIAL_FIELDS, "proxy", "release_summary_provider")
        .prefetch_related("detections", "channels")[:MAX_TASKS + 1]
    )
    if not tasks:
        raise TaskConfigError("请选择要导出的任务。")
    if len(tasks) > MAX_TASKS:
        raise TaskConfigError(f"单次导出最多 {MAX_TASKS} 个任务。")
    if any(task.source not in TARGET_FIELDS for task in tasks):
        raise TaskConfigError("选中任务包含不支持的数据源。")
    document = {
        "format_version": FORMAT_VERSION,
        "tasks": [_export_task(task) for task in tasks],
    }
    file_bytes = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(file_bytes) > MAX_BYTES:
        raise TaskConfigError(f"导出超过 {MAX_BYTES // 1024} KiB，请减少所选任务。")
    return file_bytes


def _unique_pairs(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise TaskConfigError("JSON 包含重复字段。")
        values[key] = value
    return values


def _reject_json_constant(value):
    raise TaskConfigError("JSON 包含不支持的数值。")


def decode_json(raw):
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_pairs, parse_constant=_reject_json_constant)
        # Escaped lone surrogates cannot be stored as UTF-8 by SQLite.
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return data
    except TaskConfigError:
        raise
    except (ValueError, RecursionError):
        raise TaskConfigError("配置必须是有效的 UTF-8 JSON。") from None


def parse_task_configs(raw):
    if not isinstance(raw, (str, bytes)):
        raise TaskConfigError("请选择 UTF-8 JSON 文件或粘贴 JSON。")
    try:
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if len(raw) > MAX_BYTES:
            raise TaskConfigError(f"配置文件超过 {MAX_BYTES // 1024} KiB。")
        data = decode_json(raw)
    except TaskConfigError:
        raise
    except (ValueError, RecursionError):
        raise TaskConfigError("配置必须是有效的 UTF-8 JSON。") from None
    if not isinstance(data, dict) or set(data) != {"format_version", "tasks"}:
        raise TaskConfigError("JSON 仅接受 format_version 和 tasks。")
    if type(data["format_version"]) is not int or data["format_version"] != FORMAT_VERSION:
        raise TaskConfigError("不支持此配置格式版本。")
    rows = data["tasks"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_TASKS:
        raise TaskConfigError(f"每次导入须包含 1 至 {MAX_TASKS} 个任务。")
    return rows


def _credential(alias, field):
    if not alias:
        return ""
    try:
        return CredentialReference.objects.get(alias=alias).pk
    except (CredentialReference.DoesNotExist, CredentialReference.MultipleObjectsReturned):
        raise TaskConfigError(f"凭据引用字段 {field} 的别名不存在或不唯一。") from None


def _target_data(target, source):
    if not isinstance(target, dict) or not set(target).issubset(TARGET_FIELDS[source]):
        raise TaskConfigError("target 含当前来源不支持的字段，或格式不正确。")
    if any(not isinstance(value, str) for value in target.values()):
        raise TaskConfigError("target 中的字段必须是文本。")
    values = dict(target)
    if "git_auth" in values and values["git_auth"] not in MonitorTask.GitAuth.values:
        raise TaskConfigError("Git 认证方式无效。")
    if "registry_auth" in values and values["registry_auth"] not in MonitorTask.RegistryAuth.values:
        raise TaskConfigError("仓库认证方式无效。")
    if values.get("registry_username") and values.get("registry_auth") != MonitorTask.RegistryAuth.TOKEN:
        raise TaskConfigError("Docker Hub 用户名仅适用于令牌认证。")
    for field, env_field in CREDENTIAL_FIELDS.items():
        if field in values:
            if values[field] and values.get(env_field):
                raise TaskConfigError("同一认证字段请只提供凭据别名或环境变量名。")
            values[field] = _credential(values[field], field)
    return values


def _detection_data(detections, source):
    allowed = DETECTION_RULES[source]
    if not isinstance(detections, dict) or not set(detections).issubset(allowed):
        raise TaskConfigError("detections 含当前来源不支持的检测项，或格式不正确。")
    if (source in (Source.WEB, Source.DIRECTORY) or source in REGISTRY_SOURCES) and set(detections) != {Kind.VERSION}:
        raise TaskConfigError("当前来源必须配置 Version 检测项。")
    values = {"checks": [kind for kind in detections if kind != Kind.VERSION]}
    for kind, rule in detections.items():
        fields = allowed[kind]
        if not isinstance(rule, dict) or not set(rule).issubset(fields):
            raise TaskConfigError("检测项包含不支持的规则。")
        for key, value in rule.items():
            field, expected_type = fields[key]
            try:
                value = normalize_detection_rule_value(value, expected_type)
            except ValueError as error:
                raise TaskConfigError(f"检测规则字段 {key} 无效：{error}") from None
            if key == "emphasis_keywords":
                try:
                    value = normalize_emphasis_keywords(value)
                except ValueError as error:
                    raise ReleaseEmphasisConfigError(str(error)) from None
            values[field] = value
        if source in REGISTRY_SOURCES:
            try:
                normalized = normalize_registry_rules(source, rule)
            except ValueError as error:
                raise TaskConfigError(str(error)) from None
            if not rule.keys() <= normalized.keys():
                raise TaskConfigError("检测规则包含当前监控模式不适用的字段。")
    return values


def _channels(aliases):
    if not isinstance(aliases, list) or any(not isinstance(alias, str) or not alias for alias in aliases):
        raise TaskConfigError("channels 必须是通道别名列表。")
    if len(set(aliases)) != len(aliases):
        raise TaskConfigError("通道别名重复。")
    channels = WebhookChannel.objects.in_bulk(aliases, field_name="alias")
    if len(channels) != len(aliases):
        raise TaskConfigError("绑定的通道别名不存在或不唯一。")
    return tuple(channels[alias] for alias in aliases)


def _prepare_task(row, form_class):
    if not isinstance(row, dict) or not set(row).issubset(TASK_FIELDS):
        raise TaskConfigError("任务包含不支持的配置字段。")
    identity = row.get("config_id")
    try:
        if not isinstance(identity, str):
            raise ValueError
        identity = UUID(identity)
    except ValueError:
        raise TaskConfigError("config_id 必须为 UUID。") from None
    source = row.get("source")
    if not isinstance(source, str) or source not in TARGET_FIELDS:
        raise TaskConfigError("数据源类型无效。")
    values = {"source": source, "enabled": False}
    for key, default in (
        ("name", ""), ("software_group", ""), ("interval_minutes", 15),
        ("failure_alerts_enabled", False), ("failure_threshold", 3), ("notify_on_first_check", True),
    ):
        value = row.get(key, default)
        if type(value) is not type(default):
            raise TaskConfigError(f"字段 {key} 类型不正确。")
        values[key] = value
    values.update(_target_data(row.get("target"), source))
    values.update(_detection_data(row.get("detections"), source))
    values.update(release_summary_fields(row.get("release_summary", {})))
    channels = _channels(row.get("channels", []))
    try:
        proxy = proxy_for_alias(row.get("proxy"))
    except ValueError as error:
        raise TaskConfigError(str(error)) from None
    form = form_class(
        data={**values, "channels": [channel.pk for channel in channels]},
        allow_empty_checks=True,
        allow_disabled_channel_bindings=True,
        allow_missing_registry_token=True,
    )
    if not form.is_valid():
        fields = [(form.fields[key].label or key) if key in form.fields else "任务" for key in form.errors]
        raise TaskConfigError(f"字段校验失败（{'、'.join(fields)}）。")
    task = form.save(commit=False)
    task.config_id = identity
    task.proxy = proxy
    return NewTask(task, form.detection_rules(), channels)


def prepare_task_configs(raw, form_class):
    seen = set()
    tasks = []
    for index, row in enumerate(parse_task_configs(raw), start=1):
        try:
            plan = _prepare_task(row, form_class)
            if plan.task.config_id in seen:
                raise TaskConfigError("config_id 在文件中重复。")
        except TaskConfigError as exc:
            raise TaskConfigError(f"第 {index} 项校验失败。{exc}") from None
        seen.add(plan.task.config_id)
        tasks.append(plan)
    existing = MonitorTask.objects.filter(config_id__in=seen).values_list("config_id", flat=True)
    conflicts = set(existing)
    for index, plan in enumerate(tasks, start=1):
        if plan.task.config_id in conflicts:
            raise TaskConfigError(f"第 {index} 项的 config_id 已存在。")
    return tasks


@transaction.atomic
def apply_task_configs(raw, form_class):
    tasks = prepare_task_configs(raw, form_class)
    try:
        for plan in tasks:
            save_task_configuration(plan.task, plan.rules)
            plan.task.channels.set(plan.channels)
    except IntegrityError:
        raise TaskConfigError("导入遇到配置冲突，整批未写入。") from None
    return len(tasks)
