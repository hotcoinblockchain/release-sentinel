from contextlib import contextmanager
from uuid import uuid4

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import MonitorTask, QueueRecord


CHECK = QueueRecord.Kind.CHECK
CONNECTION_TEST = QueueRecord.Kind.CONNECTION_TEST
PENDING, RUNNING = QueueRecord.Status.PENDING, QueueRecord.Status.RUNNING
PAUSED = "任务已暂停，恢复后执行。"


def active_task_queue(**filters):
    return QueueRecord.objects.filter(status__in=(PENDING, RUNNING), **filters)


@transaction.atomic
def enqueue_tasks(queryset, kind, requested_field, revision_field, *, batch_id=None):
    rows = list(queryset.select_for_update().values_list("pk", "name", revision_field))
    if not rows:
        return 0
    now = timezone.now()
    batch_id = batch_id or uuid4()
    ids = [task_id for task_id, _, _ in rows]
    MonitorTask.objects.filter(pk__in=ids).update(**{
        requested_field: now, revision_field: F(revision_field) + 1,
    })
    active_task_queue(task_id__in=ids, kind=kind).update(
        status=QueueRecord.Status.CANCELED, finished_at=now, available_at=None, error="已被同一任务的新请求替代。",
    )
    QueueRecord.objects.bulk_create([
        QueueRecord(
            task_id=task_id, object_name=name, kind=kind, revision=revision + 1,
            batch_id=batch_id, queued_at=now,
        )
        for task_id, name, revision in rows
    ])
    return len(rows)


def defer_task_queue(records, reason, *, available_at=None):
    state = {"status": PENDING, "started_at": None, "result": reason, "error": "", "available_at": available_at}
    records.exclude(**state).update(**state)


def defer_rate_limited_task(task, kind, revision, error):
    records = active_task_queue(task_id=task.pk, kind=kind, revision=revision)
    defer_task_queue(records, str(error), available_at=error.retry_at)


def sync_paused_check(task):
    if task.check_requested_at is not None:
        defer_task_queue(active_task_queue(
            task_id=task.pk, kind=CHECK, revision=task.request_revision,
        ), "" if task.enabled else PAUSED)


def start_task_queue(task, kind, revision):
    records = active_task_queue(task_id=task.pk, kind=kind, revision=revision)
    record_id = records.values_list("pk", flat=True).first()
    if record_id is not None:
        records.update(status=RUNNING, started_at=timezone.now(), available_at=None, result="", error="")
    return record_id


def finish_task_queue(record_id, status, *, result="", errors=()):
    if record_id is not None:
        active_task_queue(pk=record_id).update(
            status=status, finished_at=timezone.now(), available_at=None, result=result, error="\n".join(errors),
        )


@contextmanager
def tracked_task_attempt(record_id):
    try:
        yield
    except (Exception, KeyboardInterrupt):
        if record_id is not None:
            defer_task_queue(active_task_queue(pk=record_id), "执行中断，等待再次处理。")
        raise
