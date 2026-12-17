from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .delivery import cancel_deliveries
from .models import CredentialReference, Delivery, Detection, MonitorTask, QueueRecord, UpdateEvent, WebhookChannel
from .pattern_filters import pattern_list
from .registry_config import DEFAULT_NPM_REGISTRY, REGISTRY_SOURCES, REGISTRY_TARGET_FIELDS, normalize_registry_rules
from .source_config import github_release_scan_pages
from .task_queue import CHECK, CONNECTION_TEST, active_task_queue, enqueue_tasks, sync_paused_check


TASK_FIELDS = (
    "name", "software_group", "source", "owner", "repo", "enabled", "interval_minutes",
    "gitlab_api_url", "gitlab_project", "git_remote_url", "web_url", "git_auth", "git_username_env",
    "ssh_key_env", "token_env", "auth_scope", "token_credential", "git_username_credential",
    "ssh_key_credential", "failure_alerts_enabled", "failure_threshold", "proxy", *REGISTRY_TARGET_FIELDS,
    "release_summary_enabled", "release_summary_provider", "notify_on_first_check",
)
ALERT_FIELDS = ("alert_failure_count", "first_failed_at", "incident_id")
BASELINE_FIELDS = ("generation", "initialized_at", "last_value", "last_checked_at",
                   "last_success_at", "consecutive_failures", "error_category", "last_error",
                   "last_notice", *ALERT_FIELDS)
GITHUB_RELEASE_NOTIFICATION_FIELDS = ("notify_release_title", "notify_release_notes")
RELEASE_EMPHASIS_FIELDS = ("emphasis_enabled", "emphasis_keywords")


def task_status(enabled, detections):
    status = MonitorTask.Status
    if not enabled:
        return status.PAUSED
    active = [item for item in detections if item.enabled]
    failed = sum(bool(item.consecutive_failures) for item in active)
    if failed:
        return status.FAILED if failed == len(active) else status.PARTIAL
    if active and all(item.initialized_at is not None for item in active):
        return status.OK
    return status.PENDING


def reset_baseline(item):
    item.generation += 1
    item.initialized_at = None
    item.last_value = None
    item.last_checked_at = None
    item.last_success_at = None
    item.consecutive_failures = 0
    item.error_category = ""
    item.last_error = ""
    item.last_notice = ""
    reset_alert(item)


def reset_alert(item):
    item.alert_failure_count = 0
    item.first_failed_at = None
    item.incident_id = None


def cancel_alert_deliveries(detection_ids):
    deliveries = Delivery.objects.filter(
        event__detection_id__in=detection_ids,
        event__event_type__in=(UpdateEvent.Type.SOURCE_FAILED, UpdateEvent.Type.SOURCE_RECOVERED),
        status__in=(Delivery.Status.PENDING, Delivery.Status.RETRY),
    )
    cancel_deliveries(deliveries, "告警已停用或监控范围已结束。")


def source_scope(task):
    if task.is_web_source:
        return task.source, task.web_url
    if task.is_registry_source:
        registry = (task.registry_url or DEFAULT_NPM_REGISTRY) if task.source == MonitorTask.Source.NPM else ""
        return task.source, task.repository, registry
    if task.source == MonitorTask.Source.GITHUB:
        return task.source, task.repository.casefold()
    if task.source == MonitorTask.Source.GITLAB:
        return task.source, task.gitlab_api_url, task.gitlab_project
    return task.source, task.git_remote_url


def authentication_scope(task):
    if task.is_registry_source:
        if task.source not in (MonitorTask.Source.DOCKER, MonitorTask.Source.NPM):
            return ()
        if task.registry_auth == MonitorTask.RegistryAuth.TOKEN:
            username = task.registry_username if task.source == MonitorTask.Source.DOCKER else ""
            return task.registry_auth, username, task.registry_token_encrypted
        return (task.registry_auth,)
    token = (task.token_credential_id, "" if task.token_credential_id else task.token_env)
    if task.source in (MonitorTask.Source.GITHUB, MonitorTask.Source.GITLAB):
        return token, task.auth_scope
    if task.source != MonitorTask.Source.GIT:
        return ()
    if task.git_auth == MonitorTask.GitAuth.HTTPS_TOKEN:
        credentials = (token, task.git_username_credential_id,
                       "" if task.git_username_credential_id else task.git_username_env)
    elif task.git_auth == MonitorTask.GitAuth.SSH_KEY:
        credentials = (task.ssh_key_credential_id, "" if task.ssh_key_credential_id else task.ssh_key_env)
    else:
        credentials = ()
    return task.git_auth, credentials


def detection_scope(source, kind, rules):
    scope = _detection_defaults(source, kind, rules)
    if not isinstance(scope, dict):
        return scope
    # The order and multiplicity of OR alternatives cannot change the monitored set.
    scope = scope.copy()
    for key in ("include", "exclude", "entry_include", "entry_exclude"):
        if key in scope:
            try:
                scope[key] = sorted(set(pattern_list(scope[key])))
            except ValueError:
                # An invalid legacy rule must still be editable.
                pass
    return scope


def _detection_defaults(source, kind, rules):
    # Previously saved rules may omit optional defaults now carried by the form.
    if not isinstance(rules, dict):
        return rules
    if source in REGISTRY_SOURCES and kind == Detection.Kind.VERSION:
        try:
            return normalize_registry_rules(source, rules)
        except (ValueError, TypeError, AttributeError):
            return rules
    if kind == Detection.Kind.VERSION:
        defaults = {"strategy": "single", "strip_v": False, "include": "", "exclude": ""}
        if source == MonitorTask.Source.DIRECTORY:
            defaults.update(strategy="all", entry_type="any", entry_include="", entry_exclude="")
        return {**defaults, **rules}
    if kind == Detection.Kind.TAG:
        return {"include": "", "exclude": "", **rules}
    if kind == Detection.Kind.RELEASE and source in MonitorTask.RELEASE_SOURCES:
        defaults = {}
        fields_without_baseline_effect = {*GITHUB_RELEASE_NOTIFICATION_FIELDS, *RELEASE_EMPHASIS_FIELDS}
        if source == MonitorTask.Source.GITHUB:
            defaults["include_prereleases"] = False
            fields_without_baseline_effect.add("scan_pages")
        return {
            **defaults, "include": "", "exclude": "",
            **{key: value for key, value in rules.items() if key not in fields_without_baseline_effect},
        }
    return rules


@transaction.atomic
def save_task_configuration(task, rules):
    if task.uses_version_detection and set(rules) != {Detection.Kind.VERSION}:
        raise ValueError("该数据源必须配置一个版本检测项。")
    if not task.uses_version_detection and Detection.Kind.VERSION in rules:
        raise ValueError("仓库任务应使用对应的 Commit、Release 或 Tag 检测项。")
    if task.source == MonitorTask.Source.GIT and Detection.Kind.RELEASE in rules:
        raise ValueError("通用 Git 仅支持 Commit 和 Tag 检测。")
    if task.source == MonitorTask.Source.GITHUB and Detection.Kind.RELEASE in rules:
        github_release_scan_pages(rules[Detection.Kind.RELEASE])
    if task.is_registry_source:
        rules = {Detection.Kind.VERSION: normalize_registry_rules(task.source, rules[Detection.Kind.VERSION])}
    if task.pk is None:
        task.status = task_status(task.enabled, [])
        task.save()
        Detection.objects.bulk_create(
            [Detection(task=task, kind=kind, rules=rule) for kind, rule in rules.items()]
        )
        return

    current = MonitorTask.objects.get(pk=task.pk, deleted_at__isnull=True)
    previous_preview_source = current.uses_version_detection
    items = {item.kind: item for item in current.detections.all()}
    source_changed = source_scope(current) != source_scope(task)
    auth_changed = authentication_scope(current) != authentication_scope(task)
    proxy_changed = current.proxy_id != task.proxy_id
    eligibility_changed = current.enabled != task.enabled
    alert_toggle = current.failure_alerts_enabled != task.failure_alerts_enabled
    alert_change = alert_toggle or current.failure_threshold != task.failure_threshold
    connection_changed = source_changed or auth_changed or proxy_changed
    reschedule = connection_changed or eligibility_changed or current.interval_minutes != task.interval_minutes
    if current.release_summary_enabled and (
        not task.release_summary_enabled or current.release_summary_provider_id != task.release_summary_provider_id
        or source_changed or Detection.Kind.RELEASE not in rules
    ):
        from .release_summaries import cancel_task_summaries

        cancel_task_summaries(task.pk, "任务的 AI 摘要配置已变更。")
    canceled_ids = []
    for kind in Detection.Kind:
        item = items.get(kind)
        enabled = kind in rules
        if item is None:
            if enabled:
                items[kind] = Detection.objects.create(task=current, kind=kind, rules=rules[kind])
                reschedule = connection_changed = True
            continue

        new_rules = rules.get(kind)
        rule_changed = enabled and item.rules != new_rules
        scope_changed = rule_changed and (
            detection_scope(current.source, kind, item.rules) != detection_scope(task.source, kind, new_rules)
        )
        page_limit_changed = (
            rule_changed and not source_changed and kind == Detection.Kind.RELEASE
            and task.source == MonitorTask.Source.GITHUB
            and github_release_scan_pages(item.rules, allow_legacy=True) != github_release_scan_pages(new_rules)
        )
        if rule_changed and not scope_changed and not source_changed and not (
            task.source in MonitorTask.RELEASE_SOURCES and kind == Detection.Kind.RELEASE
        ):
            # The original representation also carries the existing web cache identity.
            new_rules, rule_changed = item.rules, False
        reset = source_changed or scope_changed
        toggle = item.enabled != enabled
        if not (reset or page_limit_changed or auth_changed or proxy_changed or eligibility_changed or toggle or alert_change):
            if rule_changed:
                item.rules = new_rules
                item.save(update_fields=["rules"])
            continue
        item.enabled = enabled
        if enabled:
            item.rules = new_rules
        item.revision += 1
        fields = ["enabled", "rules", "revision"]
        if reset:
            reset_baseline(item)
            fields.extend(BASELINE_FIELDS)
        elif alert_toggle or (toggle and not enabled):
            reset_alert(item)
            fields.extend(ALERT_FIELDS)
        if reset or (alert_toggle and not task.failure_alerts_enabled) or (toggle and not enabled):
            canceled_ids.append(item.pk)
        item.save(update_fields=fields)
        reschedule = True
        connection_changed = connection_changed or page_limit_changed or toggle or (
            rule_changed and kind in (Detection.Kind.COMMIT, Detection.Kind.VERSION)
        )

    for field in TASK_FIELDS:
        setattr(current, field, getattr(task, field))
    current.status = task_status(current.enabled, items.values())
    fields = [*TASK_FIELDS, "status", "updated_at"]
    if reschedule:
        current.schedule_revision += 1
        current.next_check_at = timezone.now()
        fields.extend(("schedule_revision", "next_check_at"))
    if connection_changed:
        status = MonitorTask.ConnectionStatus
        expired = previous_preview_source and current.uses_version_detection and (
            current.connection_checked_at is not None or current.connection_status == status.STALE
        )
        current.connection_status = status.STALE if expired else status.UNTESTED
        current.connection_checked_at = None
        current.connection_error = ""
        current.connection_preview = {}
        fields.extend(("connection_status", "connection_checked_at", "connection_error", "connection_preview"))
    current.save(update_fields=fields)
    if eligibility_changed:
        sync_paused_check(current)
    if canceled_ids:
        cancel_alert_deliveries(canceled_ids)


@transaction.atomic
def delete_monitor_task(task_id):
    task = MonitorTask.objects.select_for_update().filter(pk=task_id).first()
    if task is None:
        return "not_found"
    if task.deleted_at is not None:
        return "unchanged"

    now = timezone.now()
    task.deleted_at = now
    task.enabled = False
    task.status = MonitorTask.Status.PAUSED
    task.check_requested_at = None
    task.connection_requested_at = None
    task.schedule_revision += 1
    task.request_revision += 1
    task.connection_request_revision += 1
    task.save(update_fields=(
        "deleted_at", "enabled", "status", "check_requested_at", "connection_requested_at",
        "schedule_revision", "request_revision", "connection_request_revision", "updated_at",
    ))
    task.detections.update(revision=F("revision") + 1)
    reason = "监控任务已删除。"
    from .release_summaries import cancel_task_summaries

    cancel_task_summaries(task.pk, reason)
    active_task_queue(task=task, kind__in=(CHECK, CONNECTION_TEST)).update(
        status=QueueRecord.Status.CANCELED, finished_at=now, available_at=None, result="", error=reason,
    )
    cancel_deliveries(
        Delivery.objects.filter(
            event__detection__task=task, status__in=(Delivery.Status.PENDING, Delivery.Status.RETRY),
        ),
        reason,
    )
    return "deleted"


@transaction.atomic
def set_tasks_enabled(task_ids, enabled):
    tasks = list(MonitorTask.objects.filter(pk__in=task_ids, deleted_at__isnull=True).exclude(enabled=enabled))
    now = timezone.now()
    for task in tasks:
        task.detections.update(revision=F("revision") + 1)
        task.enabled = enabled
        task.status = task_status(enabled, task.detections.all())
        task.schedule_revision += 1
        task.next_check_at = now
        task.save(update_fields=("enabled", "status", "schedule_revision", "next_check_at", "updated_at"))
        sync_paused_check(task)
    return len(tasks)


def queue_checks(task_ids, *, batch_id=None):
    return enqueue_tasks(
        MonitorTask.objects.filter(pk__in=task_ids, enabled=True, deleted_at__isnull=True),
        CHECK, "check_requested_at", "request_revision", batch_id=batch_id,
    )


def queue_connection_tests(task_ids, *, batch_id=None):
    return enqueue_tasks(
        MonitorTask.objects.filter(pk__in=task_ids, deleted_at__isnull=True),
        CONNECTION_TEST, "connection_requested_at", "connection_request_revision", batch_id=batch_id,
    )


@transaction.atomic
def rebaseline_detections(detection_ids):
    selected = defaultdict(list)
    for item in Detection.objects.filter(pk__in=detection_ids, task__deleted_at__isnull=True):
        selected[item.task_id].append(item)

    for task_id, items in selected.items():
        for item in items:
            item.revision += 1
            reset_baseline(item)
            item.first_check_completed = True
            item.save(update_fields=("revision", "first_check_completed", *BASELINE_FIELDS))
        cancel_alert_deliveries([item.pk for item in items])
        task = MonitorTask.objects.get(pk=task_id)
        task.status = task_status(task.enabled, task.detections.all())
        fields = ["status"]
        if task.enabled and any(item.enabled for item in items):
            task.schedule_revision += 1
            task.next_check_at = timezone.now()
            fields.extend(("schedule_revision", "next_check_at"))
        task.save(update_fields=fields)
    return sum(map(len, selected.values()))


def channel_target(channel):
    if channel.kind == WebhookChannel.Kind.DINGTALK:
        return (
            channel.kind, channel.dingtalk_app_key, channel.encrypted_dingtalk_app_secret,
            channel.dingtalk_robot_code, channel.dingtalk_open_conversation_id, channel.dingtalk_card_template_id,
            channel.proxy_id,
        )
    if channel.kind == WebhookChannel.Kind.BARK:
        return channel.kind, channel.bark_server_url, channel.encrypted_bark_device_key, channel.proxy_id
    if channel.kind == WebhookChannel.Kind.TELEGRAM:
        if channel.encrypted_bot_token:
            reference = ("stored", channel.encrypted_bot_token)
        else:
            name = channel.bot_token_credential.env_name if channel.bot_token_credential_id else channel.bot_token_env
            reference = ("environment", name)
        return channel.kind, reference, channel.chat_id, channel.message_thread_id
    if channel.encrypted_webhook_url or channel.direct_webhook_config:
        return channel.kind, "stored", channel.encrypted_webhook_url
    reference = channel.url_credential.env_name if channel.url_credential_id else channel.url_env
    return channel.kind, "environment", reference


def unfinished_for(channels):
    return Delivery.objects.filter(channel__in=channels, status__in=(Delivery.Status.PENDING, Delivery.Status.RETRY))


def validate_channel_target_change(existing, new):
    if channel_target(existing) != channel_target(new) and unfinished_for([existing.pk]).exists():
        raise ValidationError("通道有待投递或重试记录，处理完成后才能修改通知类型或目标。")


@transaction.atomic
def save_channel_configuration(channel):
    was_default = False
    if channel.pk is not None:
        existing = WebhookChannel.objects.get(pk=channel.pk)
        validate_channel_target_change(existing, channel)
        channel.target_revision = existing.target_revision + int(channel_target(existing) != channel_target(channel))
        was_default = existing.is_default
    channel.is_default = was_default and channel.enabled
    channel.save()
    return was_default and not channel.enabled


@transaction.atomic
def set_default_channel(channel_id):
    selected = WebhookChannel.objects.filter(pk=channel_id, enabled=True).only("is_default").first()
    if selected is None:
        raise ValidationError("只能将已启用的通知通道设为全局默认。")
    if selected.is_default:
        return
    now = timezone.now()
    WebhookChannel.objects.filter(is_default=True).update(is_default=False, updated_at=now)
    WebhookChannel.objects.filter(pk=channel_id).update(is_default=True, updated_at=now)


def clear_default_channels(channel_ids):
    return WebhookChannel.objects.filter(pk__in=channel_ids, is_default=True).update(
        is_default=False, updated_at=timezone.now(),
    )


def tasks_using_reference(ref_id):
    return MonitorTask.objects.filter(
        Q(token_credential_id=ref_id) | Q(git_username_credential_id=ref_id) | Q(ssh_key_credential_id=ref_id)
    )


def targets_using_reference(ref_id):
    return WebhookChannel.objects.filter(
        Q(kind=WebhookChannel.Kind.TELEGRAM, bot_token_credential_id=ref_id, encrypted_bot_token="")
        | Q(
            kind__in=(WebhookChannel.Kind.WEBHOOK, WebhookChannel.Kind.LARK), url_credential_id=ref_id,
            encrypted_webhook_url="",
            direct_webhook_config=False,
        )
    )


def credential_material(reference):
    return reference.env_name, reference.encrypted_data


def validate_credential_change(existing, new):
    if existing.kind != new.kind and (
        tasks_using_reference(existing.pk).exists()
        or WebhookChannel.objects.filter(
            Q(url_credential=existing) | Q(bot_token_credential=existing) | Q(signing_credential=existing)
        ).exists()
    ):
        raise ValidationError("先解除该凭据的绑定，再修改类型。")
    if existing.env_name != new.env_name and unfinished_for(targets_using_reference(existing.pk)).exists():
        raise ValidationError("引用此目标凭据的通道有待投递或重试记录，处理完成后才能修改环境变量名。")


@transaction.atomic
def save_credential_configuration(reference, *, preserve_material=False):
    if reference.pk is not None:
        existing = CredentialReference.objects.get(pk=reference.pk)
        if preserve_material:
            reference.kind = existing.kind
            reference.env_name = existing.env_name
            reference.encrypted_data = existing.encrypted_data
        validate_credential_change(existing, reference)
        if existing.env_name != reference.env_name:
            targets_using_reference(reference.pk).update(target_revision=F("target_revision") + 1)
        if credential_material(existing) != credential_material(reference):
            tasks = tasks_using_reference(reference.pk).filter(deleted_at__isnull=True)
            Detection.objects.filter(task__in=tasks).update(revision=F("revision") + 1)
            tasks.update(
                schedule_revision=F("schedule_revision") + 1, next_check_at=timezone.now(),
                connection_status=MonitorTask.ConnectionStatus.UNTESTED, connection_error="",
                connection_checked_at=None, connection_preview={},
            )
    reference.save()
