from rest_framework.serializers import DateTimeField

from sentinel.monitoring.models import QueueRecord


def queue_receipt(record):
    return {
        "queue_record_id": record.pk,
        "revision": record.revision,
        "queued_at": DateTimeField().to_representation(record.queued_at),
    }


def delivery_receipt(batch_id, delivery):
    record = QueueRecord.objects.get(batch_id=batch_id, delivery_id=delivery.pk)
    return {
        "message": "已排队", "batch_id": str(batch_id),
        "delivery_id": delivery.pk, "channel_id": delivery.channel_id,
        **queue_receipt(record),
    }
