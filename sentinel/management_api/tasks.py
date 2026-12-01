from collections import Counter
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.http import Http404
from django.urls import path
from django.views.decorators.debug import sensitive_variables
from rest_framework import serializers
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from sentinel.monitoring.configuration import (
    delete_monitor_task,
    queue_checks,
    queue_connection_tests,
    save_task_configuration,
    set_tasks_enabled,
)
from sentinel.monitoring.models import MonitorTask, QueueRecord
from sentinel.system_settings.models import LLMProvider

from .common import APIBase, QueryIDField, batch_limit, require_permissions
from .queue_receipts import queue_receipt
from .task_payloads import check_keys, describe_task, effective_task, object_value, parse_identity, prepare_task


VIEW = "monitoring.view_monitortask"
ADD = "monitoring.add_monitortask"
CHANGE = "monitoring.change_monitortask"
DELETE = "monitoring.delete_monitortask"
OPERATE = "monitoring.operate_monitortask"
TASK_ACTIONS = ("enable", "pause", "check", "test-connection")
TASK_RESULTS = ("created", "updated", "unchanged", "failed")


class Conflict(APIException):
    status_code = 409
    default_code = "conflict"


def task_queryset():
    return MonitorTask.objects.select_related(
        "proxy", "token_credential", "git_username_credential", "ssh_key_credential", "release_summary_provider",
    ).prefetch_related("channels", "detections")


def active_tasks():
    return task_queryset().filter(deleted_at__isnull=True)


def bounded_array(value, name):
    limit = batch_limit()
    if not isinstance(value, list) or not 1 <= len(value) <= limit:
        raise ValidationError({name: [f"必须为包含 1 至 {limit} 项的数组。"]})
    return value


def explicit_ids(payload):
    ids = bounded_array(payload.get("ids"), "ids")
    if any(type(pk) is not int or not 0 < pk < 2**63 for pk in ids):
        raise ValidationError({"ids": ["任务 ID 必须是有效的正整数。"]})
    if len(ids) != len(set(ids)):
        raise ValidationError({"ids": ["任务 ID 不可重复。"]})
    return ids


def parse_query_ids(query):
    if len(query.getlist("ids")) != 1:
        raise ValidationError({"ids": ["此过滤字段只能指定一次。"]})
    limit = batch_limit()
    members = query["ids"].split(",", maxsplit=limit)
    if len(members) > limit:
        raise ValidationError({"ids": [f"最多接受 {limit} 个以逗号分隔的任务 ID。"]})
    field = QueryIDField()
    try:
        return {field.run_validation(member) for member in members}
    except ValidationError as error:
        raise ValidationError({"ids": error.detail}) from None


def validate_path_id(pk):
    if not 0 < pk < 2**63:
        raise Http404


@sensitive_variables()
def save_prepared_task(request, payload, original, identity, *, dry_run=False):
    task, rules, channels = prepare_task(payload, original, identity)
    was_enabled = original.enabled if original is not None else False
    if was_enabled != task.enabled:
        require_permissions(request, OPERATE)
    if original is None:
        outcome = "created"
    elif effective_task(
        original, {item.kind: item.rules for item in original.detections.all() if item.enabled}, original.channels.all(),
    ) == effective_task(task, rules, channels):
        return original, "unchanged"
    else:
        outcome = "updated"
    if not dry_run:
        save_task_configuration(task, rules)
        task.channels.set(channels)
    return task, outcome


def check_write_conflict(original, *, create_only):
    if original is not None and (create_only or original.deleted_at is not None):
        reason = "该标识已被删除任务保留。" if original.deleted_at is not None else "该标识已存在，请使用批量 upsert 更新。"
        raise Conflict({"config_id": [reason]})


@sensitive_variables()
def apply_by_identity(request, payload, identity, *, create_only=False, dry_run=False):
    with transaction.atomic():
        original = task_queryset().select_for_update().filter(config_id=identity).first()
        require_permissions(request, ADD if original is None or create_only else CHANGE)
        check_write_conflict(original, create_only=create_only)
        return save_prepared_task(request, payload, original, identity, dry_run=dry_run)


class TaskList(APIBase):
    def get(self, request):
        require_permissions(request, VIEW)
        query = request.query_params
        check_keys(query, ("name", "source", "enabled", "config_id", "ids", "page", "page_size",
                           "release_summary_enabled", "release_summary_provider"))
        items = active_tasks()
        if "ids" in query:
            items = items.filter(pk__in=parse_query_ids(query))
        if "name" in query:
            items = items.filter(name__icontains=query["name"])
        if "source" in query:
            if query["source"] not in MonitorTask.Source.values:
                raise ValidationError({"source": ["数据源不受支持。"]})
            items = items.filter(source=query["source"])
        if "enabled" in query:
            if query["enabled"] not in ("true", "false"):
                raise ValidationError({"enabled": ["使用 true 或 false。"]})
            items = items.filter(enabled=query["enabled"] == "true")
        if "config_id" in query:
            items = items.filter(config_id=parse_identity(query["config_id"]))
        if "release_summary_enabled" in query:
            key = "release_summary_enabled"
            if len(query.getlist(key)) != 1 or query[key] not in ("true", "false"):
                raise ValidationError({key: ["请指定一次 true 或 false。"]})
            items = items.filter(release_summary_enabled=query[key] == "true")
        if "release_summary_provider" in query:
            key = "release_summary_provider"
            if len(query.getlist(key)) != 1:
                raise ValidationError({key: ["此过滤字段只能指定一次。"]})
            alias_field = LLMProvider._meta.get_field("alias")
            field = serializers.SlugField(max_length=alias_field.max_length, allow_unicode=alias_field.allow_unicode)
            try:
                alias = field.run_validation(query[key])
            except ValidationError as error:
                raise ValidationError({key: error.detail}) from None
            items = items.filter(release_summary_provider__alias=alias)
        page = self.paginate_queryset(items)
        return self.get_paginated_response([describe_task(task) for task in page])

    @sensitive_variables()
    def post(self, request):
        require_permissions(request, ADD)
        payload = object_value(request.data)
        identity = parse_identity(payload["config_id"]) if "config_id" in payload else uuid4()
        try:
            with transaction.atomic():
                task, _ = apply_by_identity(request, payload, identity, create_only=True)
                body = describe_task(active_tasks().get(pk=task.pk))
        except IntegrityError:
            raise Conflict({"config_id": ["配置写入冲突，请核对标识及关联资源。"]}) from None
        return Response(body, status=201)


class TaskDetail(APIBase):
    def get(self, request, pk):
        require_permissions(request, VIEW)
        validate_path_id(pk)
        task = active_tasks().filter(pk=pk).first()
        if task is None:
            raise Http404
        return Response(describe_task(task))

    @sensitive_variables()
    def patch(self, request, pk):
        require_permissions(request, CHANGE)
        validate_path_id(pk)
        try:
            with transaction.atomic():
                task = active_tasks().select_for_update().filter(pk=pk).first()
                if task is None:
                    raise Http404
                _, result = save_prepared_task(request, request.data, task, task.config_id)
                body = describe_task(task if result == "unchanged" else active_tasks().get(pk=pk))
        except IntegrityError:
            raise Conflict({"non_field_errors": ["配置写入冲突，请核对关联资源。"]}) from None
        return Response({**body, "result": result})

    def delete(self, request, pk):
        require_permissions(request, DELETE)
        validate_path_id(pk)
        if delete_monitor_task(pk) == "not_found":
            raise Http404
        return Response(status=204)


def bulk_identities(rows):
    identities = []
    seen = set()
    errors = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            errors[f"items.{index}"] = ["必须为 JSON 对象。"]
            continue
        try:
            identity = parse_identity(row.get("config_id"))
        except ValidationError as error:
            errors[f"items.{index}.config_id"] = error.detail["config_id"]
            continue
        if identity in seen:
            errors[f"items.{index}.config_id"] = ["同一批次不可重复使用 config_id。"]
        seen.add(identity)
        identities.append(identity)
    if errors:
        raise ValidationError(errors)
    return identities


class BulkUpsert(APIBase):
    @sensitive_variables()
    def post(self, request):
        if not any(request.user.has_perm(permission) for permission in (ADD, CHANGE)):
            raise PermissionDenied("当前用户无权新增或修改任务。")
        payload = object_value(request.data)
        check_keys(payload, ("items", "dry_run"))
        dry_run = payload.get("dry_run", False)
        if type(dry_run) is not bool:
            raise ValidationError({"dry_run": ["必须为布尔值。"]})
        rows = bounded_array(payload.get("items"), "items")
        identities = bulk_identities(rows)
        results = [
            self.process_item(request, index, row, identity, dry_run=dry_run)
            for index, (row, identity) in enumerate(zip(rows, identities))
        ]
        counts = Counter(row["result"] for row in results)
        return Response({"dry_run": dry_run, "summary": {outcome: counts[outcome] for outcome in TASK_RESULTS}, "items": results})

    @sensitive_variables()
    def process_item(self, request, index, payload, identity, *, dry_run):
        result = {"index": index, "config_id": str(identity), "id": None, "result": "failed", "errors": {}}
        try:
            task, outcome = apply_by_identity(request, payload, identity, dry_run=dry_run)
        except (Conflict, ValidationError, PermissionDenied) as error:
            result["errors"] = error.detail if isinstance(error.detail, dict) else {"non_field_errors": [error.detail]}
            result["status_code"] = error.status_code
        except IntegrityError:
            result["errors"] = {"config_id": ["配置写入冲突，请核对标识及关联资源。"]}
            result["status_code"] = 409
        else:
            result.update(id=task.pk, result=outcome)
        return result


class BulkDelete(APIBase):
    def post(self, request):
        require_permissions(request, DELETE)
        payload = object_value(request.data)
        check_keys(payload, ("ids",))
        results = []
        for index, pk in enumerate(explicit_ids(payload)):
            outcome = delete_monitor_task(pk)
            entry = {"index": index, "id": pk, "result": outcome, "errors": {}}
            if outcome == "not_found":
                entry.update(result="failed", status_code=404, errors={"id": ["任务不存在。"]})
            results.append(entry)
        counts = Counter(row["result"] for row in results)
        return Response({"summary": {key: counts[key] for key in ("deleted", "unchanged", "failed")}, "items": results})


@transaction.atomic
def operate_tasks(ids, action):
    states = dict(MonitorTask.objects.select_for_update().filter(
        pk__in=ids, deleted_at__isnull=True,
    ).values_list("pk", "enabled"))
    selected = []
    results = []
    for index, pk in enumerate(ids):
        if pk not in states:
            outcome, errors, code = "failed", {"id": ["任务不存在。"]}, 404
        elif action == "check" and not states[pk]:
            outcome, errors, code = "failed", {"enabled": ["暂停任务无法排队检查。"]}, 409
        else:
            selected.append(pk)
            outcome, errors, code = "queued", {}, None
            if action in ("enable", "pause"):
                outcome = "unchanged" if states[pk] == (action == "enable") else "updated"
        entry = {"index": index, "id": pk, "result": outcome, "errors": errors}
        if code is not None:
            entry["status_code"] = code
        results.append(entry)

    if action in ("enable", "pause"):
        changed = set_tasks_enabled(selected, action == "enable")
        return {"action": action, "updated": changed, "items": results}, 200
    batch_id = uuid4()
    callback = queue_checks if action == "check" else queue_connection_tests
    callback(selected, batch_id=batch_id)
    records = {record.task_id: record for record in QueueRecord.objects.filter(batch_id=batch_id)}
    for entry in results:
        if entry["result"] == "queued":
            record = records.get(entry["id"])
            if record is None:
                entry.update(result="failed", status_code=409, errors={"id": ["任务未成功排队。"]})
            else:
                entry.update(queue_receipt(record))
    queued = len(records)
    return {
        "action": action, "queued": queued, "batch_id": str(batch_id) if queued else None,
        "message": "已排队" if queued else "没有可排队的任务。", "items": results,
    }, 202 if queued else 409


class TaskAction(APIBase):
    def post(self, request, pk, action):
        if action not in TASK_ACTIONS:
            raise Http404
        require_permissions(request, OPERATE)
        validate_path_id(pk)
        check_keys(object_value(request.data), ())
        body, code = operate_tasks([pk], action)
        item = body["items"][0]
        return Response(body, status=item.get("status_code", code))


class BulkAction(APIBase):
    def post(self, request):
        require_permissions(request, OPERATE)
        payload = object_value(request.data)
        check_keys(payload, ("ids", "action"))
        action = payload.get("action")
        if action not in TASK_ACTIONS:
            raise ValidationError({"action": ["必须为 enable、pause、check 或 test-connection。"]})
        body, code = operate_tasks(explicit_ids(payload), action)
        return Response(body, status=code)


urlpatterns = [
    path("tasks/", TaskList.as_view(), name="api-task-list"),
    path("tasks/bulk-upsert/", BulkUpsert.as_view(), name="api-task-bulk-upsert"),
    path("tasks/bulk-delete/", BulkDelete.as_view(), name="api-task-bulk-delete"),
    path("tasks/bulk-action/", BulkAction.as_view(), name="api-task-bulk-action"),
    path("tasks/<int:pk>/", TaskDetail.as_view(), name="api-task-detail"),
    path("tasks/<int:pk>/<str:action>/", TaskAction.as_view(), name="api-task-action"),
]
