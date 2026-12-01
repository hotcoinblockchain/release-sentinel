import fcntl
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
from django.conf import settings
from django.db import connections
from django.db.models import F, Q
from django.utils import timezone

from .checking import check_connection, check_task
from .delivery import process_due
from .github import rate_limit_until
from .history_retention import cleanup_history
from .models import GitLabThrottle, MonitorTask, WorkerHeartbeat


class ExecutorLockError(Exception):
    pass


def executor_lock_path() -> Path:
    database = connections["default"].settings_dict
    if database["ENGINE"] != "django.db.backends.sqlite3":
        raise ExecutorLockError("The executor requires a file-based SQLite database.")
    name = str(database["NAME"])
    if name.startswith("file:"):
        uri = urlsplit(name)
        if uri.netloc not in ("", "localhost") or "memory" in parse_qs(uri.query).get("mode", []):
            raise ExecutorLockError("The executor requires a local SQLite database file.")
        name = unquote(uri.path)
    if not name or name == ":memory:":
        raise ExecutorLockError("The executor requires a file-based SQLite database.")
    path = Path(name).resolve()
    return path.with_name(f"{path.name}.executor.lock")


@contextmanager
def executor_lock():
    path = executor_lock_path()
    try:
        handle = path.open("ab")
    except OSError as error:
        raise ExecutorLockError(f"Cannot open the executor lock at {path}: {error.strerror}") from None
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ExecutorLockError("An executor is already running. Queue the check in Django Admin.") from None
        except OSError as error:
            raise ExecutorLockError(f"Cannot lock {path}: {error.strerror}") from None
        yield


def unthrottled_tasks(now):
    instances = GitLabThrottle.objects.filter(next_allowed_at__gt=now).values("instance")
    tasks = MonitorTask.objects.filter(deleted_at__isnull=True).exclude(
        source=MonitorTask.Source.GITLAB, gitlab_api_url__in=instances,
    )
    retry_at = rate_limit_until()
    if retry_at is not None and retry_at > now:
        tasks = tasks.exclude(source=MonitorTask.Source.GITHUB)
    return tasks


def run_cycle(collector, webhook: httpx.Client, summaries=None) -> None:
    if summaries is not None:
        summaries.tick()
    now = timezone.now()
    WorkerHeartbeat.objects.update_or_create(pk=1, defaults={"last_seen_at": now})
    monitoring_due = Q(enabled=True) & (Q(next_check_at__lte=now) | Q(check_requested_at__isnull=False))
    task_ids = list(
        unthrottled_tasks(now)
        .filter(Q(connection_requested_at__isnull=False) | monitoring_due)
        .order_by(
            F("connection_requested_at").asc(nulls_last=True), F("check_requested_at").asc(nulls_last=True),
            "next_check_at", "pk",
        )
        .values_list("pk", flat=True)[: settings.WORKER_BATCH_SIZE]
    )
    for task_id in task_ids:
        available = unthrottled_tasks(timezone.now()).filter(pk=task_id)
        if available.filter(connection_requested_at__isnull=False).exists():
            check_connection(task_id, collector)
            available = unthrottled_tasks(timezone.now()).filter(pk=task_id)
        if available.filter(monitoring_due).exists():
            check_task(task_id, collector)
            WorkerHeartbeat.objects.filter(pk=1).update(last_check_at=timezone.now())

    if summaries is not None:
        summaries.tick()
    process_due(webhook, settings.DELIVERY_BATCH_SIZE)
    cleanup_history()
    WorkerHeartbeat.objects.filter(pk=1).update(last_seen_at=timezone.now())
