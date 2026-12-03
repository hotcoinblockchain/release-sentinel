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
from .github_rate_limits import github_rate_deferral, github_rate_deferrals
from .history_retention import cleanup_history
from .models import GitLabThrottle, MonitorTask, WorkerHeartbeat
from .task_queue import CHECK, CONNECTION_TEST, defer_rate_limited_task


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


def _eligible_tasks(now, queryset=None):
    instances = GitLabThrottle.objects.filter(next_allowed_at__gt=now).values("instance")
    if queryset is None:
        queryset = MonitorTask.objects.all()
    return queryset.filter(deleted_at__isnull=True).exclude(
        source=MonitorTask.Source.GITLAB, gitlab_api_url__in=instances,
    )


def unthrottled_tasks(now, queryset=None):
    tasks = _eligible_tasks(now, queryset)
    github = tasks.filter(source=MonitorTask.Source.GITHUB).select_related("token_credential", "proxy")
    return tasks.exclude(pk__in=github_rate_deferrals(github, now))


def _record_rate_deferral(task, error):
    if task.enabled and task.check_requested_at is not None:
        defer_rate_limited_task(task, CHECK, task.request_revision, error)
    if task.connection_requested_at is not None:
        defer_rate_limited_task(task, CONNECTION_TEST, task.connection_request_revision, error)


def _available_task(task_id):
    task = _eligible_tasks(timezone.now()).select_related("token_credential", "proxy").filter(pk=task_id).first()
    if task is not None and task.source == MonitorTask.Source.GITHUB:
        if error := github_rate_deferral(task):
            _record_rate_deferral(task, error)
            return None
    return task


def run_cycle(collector, webhook: httpx.Client) -> None:
    now = timezone.now()
    WorkerHeartbeat.objects.update_or_create(pk=1, defaults={"last_seen_at": now})
    monitoring_due = Q(enabled=True) & (Q(next_check_at__lte=now) | Q(check_requested_at__isnull=False))
    candidates = list(
        _eligible_tasks(now)
        .filter(Q(connection_requested_at__isnull=False) | monitoring_due)
        .order_by(
            F("connection_requested_at").asc(nulls_last=True), F("check_requested_at").asc(nulls_last=True),
            "next_check_at", "pk",
        )
        .select_related("token_credential", "proxy")
    )
    deferrals = github_rate_deferrals(candidates, now)
    for candidate in candidates:
        if error := deferrals.get(candidate.pk):
            _record_rate_deferral(candidate, error)

    processed = 0
    for candidate in candidates:
        if processed >= settings.WORKER_BATCH_SIZE:
            break
        if candidate.pk in deferrals or (task := _available_task(candidate.pk)) is None:
            continue
        connection_requested = task.connection_requested_at is not None
        if connection_requested:
            check_connection(task.pk, collector)
            task = _available_task(task.pk)
        check_due = task is not None and task.enabled and (
            task.check_requested_at is not None or task.next_check_at <= timezone.now()
        )
        if check_due:
            check_task(task.pk, collector)
            WorkerHeartbeat.objects.filter(pk=1).update(last_check_at=timezone.now())
        if connection_requested or check_due:
            processed += 1

    process_due(webhook, settings.DELIVERY_BATCH_SIZE)
    cleanup_history()
    WorkerHeartbeat.objects.filter(pk=1).update(last_seen_at=timezone.now())
