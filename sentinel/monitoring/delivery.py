import logging
from datetime import timedelta
from uuid import uuid4

import httpx
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from .models import Delivery, DeliveryCooldown, UpdateEvent, WebhookChannel
from .notifiers import Outcome, post_notification, resolve_target
from .source_errors import SourceError

logger = logging.getLogger(__name__)

RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15))
ACTIVE_STATUSES = (Delivery.Status.PENDING, Delivery.Status.RETRY)


def enqueue_test(channel_id: int) -> Delivery | None:
    with transaction.atomic():
        channel = WebhookChannel.objects.filter(pk=channel_id).only("enabled", "target_revision").first()
        if channel is None:
            return None
        now = timezone.now()
        return Delivery.objects.create(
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


def retry_failed(delivery_ids) -> int:
    now = timezone.now()
    return Delivery.objects.filter(
        Q(channel__enabled=True) | Q(allow_disabled=True),
        pk__in=delivery_ids,
        status=Delivery.Status.FAILED,
        channel__target_revision=F("target_revision"),
    ).update(
        status=Delivery.Status.PENDING,
        next_attempt_at=now,
        cycle_attempts=0,
        manual_retries=F("manual_retries") + 1,
        last_manual_retry_at=now,
        updated_at=now,
    )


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
            "event__detection",
        ).filter(pk=delivery_id).first()
        if delivery is not None and _deliver(client, delivery):
            processed += 1
    return processed


def _deliver(client: httpx.Client, delivery: Delivery) -> bool:
    pending = Delivery.objects.filter(pk=delivery.pk, status__in=ACTIVE_STATUSES)
    if delivery.target_revision != delivery.channel.target_revision:
        pending.update(
            status=Delivery.Status.CANCELED, next_attempt_at=None, updated_at=timezone.now(),
            last_error="configuration: 通知目标已修改，取消旧投递。",
        )
        return False

    try:
        target = resolve_target(delivery.channel)
    except SourceError as error:
        _record_outcome(delivery, Outcome(None, f"{error.category}: {error}"))
        return True

    now = timezone.now()
    cooldown = DeliveryCooldown.objects.filter(key=target.cooldown_key, next_allowed_at__gt=now).first()
    if cooldown:
        pending.update(next_attempt_at=cooldown.next_allowed_at, updated_at=now)
        return False

    payload = delivery.payload
    if delivery.manual_retries and delivery.event and delivery.event.event_type == UpdateEvent.Type.SOURCE_FAILED:
        payload = {
            **payload,
            "delivery_context": {
                "historical_replay": True,
                "incident_active": delivery.event.detection.incident_id == delivery.event.incident_id,
            },
        }
    result = post_notification(client, target, payload, now)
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
        stored = Delivery.objects.filter(pk=delivery.pk, status__in=ACTIVE_STATUSES).update(
            status=status,
            attempts=F("attempts") + 1,
            cycle_attempts=cycle_attempts,
            next_attempt_at=next_attempt_at,
            last_error=error,
            response_status=result.status_code,
            updated_at=now,
        )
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
