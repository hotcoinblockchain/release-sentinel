import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from sentinel.system_settings.models import LogRetentionSettings

from .models import Delivery, UpdateEvent


logger = logging.getLogger(__name__)
CLEANUP_INTERVAL = timedelta(days=1)
CLEANUP_BATCH_SIZE = 250
TERMINAL_DELIVERIES = (Delivery.Status.SENT, Delivery.Status.FAILED, Delivery.Status.CANCELED)


def cleanup_history() -> None:
    now = timezone.now()
    due = LogRetentionSettings.objects.filter(pk=1, retention_days__isnull=False).filter(
        Q(last_cleanup_at__isnull=True) | Q(last_cleanup_at__lte=now - CLEANUP_INTERVAL),
    )
    if not due.exists():
        return

    with transaction.atomic():
        # Recheck the policy under SQLite's write transaction before deleting a batch.
        policy = due.first()
        if policy is None:
            return
        cutoff = now - timedelta(days=policy.retention_days)

        expired_deliveries = Delivery.objects.filter(status__in=TERMINAL_DELIVERIES, updated_at__lt=cutoff).exclude(
            event__incident_id__isnull=False,
            event__detection__incident_id__isnull=False,
            event__incident_id=F("event__detection__incident_id"),
        )
        delivery_ids = list(
            expired_deliveries.order_by("updated_at", "pk").values_list("pk", flat=True)[:CLEANUP_BATCH_SIZE + 1],
        )
        deleted_deliveries, _ = Delivery.objects.filter(pk__in=delivery_ids[:CLEANUP_BATCH_SIZE]).delete()

        delivery_exists = Delivery.objects.filter(event_id=OuterRef("pk"))
        expired_events = UpdateEvent.objects.filter(discovered_at__lt=cutoff).exclude(
            incident_id__isnull=False,
            detection__incident_id__isnull=False,
            incident_id=F("detection__incident_id"),
        ).filter(~Exists(delivery_exists))
        event_ids = list(
            expired_events.order_by("discovered_at", "pk").values_list("pk", flat=True)[:CLEANUP_BATCH_SIZE + 1],
        )
        deleted_events, _ = UpdateEvent.objects.filter(pk__in=event_ids[:CLEANUP_BATCH_SIZE]).delete()

        if len(delivery_ids) <= CLEANUP_BATCH_SIZE and len(event_ids) <= CLEANUP_BATCH_SIZE:
            LogRetentionSettings.objects.filter(pk=policy.pk).update(last_cleanup_at=timezone.now())

    if deleted_deliveries or deleted_events:
        logger.info("History cleanup deleted %s deliveries and %s events", deleted_deliveries, deleted_events)
