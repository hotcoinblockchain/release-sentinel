from uuid import UUID

from django.core.exceptions import ValidationError
from django.views.decorators.debug import sensitive_variables

from sentinel.monitoring.configuration import TASK_FIELDS
from sentinel.monitoring.credentials import decrypt_secret, encrypt_secret
from sentinel.monitoring.git_remote import _valid_ref, git_transport, normalize_git_remote
from sentinel.monitoring.models import CredentialReference, Detection, MonitorTask
from sentinel.monitoring.registry_config import (
    REGISTRY_SOURCES,
    REGISTRY_TARGET_FIELDS,
    normalize_docker_repository,
    normalize_docker_username,
    normalize_maven_coordinate,
    normalize_npm_name,
    normalize_npm_registry,
    normalize_pypi_name,
    normalize_registry_rules,
    normalize_registry_token,
)
from sentinel.monitoring.release_emphasis import normalize_emphasis_keywords
from sentinel.monitoring.source_config import (
    github_release_scan_pages, normalize_gitlab_api_url, normalize_gitlab_project, normalize_web_url,
)
from sentinel.monitoring.task_config_io import (
    DETECTION_RULES, ReleaseSummaryConfigError, normalize_detection_rule_value, release_summary_fields,
    release_summary_settings,
)
from sentinel.monitoring.web_versions import MAX_PATTERN_LENGTH, validate_version_rules

from .backup_codec import BackupError
from .backup_resources import backup_proxy_for_alias


CONFIG_FIELDS = tuple(field for field in TASK_FIELDS if field not in (
    "enabled", "proxy", "release_summary_enabled", "release_summary_provider", "notify_on_first_check",
    *REGISTRY_TARGET_FIELDS,
))
ROW_FIELDS = {*CONFIG_FIELDS, "config_id", "channels", "detections"}
REGISTRY_CONFIG_FIELDS = tuple(field for field in REGISTRY_TARGET_FIELDS if field != "registry_token_encrypted")
REGISTRY_ROW_FIELDS = {*REGISTRY_CONFIG_FIELDS, "registry_token"}
FIELD_TYPES = {"interval_minutes": int, "failure_alerts_enabled": bool, "failure_threshold": int}
REFERENCE_KINDS = {
    "token_credential": (CredentialReference.Kind.TOKEN,),
    "git_username_credential": (CredentialReference.Kind.ACCOUNT, CredentialReference.Kind.USERNAME),
    "ssh_key_credential": (CredentialReference.Kind.SSH_KEY,),
}


def _task_queryset():
    return MonitorTask.objects.select_related(*REFERENCE_KINDS, "proxy", "release_summary_provider").prefetch_related(
        "detections", "channels",
    )


def _normalize_scan_pages(rules):
    if not isinstance(rules, dict) or "scan_pages" not in rules:
        return rules
    try:
        return {**rules, "scan_pages": github_release_scan_pages(rules, allow_legacy=True)}
    except ValueError as error:
        raise BackupError(str(error)) from None


@sensitive_variables()
def _task_row(task):
    fields = {name: getattr(task, name) for name in CONFIG_FIELDS}
    for field in REFERENCE_KINDS:
        reference = fields[field]
        fields[field] = reference.alias if reference is not None else None
    if task.release_summary_enabled or task.release_summary_provider_id:
        fields["release_summary"] = release_summary_settings(task)
    if task.is_registry_source:
        fields.update({name: getattr(task, name) for name in REGISTRY_CONFIG_FIELDS})
        fields["registry_token"] = decrypt_secret(task.registry_token_encrypted) if task.registry_token_encrypted else ""
    return {
        **fields,
        "config_id": str(task.config_id),
        "notify_on_first_check": task.notify_on_first_check,
        "proxy": task.proxy.alias if task.proxy_id else None,
        "channels": sorted(channel.alias for channel in task.channels.all()),
        "detections": [
            {"kind": item.kind, "enabled": item.enabled, "rules": _normalize_scan_pages(item.rules)}
            for item in sorted(task.detections.all(), key=lambda item: item.kind)
        ],
    }


@sensitive_variables()
def export_task_rows() -> list[dict]:
    return [_task_row(task) for task in _task_queryset().filter(deleted_at__isnull=True).order_by("config_id")]


def _credential(alias, field, credentials):
    if alias is None:
        return None
    if isinstance(alias, str) and (reference := credentials.get(alias)) is not None:
        if reference.kind in REFERENCE_KINDS[field]:
            return reference
    raise BackupError("任务的凭据引用不存在或类型不匹配。")


def _channel_objects(aliases, channels):
    if not isinstance(aliases, list) or any(not isinstance(alias, str) or not alias for alias in aliases):
        raise BackupError("任务的通知通道配置无效。")
    if len(set(aliases)) != len(aliases) or any(alias not in channels for alias in aliases):
        raise BackupError("任务的通知通道引用不存在或重复。")
    return [channels[alias] for alias in aliases]


def _validate_target(task):
    source = MonitorTask.Source
    try:
        if task.source == source.GITHUB:
            if not task.owner or not task.repo:
                raise ValueError
        elif task.source == source.GITLAB:
            normalize_gitlab_api_url(task.gitlab_api_url)
            normalize_gitlab_project(task.gitlab_project)
        elif task.source == source.GIT:
            _validate_git_target(task)
        elif task.is_web_source:
            normalize_web_url(task.web_url)
        elif task.is_registry_source:
            _validate_registry_target(task)
    except ValueError:
        raise BackupError("任务的来源地址或认证配置无效。") from None


def _validate_registry_target(task):
    source = MonitorTask.Source
    if task.source == source.DOCKER:
        normalize_docker_repository(task.registry_target)
        if task.registry_auth == MonitorTask.RegistryAuth.TOKEN:
            normalize_docker_username(task.registry_username)
    elif task.source == source.NPM:
        normalize_npm_name(task.registry_target)
        normalize_npm_registry(task.registry_url)
    elif task.source == source.PYPI:
        normalize_pypi_name(task.registry_target)
    else:
        normalize_maven_coordinate(task.maven_group, task.registry_target)
    if task.source not in (source.DOCKER, source.NPM) and task.registry_auth != MonitorTask.RegistryAuth.ANONYMOUS:
        raise ValueError


def _validate_git_target(task):
    remote = normalize_git_remote(task.git_remote_url)
    auth = MonitorTask.GitAuth
    if git_transport(remote) == "https":
        if task.git_auth not in (auth.ANONYMOUS, auth.HTTPS_TOKEN):
            raise ValueError
        if task.git_auth == auth.HTTPS_TOKEN:
            username = task.git_username_credential
            if username is not None and username.kind == CredentialReference.Kind.ACCOUNT:
                return
            if not (username or task.git_username_env) or not (task.token_credential or task.token_env):
                raise ValueError
    elif task.git_auth not in (auth.SSH_AGENT, auth.SSH_KEY):
        raise ValueError
    elif task.git_auth == auth.SSH_KEY and not (task.ssh_key_credential or task.ssh_key_env):
        raise ValueError


def _validate_rules(source, kind, enabled, rules):
    allowed = DETECTION_RULES[source].get(kind)
    if not enabled:
        # Disabled rows can retain rule fields from a source previously used by this task.
        allowed = {}
        for source_rules in DETECTION_RULES.values():
            allowed.update(source_rules.get(kind, {}))
    if allowed is None or not isinstance(rules, dict) or not rules.keys() <= allowed.keys():
        raise BackupError("任务的检测项或规则不适用于当前来源。")
    for name, value in rules.items():
        # Validate without rewriting the backup, including disabled rows and legacy strings.
        try:
            normalize_detection_rule_value(value, allowed[name][1])
        except ValueError as error:
            raise BackupError(f"检测规则 {name} 无效。{error}") from None
        length_limit = MAX_PATTERN_LENGTH if name == "pattern" else 255
        if isinstance(value, str) and (len(value) > length_limit or "\x00" in value):
            raise BackupError("任务的检测规则字段内容无效。")
    if "emphasis_keywords" in rules:
        try:
            normalize_emphasis_keywords(rules["emphasis_keywords"])
        except ValueError as error:
            raise BackupError(str(error)) from None
    if not enabled:
        return
    if kind == Detection.Kind.COMMIT:
        branch = rules.get("branch", "")
        if branch == "HEAD" or branch.startswith("-") or not _valid_ref(branch):
            raise BackupError("任务的 Commit 分支无效。")
    elif kind == Detection.Kind.VERSION:
        try:
            if source in REGISTRY_SOURCES:
                normalized = normalize_registry_rules(source, rules)
                if not rules.keys() <= normalized.keys():
                    raise ValueError
            else:
                validate_version_rules(source, rules)
        except ValueError:
            raise BackupError("任务的版本提取规则无效。") from None


def _detections(rows, source):
    if not isinstance(rows, list):
        raise BackupError("任务的检测项格式无效。")
    items = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"kind", "enabled", "rules"}:
            raise BackupError("任务的检测项格式无效。")
        kind, enabled, rules = row["kind"], row["enabled"], row["rules"]
        if not isinstance(kind, str) or kind not in Detection.Kind.values or kind in items or type(enabled) is not bool:
            raise BackupError("任务的检测项类型或启用状态无效或重复。")
        _validate_rules(source, kind, enabled, rules)
        items[kind] = {**row, "rules": _normalize_scan_pages(rules)}
    return [items[kind] for kind in sorted(items)]


@sensitive_variables()
def _prepare_task(row, credentials, channels):
    optional_fields = {"proxy", "release_summary", "notify_on_first_check", *REGISTRY_ROW_FIELDS}
    if not isinstance(row, dict) or set(row) - optional_fields != ROW_FIELDS:
        raise BackupError("任务配置字段不完整或包含未知字段。")
    raw_id = row["config_id"]
    try:
        identity = UUID(raw_id) if isinstance(raw_id, str) else None
    except ValueError:
        identity = None
    if identity is None:
        raise BackupError("任务配置标识不是有效的 UUID。")

    fields = {}
    for name in CONFIG_FIELDS:
        value = row[name]
        if name in REFERENCE_KINDS:
            value = _credential(value, name, credentials)
        elif type(value) is not FIELD_TYPES.get(name, str) or (isinstance(value, str) and "\x00" in value):
            raise BackupError("任务配置字段类型或内容无效。")
        fields[name] = value
    if "notify_on_first_check" in row:
        if type(row["notify_on_first_check"]) is not bool:
            raise BackupError("首次检查通知当前版本必须为布尔值。")
        fields["notify_on_first_check"] = row["notify_on_first_check"]
    registry_fields = {}
    if isinstance(fields["source"], str) and fields["source"] in REGISTRY_SOURCES:
        for name in REGISTRY_CONFIG_FIELDS:
            value = row.get(name, MonitorTask._meta.get_field(name).get_default())
            if not isinstance(value, str) or "\x00" in value:
                raise BackupError("任务的仓库配置字段无效。")
            registry_fields[name] = value
        fields.update(registry_fields)
        token = row.get("registry_token", "")
        if not isinstance(token, str) or (token and registry_fields["registry_auth"] != MonitorTask.RegistryAuth.TOKEN):
            raise BackupError("任务的仓库认证令牌无效。")
        if token:
            try:
                token = normalize_registry_token(token)
            except ValueError:
                raise BackupError("任务的仓库认证令牌无效。") from None
            fields["registry_token_encrypted"] = encrypt_secret(token)
        registry_fields["registry_token"] = token
    elif row.keys() & REGISTRY_ROW_FIELDS:
        raise BackupError("任务包含与数据源不相符的仓库配置。")
    alias = row.get("proxy")
    proxy = backup_proxy_for_alias(alias)
    try:
        summary = release_summary_fields(row.get("release_summary", {}))
    except ReleaseSummaryConfigError as error:
        raise BackupError(str(error)) from None
    task = MonitorTask(
        config_id=identity, enabled=False, status=MonitorTask.Status.PAUSED, proxy=proxy, **fields,
        release_summary_enabled=summary["release_summary_enabled"],
        release_summary_provider_id=summary["release_summary_provider"],
    )
    try:
        task.full_clean(validate_unique=False)
    except ValidationError as error:
        raise BackupError(f"任务配置含无效字段（{'、'.join(error.message_dict)}）。") from None

    _validate_target(task)
    detections = _detections(row["detections"], task.source)
    if task.release_summary_enabled and (task.source not in MonitorTask.RELEASE_SOURCES or not task.release_summary_provider_id
                                         or not any(item["kind"] == Detection.Kind.RELEASE and item["enabled"]
                                                    for item in detections)):
        raise BackupError("启用 AI 摘要需要 GitHub 或 GitLab Release 检测项和已配置的 LLM 接入。")
    links = _channel_objects(row["channels"], channels)
    canonical = {
        **row, **registry_fields, "config_id": str(identity), "proxy": alias, "detections": detections,
        "channels": sorted(row["channels"]),
    }
    if task.release_summary_enabled or task.release_summary_provider_id:
        canonical["release_summary"] = release_summary_settings(task)
    else:
        canonical.pop("release_summary", None)
    return task, detections, links, canonical


@sensitive_variables()
def restore_task_rows(rows, credentials, channels) -> int:
    if not isinstance(rows, list):
        raise BackupError("任务列表格式无效。")
    plans = {}
    for index, row in enumerate(rows, start=1):
        try:
            task, detections, links, canonical = _prepare_task(row, credentials, channels)
            if task.config_id in plans:
                raise BackupError("任务配置标识在备份中重复。")
        except BackupError as error:
            raise BackupError(f"第 {index} 项任务无法恢复。{error}") from None
        plans[task.config_id] = (task, detections, links, canonical)

    existing = _task_queryset().in_bulk(plans, field_name="config_id")
    for identity, current in existing.items():
        if current.deleted_at is not None:
            raise BackupError("备份中的任务标识对应已删除的任务。")
        current_row = _task_row(current)
        incoming_row = plans[identity][3]
        if "notify_on_first_check" not in incoming_row:
            current_row.pop("notify_on_first_check")
        if current_row != incoming_row:
            raise BackupError("备份中的任务配置与已有同标识任务不一致。")

    for identity in existing:
        del plans[identity]
    for task, detections, links, _ in plans.values():
        task.save()
        Detection.objects.bulk_create([Detection(task=task, **item) for item in detections])
        task.channels.set(links)
    return len(plans)
