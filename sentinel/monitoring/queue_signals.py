from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from .models import Delivery, MonitorTask, QueueRecord


@receiver(pre_delete, sender=MonitorTask)
@receiver(pre_delete, sender=Delivery)
def cancel_queue_records_for_deleted_target(sender, instance, using, **kwargs):
    if sender is MonitorTask:
        target = {"task_id": instance.pk, "kind__in": (QueueRecord.Kind.CHECK, QueueRecord.Kind.CONNECTION_TEST)}
        reason = "任务已删除。"
    else:
        target = {"delivery_id": instance.pk}
        reason = "投递记录已删除。"
    status = QueueRecord.Status
    QueueRecord.objects.using(using).filter(
        status__in=(status.PENDING, status.RUNNING, status.RETRY), **target,
    ).update(status=status.CANCELED, finished_at=timezone.now(), available_at=None, error=reason)
