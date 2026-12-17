import logging
from datetime import timedelta
from uuid import uuid4

import httpx
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Delivery, DeliveryCooldown, QueueRecord, ReleaseSummary, UpdateEvent, WebhookChannel
from .notifiers import Outcome, post_notification, resolve_target
from .source_errors import SourceError

logger = logging.getLogger(__name__)

RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15))
ACTIVE_STATUSES = (Delivery.Status.PENDING, Delivery.Status.RETRY)
DELIVERY_QUEUE_KINDS = (QueueRecord.Kind.TEST_NOTIFICATION, QueueRecord.Kind.RETRY_DELIVERY)
ACTIVE_QUEUE_STATUSES = (QueueRecord.Status.PENDING, QueueRecord.Status.RUNNING, QueueRecord.Status.RETRY)


def enqueue_test(channel_id: int, *, batch_id=None) -> Delivery | None:
    with transaction.atomic():
        channel = WebhookChannel.objects.filter(pk=channel_id).only("name", "enabled", "target_revision").first()
        if channel is None:
            return None
        now = timezone.now()
        delivery = Delivery.objects.create(
            channel=channel,
            target_revision=channel.target_revision,
            allow_disabled=not channel.enabled,
            next_attempt_at=now,
            payload={
                "event_id": f"test-{uuid4()}",
                "task_name": None,
                "repository": None,
                "detection_type": None,
                "event_type": "test",
                "old_value": None,
                "new_value": None,
                "details_url": None,
                "details": {"message": "Release Sentinel webhook test"},
                "discovered_at": now.isoformat(),
                "upstream_at": None,
            },
        )
        QueueRecord.objects.create(
            batch_id=batch_id or uuid4(), kind=QueueRecord.Kind.TEST_NOTIFICATION,
            delivery=delivery, revision=delivery.manual_retries, object_name=channel.name, queued_at=now,
        )
        return delivery


@transaction.atomic
def retry_failed(delivery_ids, *, batch_id=None) -> int:
    now = timezone.now()
    # Snapshot eligible cycles and create their queue records in the same writer transaction.
    candidates = Delivery.objects.filter(
        Q(channel__enabled=True) | Q(allow_disabled=True),
        pk__in=delivery_ids,
        status=Delivery.Status.FAILED,
        channel__target_revision=F("target_revision"),
        event__detection__task__deleted_at__isnull=True,
    )
    selected = list(candidates.values_list("pk", "manual_retries", "channel__name", "event__detection__task_id"))
    if not selected:
        return 0
    candidates.update(
        status=Delivery.Status.PENDING,
        next_attempt_at=now,
        cycle_attempts=0,
        manual_retries=F("manual_retries") + 1,
        last_manual_retry_at=now,
        updated_at=now,
    )
    batch = batch_id or uuid4()
    QueueRecord.objects.bulk_create([
        QueueRecord(
            batch_id=batch, kind=QueueRecord.Kind.RETRY_DELIVERY, delivery_id=delivery_id,
            task_id=task_id, revision=revision + 1, object_name=f"{channel_name} · #{delivery_id}", queued_at=now,
        )
        for delivery_id, revision, channel_name, task_id in selected
    ])
    return len(selected)


@transaction.atomic
def cancel_deliveries(deliveries, error):
    now = timezone.now()
    QueueRecord.objects.filter(
        delivery__in=deliveries, revision=F("delivery__manual_retries"),
        kind__in=DELIVERY_QUEUE_KINDS, status__in=ACTIVE_QUEUE_STATUSES,
    ).update(status=QueueRecord.Status.CANCELED, finished_at=now, result="", error=error)
    deliveries.update(status=Delivery.Status.CANCELED, next_attempt_at=None, updated_at=now, last_error=error)


def _active_delivery(delivery):
    return Delivery.objects.filter(
        pk=delivery.pk, status__in=ACTIVE_STATUSES, manual_retries=delivery.manual_retries,
        cycle_attempts=delivery.cycle_attempts,
        event__detection__task__deleted_at__isnull=True,
    )


def _active_queue_records(delivery):
    return QueueRecord.objects.filter(
        delivery_id=delivery.pk, revision=delivery.manual_retries,
        kind__in=DELIVERY_QUEUE_KINDS, status__in=ACTIVE_QUEUE_STATUSES,
    )


def _track_explicit_delivery(delivery):
    return delivery.event_id is None or delivery.manual_retries > 0


@transaction.atomic
def _start_queue_attempt(delivery):
    if not _active_delivery(delivery).exists():
        return False
    if _track_explicit_delivery(delivery):
        _active_queue_records(delivery).update(
            status=QueueRecord.Status.RUNNING, started_at=Coalesce("started_at", timezone.now()), result="", error="",
        )
    return True


def process_due(client: httpx.Client, limit: int) -> int:
    unresolved_fault = Delivery.objects.filter(
        channel_id=OuterRef("channel_id"),
        event__incident_id=OuterRef("event__incident_id"),
        event__event_type=UpdateEvent.Type.SOURCE_FAILED,
        status__in=ACTIVE_STATUSES,
        manual_retries=0,
    )
    due = Delivery.objects.filter(
        Q(channel__enabled=True) | Q(allow_disabled=True),
        status__in=ACTIVE_STATUSES,
        next_attempt_at__lte=timezone.now(),
        event__detection__task__deleted_at__isnull=True,
    ).exclude(
        event__release_summary__status__in=(ReleaseSummary.Status.PENDING, ReleaseSummary.Status.RUNNING),
    ).annotate(
        unresolved_fault=Exists(unresolved_fault),
    ).exclude(
        event__event_type=UpdateEvent.Type.SOURCE_RECOVERED,
        unresolved_fault=True,
    )
    delivery_ids = list(due.order_by("next_attempt_at", "pk").values_list("pk", flat=True)[:limit])
    processed = 0
    for delivery_id in delivery_ids:
        delivery = due.select_related(
            "channel__url_credential", "channel__signing_credential", "channel__bot_token_credential",
            "channel__proxy",
            "event__detection",
            "event__release_summary",
        ).defer("event__release_summary__input_body", "event__release_summary__text").filter(pk=delivery_id).first()
        if delivery is not None and _deliver(client, delivery):
            processed += 1
    return processed


def _deliver(client: httpx.Client, delivery: Delivery) -> bool:
    pending = _active_delivery(delivery)
    if delivery.target_revision != delivery.channel.target_revision:
        cancel_deliveries(pending, "configuration: 通知目标已修改，取消旧投递。")
        return False

    try:
        target = resolve_target(delivery.channel)
    except SourceError as error:
        if not _start_queue_attempt(delivery):
            return False
        _record_outcome(delivery, Outcome(None, f"{error.category}: {error}"))
        return True

    now = timezone.now()
    cooldown = DeliveryCooldown.objects.filter(key=target.cooldown_key, next_allowed_at__gt=now).first()
    if cooldown:
        with transaction.atomic():
            if pending.update(next_attempt_at=cooldown.next_allowed_at, updated_at=now) and _track_explicit_delivery(delivery):
                status = QueueRecord.Status.RETRY if delivery.status == Delivery.Status.RETRY else QueueRecord.Status.PENDING
                _active_queue_records(delivery).update(status=status, result="通道限流，等待下次投递。")
        return False

    payload = delivery.payload
    if target.kind == WebhookChannel.Kind.LARK and delivery.event_id and "release_summary" not in payload:
        summary = getattr(delivery.event, "release_summary", None)
        if summary and summary.status in (
            ReleaseSummary.Status.FAILED, ReleaseSummary.Status.SKIPPED, ReleaseSummary.Status.CANCELED,
        ):
            payload = {**payload, "release_summary": {
                "status": summary.status, "category": summary.error.partition(":")[0],
            }}
    if delivery.manual_retries and delivery.event and delivery.event.event_type == UpdateEvent.Type.SOURCE_FAILED:
        payload = {
            **payload,
            "delivery_context": {
                "historical_replay": True,
                "incident_active": delivery.event.detection.incident_id == delivery.event.incident_id,
            },
        }
    if not _start_queue_attempt(delivery):
        return False
    result = post_notification(client, target, payload, now, delivery_id=delivery.pk)
    _record_outcome(delivery, result, target.cooldown_key)
    return True


def _record_outcome(delivery, result, cooldown_key=None):
    now = timezone.now()
    cycle_attempts = delivery.cycle_attempts + 1
    delay = RETRY_DELAYS[min(cycle_attempts, len(RETRY_DELAYS)) - 1]
    error = result.error
    server_retry = result.retry_at(now) if result.temporary else None
    next_attempt_at = None
    if not error:
        status = Delivery.Status.SENT
    elif result.temporary and cycle_attempts <= len(RETRY_DELAYS):
        status = Delivery.Status.RETRY
        next_attempt_at = max(now + delay, server_retry or now)
    else:
        status = Delivery.Status.FAILED

    with transaction.atomic():
        if cooldown_key and (result.rate_limited or server_retry):
            cool_until = max(now + delay, server_retry or now) if result.rate_limited else server_retry
            DeliveryCooldown.objects.update_or_create(key=cooldown_key, defaults={"next_allowed_at": cool_until})
        stored = _active_delivery(delivery).update(
            status=status,
            attempts=F("attempts") + 1,
            cycle_attempts=cycle_attempts,
            next_attempt_at=next_attempt_at,
            last_error=error,
            response_status=result.status_code,
            upstream_request_id=result.upstream_request_id,
            upstream_code=result.upstream_code,
            updated_at=now,
        )
        if stored and _track_explicit_delivery(delivery):
            _record_queue_outcome(delivery, status, result, cycle_attempts, now)
    if not stored:
        logger.info("Notification delivery=%s result arrived after cancellation", delivery.pk)
        return
    log = logger.warning if error else logger.info
    log(
        "Notification delivery=%s channel=%s event=%s attempt=%s status=%s %s",
        delivery.pk,
        delivery.channel_id,
        delivery.event_id,
        delivery.attempts + 1,
        status,
        error,
    )


def _record_queue_outcome(delivery, status, outcome, attempts, now):
    http_status = f"（HTTP {outcome.status_code}）" if outcome.status_code is not None else ""
    if status == Delivery.Status.SENT:
        accepted = delivery.channel.kind in (WebhookChannel.Kind.DINGTALK, WebhookChannel.Kind.BARK)
        detail = "接口已接受" if accepted else "已送达"
        queue_status, result = QueueRecord.Status.SUCCEEDED, f"{detail}{http_status}"
    elif status == Delivery.Status.RETRY:
        queue_status, result = QueueRecord.Status.RETRY, f"第 {attempts} 次尝试失败{http_status}，等待重试。"
    else:
        queue_status, result = QueueRecord.Status.FAILED, f"第 {attempts} 次尝试失败{http_status}。"
    _active_queue_records(delivery).update(
        status=queue_status, result=result, error=outcome.error,
        finished_at=None if queue_status == QueueRecord.Status.RETRY else now,
    )
