from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import CredentialReference, Delivery, Detection, MonitorTask, UpdateEvent, WebhookChannel


TASK_FIELDS = (
    "name", "software_group", "source", "owner", "repo", "enabled", "interval_minutes",
    "gitlab_api_url", "gitlab_project", "git_remote_url", "web_url", "git_auth", "git_username_env",
    "ssh_key_env", "token_env", "auth_scope", "token_credential", "git_username_credential",
    "ssh_key_credential", "failure_alerts_enabled", "failure_threshold",
)
ALERT_FIELDS = ("alert_failure_count", "first_failed_at", "incident_id")
BASELINE_FIELDS = ("generation", "initialized_at", "last_value", "last_checked_at",
                   "last_success_at", "consecutive_failures", "error_category", "last_error",
                   "last_notice", *ALERT_FIELDS)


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
    Delivery.objects.filter(
        event__detection_id__in=detection_ids,
        event__event_type__in=(UpdateEvent.Type.SOURCE_FAILED, UpdateEvent.Type.SOURCE_RECOVERED),
        status__in=(Delivery.Status.PENDING, Delivery.Status.RETRY),
    ).update(
        status=Delivery.Status.CANCELED, next_attempt_at=None, updated_at=timezone.now(),
        last_error="告警已停用或监控范围已结束。",
    )


def source_scope(task):
    if task.is_web_source:
        return task.source, task.web_url
    if task.source == MonitorTask.Source.GITHUB:
        return task.source, task.repository.casefold()
    if task.source == MonitorTask.Source.GITLAB:
        return task.source, task.gitlab_api_url, task.gitlab_project
    return task.source, task.git_remote_url


def authentication_scope(task):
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


@transaction.atomic
def save_task_configuration(task, rules):
    if task.is_web_source and set(rules) != {Detection.Kind.VERSION}:
        raise ValueError("网页和目录任务必须配置版本检测项。")
    if not task.is_web_source and Detection.Kind.VERSION in rules:
        raise ValueError("仓库任务应使用对应的 Commit、Release 或 Tag 检测项。")
    if task.source == MonitorTask.Source.GIT and Detection.Kind.RELEASE in rules:
        raise ValueError("通用 Git 仅支持 Commit 和 Tag 检测。")
    if task.pk is None:
        task.status = task_status(task.enabled, [])
        task.save()
        Detection.objects.bulk_create(
            [Detection(task=task, kind=kind, rules=rule) for kind, rule in rules.items()]
        )
        return

    current = MonitorTask.objects.get(pk=task.pk)
    previous_web_source = current.is_web_source
    items = {item.kind: item for item in current.detections.all()}
    source_changed = source_scope(current) != source_scope(task)
    auth_changed = authentication_scope(current) != authentication_scope(task)
    eligibility_changed = current.enabled != task.enabled
    alert_toggle = current.failure_alerts_enabled != task.failure_alerts_enabled
    alert_change = alert_toggle or current.failure_threshold != task.failure_threshold
    reschedule = source_changed or auth_changed or eligibility_changed or current.interval_minutes != task.interval_minutes
    connection_changed = source_changed or auth_changed
    canceled_ids = []
    for kind in Detection.Kind:
        item = items.get(kind)
        enabled = kind in rules
        if item is None:
            if enabled:
                items[kind] = Detection.objects.create(task=current, kind=kind, rules=rules[kind])
                reschedule = connection_changed = True
            continue

        rule_changed = enabled and item.rules != rules[kind]
        reset = source_changed or rule_changed
        toggle = item.enabled != enabled
        if not (reset or auth_changed or eligibility_changed or toggle or alert_change):
            continue
        item.enabled = enabled
        if enabled:
            item.rules = rules[kind]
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
        connection_changed = connection_changed or toggle or (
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
        expired = previous_web_source and current.is_web_source and (
            current.connection_checked_at is not None or current.connection_status == status.STALE
        )
        current.connection_status = status.STALE if expired else status.UNTESTED
        current.connection_checked_at = None
        current.connection_error = ""
        current.connection_preview = {}
        fields.extend(("connection_status", "connection_checked_at", "connection_error", "connection_preview"))
    current.save(update_fields=fields)
    if canceled_ids:
        cancel_alert_deliveries(canceled_ids)


@transaction.atomic
def set_tasks_enabled(task_ids, enabled):
    tasks = list(MonitorTask.objects.filter(pk__in=task_ids).exclude(enabled=enabled))
    now = timezone.now()
    for task in tasks:
        task.detections.update(revision=F("revision") + 1)
        task.enabled = enabled
        task.status = task_status(enabled, task.detections.all())
        task.schedule_revision += 1
        task.next_check_at = now
        task.save(update_fields=("enabled", "status", "schedule_revision", "next_check_at", "updated_at"))
    return len(tasks)


def queue_checks(task_ids):
    return MonitorTask.objects.filter(pk__in=task_ids, enabled=True).update(
        check_requested_at=timezone.now(), request_revision=F("request_revision") + 1,
    )


def queue_connection_tests(task_ids):
    return MonitorTask.objects.filter(pk__in=task_ids).update(
        connection_requested_at=timezone.now(),
        connection_request_revision=F("connection_request_revision") + 1,
    )


@transaction.atomic
def rebaseline_detections(detection_ids):
    selected = defaultdict(list)
    for item in Detection.objects.filter(pk__in=detection_ids):
        selected[item.task_id].append(item)

    for task_id, items in selected.items():
        for item in items:
            item.revision += 1
            reset_baseline(item)
            item.save(update_fields=("revision", *BASELINE_FIELDS))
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
    if channel.kind == WebhookChannel.Kind.TELEGRAM:
        reference = channel.bot_token_credential.env_name if channel.bot_token_credential_id else channel.bot_token_env
        return channel.kind, reference, channel.chat_id, channel.message_thread_id
    reference = channel.url_credential.env_name if channel.url_credential_id else channel.url_env
    return channel.kind, reference


def unfinished_for(channels):
    return Delivery.objects.filter(channel__in=channels, status__in=(Delivery.Status.PENDING, Delivery.Status.RETRY))


def validate_channel_target_change(existing, new):
    if channel_target(existing) != channel_target(new) and unfinished_for([existing.pk]).exists():
        raise ValidationError("通道有待投递或重试记录，处理完成后才能修改通知类型或目标。")


@transaction.atomic
def save_channel_configuration(channel):
    if channel.pk is not None:
        existing = WebhookChannel.objects.get(pk=channel.pk)
        validate_channel_target_change(existing, channel)
        channel.target_revision = existing.target_revision + int(channel_target(existing) != channel_target(channel))
    channel.save()


def tasks_using_reference(ref_id):
    return MonitorTask.objects.filter(
        Q(token_credential_id=ref_id) | Q(git_username_credential_id=ref_id) | Q(ssh_key_credential_id=ref_id)
    )


def targets_using_reference(ref_id):
    return WebhookChannel.objects.filter(
        Q(kind=WebhookChannel.Kind.TELEGRAM, bot_token_credential_id=ref_id)
        | Q(kind__in=(WebhookChannel.Kind.WEBHOOK, WebhookChannel.Kind.LARK), url_credential_id=ref_id)
    )


def validate_credential_change(existing, new):
    if existing.kind != new.kind and (
        tasks_using_reference(existing.pk).exists()
        or WebhookChannel.objects.filter(
            Q(url_credential=existing) | Q(bot_token_credential=existing) | Q(signing_credential=existing)
        ).exists()
    ):
        raise ValidationError("先解除该凭据的绑定，再修改用途。")
    if existing.env_name != new.env_name and unfinished_for(targets_using_reference(existing.pk)).exists():
        raise ValidationError("引用此目标凭据的通道有待投递或重试记录，处理完成后才能修改环境变量名。")


@transaction.atomic
def save_credential_configuration(reference):
    if reference.pk is not None:
        existing = CredentialReference.objects.get(pk=reference.pk)
        validate_credential_change(existing, reference)
        if existing.env_name != reference.env_name:
            targets_using_reference(reference.pk).update(target_revision=F("target_revision") + 1)
            tasks = tasks_using_reference(reference.pk)
            Detection.objects.filter(task__in=tasks).update(revision=F("revision") + 1)
            tasks.update(
                schedule_revision=F("schedule_revision") + 1, next_check_at=timezone.now(),
                connection_status=MonitorTask.ConnectionStatus.UNTESTED, connection_error="",
                connection_checked_at=None, connection_preview={},
            )
    reference.save()
