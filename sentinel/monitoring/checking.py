import logging
from datetime import timedelta
from fnmatch import fnmatchcase
from functools import partial
from itertools import batched, islice
from urllib.parse import quote
from uuid import uuid4

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .configuration import ALERT_FIELDS, reset_alert, task_status
from .docker_source import newest_docker_version_tag
from .github import github_release_matches, newest_github_release_id
from .http_utils import release_notes_excerpt
from .models import Delivery, Detection, MonitorTask, ObservedObject, QueueRecord, ReleaseSummary, UpdateEvent
from .package_sources import newest_package_version_key
from .release_summaries import prepare_summary, wake_release_summaries
from .source_errors import SourceError
from .sources import task_source
from .task_queue import (
    CHECK, CONNECTION_TEST, PAUSED, active_task_queue, defer_rate_limited_task, defer_task_queue,
    finish_task_queue, start_task_queue, tracked_task_attempt,
)
from .version_selection import newest_comparable_version


logger = logging.getLogger(__name__)


def event(item, now, event_type, new_value="", *, old_value="", details=None, url="", upstream_at=None,
          incident_id=None):
    return UpdateEvent(
        detection=item, task_name=item.task.name, repository=item.task.repository,
        source=item.task.source, kind=item.kind, event_type=event_type, old_value=old_value, new_value=new_value,
        details=details or {}, url=url, discovered_at=now, upstream_at=upstream_at, incident_id=incident_id,
    )


def store_commit(item, result, now, *, notify_initial=False):
    sha = result["sha"]
    branch = item.rules["branch"]
    upstream_at = parse_datetime(result["upstream_at"]) if result["upstream_at"] else None
    details = {"branch": branch, "message": result["message"], "url": result["url"]}
    ObservedObject.objects.update_or_create(
        detection=item, generation=item.generation, key=sha,
        defaults={"value": sha, "details": details, "upstream_at": upstream_at, "last_seen_at": now},
        create_defaults={
            "value": sha, "details": details, "upstream_at": upstream_at,
            "first_seen_at": now, "last_seen_at": now,
        },
    )
    old = item.last_value["sha"] if item.initialized_at is not None else ""
    if not notify_initial and (item.initialized_at is None or old == sha):
        return result, []
    kind = UpdateEvent.Type.INITIAL_OBSERVATION if notify_initial else UpdateEvent.Type.COMMIT_HEAD_CHANGED
    return result, [event(
        item, now, kind, sha, old_value="" if notify_initial else old,
        details={"branch": branch, "message": result["message"]}, url=result["url"], upstream_at=upstream_at,
    )]


def eligible_records(item, result):
    if item.kind == Detection.Kind.RELEASE:
        if item.task.source == MonitorTask.Source.GITLAB:
            for record in result:
                if matches_patterns(record["tag"], item.rules):
                    yield str(record["id"]), record
            return
        for record in result:
            if github_release_matches(record, item.rules):
                yield str(record["id"]), record
    else:
        for record in result:
            name = record["name"]
            if matches_patterns(name, item.rules):
                yield name, record


def matches_patterns(name, rules):
    include, exclude = rules.get("include", ""), rules.get("exclude", "")
    return (not include or fnmatchcase(name, include)) and not (exclude and fnmatchcase(name, exclude))


def release_change(item, now, record, previous, *, capture_summary=False, initial_release_id=None):
    upstream_at = parse_datetime(record["upstream_at"]) if record["upstream_at"] else None
    if item.task.source == MonitorTask.Source.GITLAB:
        phase = "scheduled" if upstream_at > now else "published"
    else:
        phase = "prerelease" if record["prerelease"] else "published"
    seen = list(previous.details["seen_phases"]) if previous else []
    details = {"release_id": record["id"], "title": record["title"], "phase": phase}
    published_before_baseline = (
        item.task.source == MonitorTask.Source.GITHUB
        and previous is None
        and upstream_at is not None
        and item.initialized_at is not None
        and upstream_at < item.initialized_at
    )
    kind = None
    if phase not in seen:
        if initial_release_id == record["id"]:
            kind = UpdateEvent.Type.INITIAL_OBSERVATION
        elif (
            phase != "scheduled" and item.initialized_at is not None
            and "published" not in seen and not published_before_baseline
        ):
            kind = UpdateEvent.Type.RELEASE_PRERELEASED if phase == "prerelease" else UpdateEvent.Type.RELEASE_PUBLISHED
        seen.append(phase)
    change = None
    if kind is not None:
        notes = release_notes_excerpt(record.get("release_notes"))
        event_details = {**details, "release_notes": notes} if notes else details
        if "release_emphasis" in record:
            event_details = {**event_details, "release_emphasis": record["release_emphasis"]}
        change = event(
            item, now, kind, record["tag"], details=event_details, url=record["url"], upstream_at=upstream_at,
        )
        if capture_summary:
            change.summary_input = record.get("_summary_body"), record.get("_summary_body_truncated", False)
    return record["tag"], {**details, "seen_phases": seen, "url": record["url"]}, upstream_at, change


def tag_change(item, now, record, previous, *, initial_tag=None):
    name, sha = record["name"], record["sha"]
    details = {"tag": name}
    if "raw_oid" in record:
        details["raw_oid"] = record["raw_oid"]
    if item.task.source == MonitorTask.Source.GITHUB:
        url = f"https://github.com/{item.task.repository}/tree/{quote(name, safe='')}"
    else:
        url = record.get("url", "")
    upstream_at = parse_datetime(record["upstream_at"]) if record.get("upstream_at") else None
    change = None
    if name == initial_tag:
        change = event(
            item, now, UpdateEvent.Type.INITIAL_OBSERVATION, name,
            details={**details, "sha": sha}, url=url, upstream_at=upstream_at,
        )
    elif item.initialized_at is not None and (previous is None or previous.value != sha):
        kind = UpdateEvent.Type.TAG_TARGET_CHANGED if previous else UpdateEvent.Type.TAG_CREATED
        change = event(
            item, now, kind, sha, old_value=previous.value if previous else "", details=details,
            url=url, upstream_at=upstream_at,
        )
    return sha, details, upstream_at, change


def store_observed(item, records, now, change_record):
    objects = ObservedObject.objects.filter(detection=item, generation=item.generation)
    previous = {}
    for keys in batched(records, 500):
        previous.update((obj.key, obj) for obj in objects.filter(key__in=keys))

    created, updated, unchanged, events = [], [], [], []
    for key, record in records.items():
        obj = previous.get(key)
        value, details, upstream_at, change = change_record(item, now, record, obj)
        if change is not None:
            events.append(change)
        if obj is None:
            created.append(ObservedObject(
                detection=item, generation=item.generation, key=key, value=value, details=details,
                upstream_at=upstream_at, first_seen_at=now, last_seen_at=now,
            ))
        elif (obj.value, obj.details, obj.upstream_at) != (value, details, upstream_at):
            obj.value, obj.details, obj.upstream_at, obj.last_seen_at = value, details, upstream_at, now
            updated.append(obj)
        else:
            unchanged.append(obj.pk)

    ObservedObject.objects.bulk_create(created)
    ObservedObject.objects.bulk_update(updated, ["value", "details", "upstream_at", "last_seen_at"])
    for pks in batched(unchanged, 500):
        objects.filter(pk__in=pks).update(last_seen_at=now)
    return events


def store_list(item, result, now, *, notify_initial=False):
    records = dict(eligible_records(item, result))
    if item.kind == Detection.Kind.RELEASE:
        github = item.task.source == MonitorTask.Source.GITHUB
        initial_id = None
        if notify_initial:
            if github:
                if hasattr(result, "initial_release_id"):
                    initial_id = result.initial_release_id
                else:
                    initial_id = newest_github_release_id(records.values())
            else:
                published = (
                    (parse_datetime(record["upstream_at"]), record["id"]) for record in records.values()
                )
                selected = max((candidate for candidate in published if candidate[0] <= now), default=None)
                initial_id = selected[1] if selected else None
        change_record = partial(
            release_change, capture_summary=item.task.release_summary_enabled, initial_release_id=initial_id,
        )
    else:
        initial_tag = newest_comparable_version(records) if notify_initial else None
        change_record = partial(tag_change, initial_tag=initial_tag)
    events = store_observed(item, records, now, change_record)
    sample_field = "tag" if item.kind == Detection.Kind.RELEASE else "name"
    sample = [record[sample_field] for record in islice(records.values(), 5)]
    return {"count": len(records), "sample": sample}, events


def store_versions(item, result, now, *, notify_initial=False):
    records = {record["version"]: record for record in result["versions"]}
    final_url = result["final_url"]
    discover = result["strategy"] == "all"
    initial_version = newest_comparable_version(records) if notify_initial and discover else None
    item.last_notice = "" if records else "无符合条件版本"
    if not records and not discover:
        return item.last_value, []

    def observe(item, now, record, previous):
        version = record["version"]
        details = {
            "raw_versions": record["raw_versions"], "links": record["links"],
            "source_url": item.task.web_url, "final_url": final_url,
        }
        change = None
        url = next(iter(record["links"]), final_url)
        if notify_initial and (not discover or version == initial_version):
            change = event(item, now, UpdateEvent.Type.INITIAL_OBSERVATION, version, details=details, url=url)
        elif item.initialized_at is not None:
            if discover and previous is None:
                change = event(item, now, UpdateEvent.Type.VERSION_DISCOVERED, version, details=details, url=url)
            old = (item.last_value or {}).get("version")
            if not discover and old != version:
                kind = UpdateEvent.Type.VERSION_CHANGED if old is not None else UpdateEvent.Type.VERSION_DISCOVERED
                change = event(
                    item, now, kind, version, old_value=old or "",
                    details=details, url=url,
                )
        return version, details, None, change

    events = store_observed(item, records, now, observe)
    if discover:
        return {"count": len(records), "sample": list(islice(records, 5)), "final_url": final_url}, events
    return {"version": next(iter(records)), "final_url": final_url}, events


def store_registry_versions(item, result, now, *, notify_initial=False):
    mode = result["mode"]
    collection = mode == "new"
    records = {record["key"] if collection else record["value"]: record for record in result["records"]}
    docker = item.task.source == MonitorTask.Source.DOCKER
    initial_key = None
    if notify_initial and collection:
        if docker:
            initial_key = newest_docker_version_tag(records)
        else:
            initial_key = newest_package_version_key(item.task.source, result)
    tag = item.rules.get("tag", "")

    def observe(item, now, record, previous):
        value, url = record["value"], record["url"]
        upstream_at = parse_datetime(record["upstream_at"]) if record.get("upstream_at") else None
        details = {"mode": mode, "url": url}
        if tag:
            details["tag"] = tag
        change = None
        if notify_initial and (not collection or record["key"] == initial_key):
            change = event(
                item, now, UpdateEvent.Type.INITIAL_OBSERVATION, value, details=details, url=url, upstream_at=upstream_at,
            )
        elif item.initialized_at is not None:
            if collection and previous is None:
                kind = UpdateEvent.Type.TAG_CREATED if docker else UpdateEvent.Type.VERSION_DISCOVERED
                change = event(item, now, kind, value, details=details, url=url, upstream_at=upstream_at)
            elif not collection and (old := item.last_value["current"]) != value:
                kind = UpdateEvent.Type.IMAGE_DIGEST_CHANGED if mode == "digest" else UpdateEvent.Type.DIST_TAG_CHANGED
                change = event(item, now, kind, value, old_value=old, details=details, url=url, upstream_at=upstream_at)
        return value, details, upstream_at, change

    events = store_observed(item, records, now, observe)
    item.last_notice = "" if records else "无符合条件版本"
    if collection:
        return {"count": len(records), "sample": [record["value"] for record in islice(records.values(), 5)]}, events
    return {"current": next(iter(records)), "tag": tag}, events


def alert_event(item, now, event_type):
    return event(
        item, now, event_type, incident_id=item.incident_id,
        details={
            "first_failed_at": item.first_failed_at.isoformat(),
            "consecutive_failures": item.alert_failure_count,
            "error_category": item.error_category,
            "error": item.last_error,
            "initialized": item.initialized_at is not None,
        },
    )


def record_failure(item, now, error):
    item.consecutive_failures += 1
    item.error_category = error.category
    item.last_error = str(error)
    if not item.task.failure_alerts_enabled:
        return []
    item.alert_failure_count += 1
    item.first_failed_at = item.first_failed_at or now
    if item.incident_id is not None or item.alert_failure_count < item.task.failure_threshold:
        return []
    item.incident_id = uuid4()
    return [alert_event(item, now, UpdateEvent.Type.SOURCE_FAILED)]


def notification_payload(update, rules):
    payload = update.webhook_payload()
    if update.source == MonitorTask.Source.GITHUB and update.kind == Detection.Kind.RELEASE and update.event_type in (
        UpdateEvent.Type.RELEASE_PUBLISHED, UpdateEvent.Type.RELEASE_PRERELEASED, UpdateEvent.Type.INITIAL_OBSERVATION,
    ):
        details = dict(payload["details"])
        if not rules.get("notify_release_title", True):
            details.pop("title", None)
        if not rules.get("notify_release_notes", True):
            details.pop("release_notes", None)
        payload["details"] = details
    return payload


def persist_events(item, events):
    if not events:
        return
    UpdateEvent.objects.bulk_create(events)
    summaries = ReleaseSummary.objects.bulk_create([
        prepare_summary(update, item.task.release_summary_provider, *update.summary_input)
        for update in events if hasattr(update, "summary_input")
    ])
    if any(summary.status == ReleaseSummary.Status.PENDING for summary in summaries):
        transaction.on_commit(wake_release_summaries)
    bound = item.task.channels.all()
    channels = list(bound.filter(enabled=True).values_list("pk", "target_revision"))
    deliveries = []
    for update in events:
        payload = notification_payload(update, item.rules)
        targets = channels
        if update.event_type == UpdateEvent.Type.SOURCE_RECOVERED:
            targets = Delivery.objects.filter(
                event__incident_id=update.incident_id,
                event__event_type=UpdateEvent.Type.SOURCE_FAILED,
                channel__in=bound,
                target_revision=F("channel__target_revision"),
            ).values_list("channel_id", "target_revision")
        deliveries.extend(
            Delivery(event=update, channel_id=channel_id, payload=payload, target_revision=revision)
            for channel_id, revision in targets
        )
    Delivery.objects.bulk_create(deliveries)


@transaction.atomic
def save_result(snapshot, result=None, *, error=None):
    item = Detection.objects.select_related("task").filter(
        pk=snapshot.pk, revision=snapshot.revision, enabled=True, task__enabled=True, task__deleted_at__isnull=True,
    ).first()
    if item is None:
        return None

    now = timezone.now()
    item.last_checked_at = now
    fields = ["last_checked_at", "consecutive_failures", "error_category", "last_error", *ALERT_FIELDS]
    if error is not None:
        events = record_failure(item, now, error)
        item.save(update_fields=fields)
        persist_events(item, events)
        return len(events)

    first_check = not item.first_check_completed
    # A switch turned off during a check can still suppress the initial event.
    notify_initial = first_check and snapshot.task.notify_on_first_check and item.task.notify_on_first_check
    has_baseline = True
    if item.task.is_registry_source:
        item.last_value, events = store_registry_versions(item, result, now, notify_initial=notify_initial)
        fields.append("last_notice")
    elif item.kind == Detection.Kind.VERSION:
        item.last_value, events = store_versions(item, result, now, notify_initial=notify_initial)
        has_baseline = first_check or bool(result["versions"]) or result["strategy"] == "all"
        fields.append("last_notice")
    else:
        store = store_commit if item.kind == Detection.Kind.COMMIT else store_list
        item.last_value, events = store(item, result, now, notify_initial=notify_initial)
    if has_baseline:
        item.initialized_at = item.initialized_at or now
    if item.incident_id is not None:
        events.insert(0, alert_event(item, now, UpdateEvent.Type.SOURCE_RECOVERED))
    reset_alert(item)
    item.last_success_at = now
    item.consecutive_failures = 0
    item.error_category = item.last_error = ""
    item.first_check_completed = True
    item.save(update_fields=[*fields, "last_value", "initialized_at", "last_success_at", "first_check_completed"])
    persist_events(item, events)
    return len(events)


@transaction.atomic
def finish_check(snapshot, retry_at, *, executed, record_id, successes, event_count, errors, deferral=None):
    task = MonitorTask.objects.filter(pk=snapshot.pk, deleted_at__isnull=True).first()
    if task is None:
        return
    task.status = task_status(task.enabled, task.detections.all())
    fields = ["status"]
    if task.schedule_revision == snapshot.schedule_revision:
        now = timezone.now()
        if deferral is not None:
            task.next_check_at = deferral.retry_at
        else:
            task.next_check_at = now + timedelta(minutes=task.interval_minutes)
            if retry_at is not None:
                task.next_check_at = max(task.next_check_at, retry_at)
        fields.append("next_check_at")
        if executed:
            task.last_checked_at = now
            fields.append("last_checked_at")
        if deferral is None and task.request_revision == snapshot.request_revision and task.check_requested_at is not None:
            task.check_requested_at = None
            fields.append("check_requested_at")
    task.save(update_fields=fields)
    if record_id is None:
        return
    if task.schedule_revision != snapshot.schedule_revision and task.check_requested_at is not None:
        defer_task_queue(active_task_queue(pk=record_id), "配置已更新，等待按新配置执行。" if task.enabled else PAUSED)
        return
    if deferral is not None:
        defer_rate_limited_task(snapshot, CHECK, snapshot.request_revision, deferral)
        return
    status = QueueRecord.Status
    if not executed and not errors:
        finish_task_queue(record_id, status.CANCELED, errors=("没有可执行的检测项。",))
        return
    finish_task_queue(
        record_id, status.FAILED if errors else status.SUCCEEDED,
        result=f"成功 {successes} 项，失败或跳过 {len(errors)} 项，生成 {event_count} 条事件。",
        errors=errors,
    )


def check_task(task_id, collector):
    with transaction.atomic():
        task = MonitorTask.objects.filter(pk=task_id, enabled=True, deleted_at__isnull=True).first()
        if task is None:
            return
        detections = list(task.detections.filter(enabled=True).order_by("pk"))
        record_id = (
            start_task_queue(task, CHECK, task.request_revision) if task.check_requested_at is not None else None
        )

    retry_at = deferral = None
    executed = False
    successes = event_count = 0
    errors = []
    with tracked_task_attempt(record_id), task_source(
        collector, task, capture_release_summary=task.release_summary_enabled, select_initial_release=True,
    ) as source:
        for item in detections:
            try:
                result = source.scan(task, item)
            except SourceError as error:
                if is_github_rate_deferral(task, error):
                    deferral = error
                    logger.info("task=%s detection=%s result=deferred retry_at=%s", task.pk, item.kind, error.retry_at)
                    break
                if error.retry_at is not None:
                    retry_at = max(retry_at, error.retry_at) if retry_at else error.retry_at
                if error.skipped:
                    errors.append(f"{item.get_kind_display()} [{error.category}] {error}")
                    logger.info("task=%s detection=%s result=skipped category=%s", task.pk, item.kind, error.category)
                else:
                    count = save_result(item, error=error)
                    if count is None:
                        logger.info("task=%s detection=%s result=stale", task.pk, item.kind)
                    else:
                        executed = True
                        event_count += count
                        errors.append(f"{item.get_kind_display()} [{error.category}] {error}")
                        logger.warning("task=%s detection=%s result=failed category=%s", task.pk, item.kind, error.category)
            else:
                count = save_result(item, result)
                if count is None:
                    logger.info("task=%s detection=%s result=stale", task.pk, item.kind)
                else:
                    executed = True
                    successes += 1
                    event_count += count
                    logger.info("task=%s detection=%s result=ok events=%s", task.pk, item.kind, count)

    finish_check(
        task, retry_at, executed=executed, record_id=record_id, successes=successes,
        event_count=event_count, errors=errors, deferral=deferral,
    )


def is_github_rate_deferral(task, error):
    return task.source == MonitorTask.Source.GITHUB and error.category == "rate_limit" and error.retry_at is not None


def connection_preview(result):
    fields = ("request_ok", "final_url", "matches", "valid", "eligible", "merged", "samples", "strategy")
    preview = {field: result[field] for field in fields if field in result}
    versions = result.get("versions", [])
    selected = [
        {
            "version": item["version"],
            "raw_versions": item["raw_versions"][:5],
            "links": item["links"][:5],
        }
        for item in versions[:10]
    ]
    preview["selected"] = selected
    preview["selected_count"] = len(versions)
    preview["truncated"] = (
        len(versions) > len(selected) or result.get("samples_truncated", False)
        or any(len(item["links"]) > 5 or len(item["raw_versions"]) > 5 for item in versions[:10])
    )
    return preview


def registry_preview(task, item, result=None, *, error=None):
    result = result or (error.preview if error and error.preview else {})
    records = result.get("records", [])
    preview = {
        "request_ok": error is None,
        "target": task.repository,
        "mode": result.get("mode", item.rules.get("mode", "new") if item else "new"),
        "network": task.proxy.name if task.proxy_id else "直连",
        "received": result.get("received", 0),
        "eligible": len(records),
        "excluded": result.get("excluded", {}),
        "samples": [record["value"] for record in records[:10]],
        "cached": result.get("cached", False),
        "complete": result.get("complete", False),
        "rate_limited": error is not None and error.category == "rate_limit",
    }
    if preview["mode"] != "new" and item:
        preview["tag"] = item.rules.get("tag", "latest")
        if records:
            preview["current"] = records[0]["value"]
    return preview


def check_connection(task_id, collector):
    with transaction.atomic():
        task = MonitorTask.objects.select_related("proxy").filter(
            pk=task_id, connection_requested_at__isnull=False, deleted_at__isnull=True,
        ).first()
        if task is None:
            return
        items = list(task.detections.filter(enabled=True).order_by("pk"))
        record_id = start_task_queue(task, CONNECTION_TEST, task.connection_request_revision)

    errors = []
    deferral = None
    preview = {}
    with tracked_task_attempt(record_id), task_source(collector, task) as source:
        if task.uses_version_detection:
            item = next((item for item in items if item.kind == Detection.Kind.VERSION), None)
            if item is None:
                errors.append("任务缺少版本检测配置")
            else:
                try:
                    result = source.preview(task, item)
                    preview = registry_preview(task, item, result) if task.is_registry_source else connection_preview(result)
                except SourceError as error:
                    preview = (
                        registry_preview(task, item, error=error) if task.is_registry_source
                        else connection_preview(error.preview or {"request_ok": False})
                    )
                    errors.append(f"[{error.category}] {error}")
        else:
            for item in items or [Detection(kind=Detection.Kind.TAG)]:
                try:
                    source.scan(task, item)
                except SourceError as error:
                    if is_github_rate_deferral(task, error):
                        deferral = error
                        break
                    errors.append(f"{item.get_kind_display()} [{error.category}] {error}")
                    if error.retry_at is not None:
                        break
    finish_connection(task, record_id, preview, errors, deferral=deferral)


@transaction.atomic
def finish_connection(task, record_id, preview, errors, *, deferral=None):
    status = MonitorTask.ConnectionStatus
    current = MonitorTask.objects.filter(
        pk=task.pk,
        deleted_at__isnull=True,
        schedule_revision=task.schedule_revision,
        connection_request_revision=task.connection_request_revision,
    )
    if deferral is not None and current.exists():
        defer_rate_limited_task(task, CONNECTION_TEST, task.connection_request_revision, deferral)
        logger.info("task=%s source=%s connection=deferred retry_at=%s", task.pk, task.source, deferral.retry_at)
        return
    changed = deferral is None and current.update(
        connection_requested_at=None,
        connection_checked_at=timezone.now(),
        connection_status=status.FAILED if errors else status.OK,
        connection_error="\n".join(errors),
        connection_preview=preview,
    )
    if changed:
        finish_task_queue(
            record_id, QueueRecord.Status.FAILED if errors else QueueRecord.Status.SUCCEEDED,
            result="连接测试失败。" if errors else "连接测试成功。", errors=errors,
        )
    elif record_id is not None:
        defer_task_queue(active_task_queue(pk=record_id), "配置已更新，等待按新配置执行。")
    logger.info(
        "task=%s source=%s connection=%s",
        task.pk, task.source, ("failed" if errors else "ok") if changed else "stale",
    )
