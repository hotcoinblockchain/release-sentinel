from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone

from .executor import unthrottled_tasks
from .models import Delivery, Detection, MonitorTask, UpdateEvent, WebhookChannel, WorkerHeartbeat
from .roles import OVERVIEW_PERMISSIONS


def can_view_overview(user):
    return user.has_perms(OVERVIEW_PERMISSIONS)


def monitoring_overview(request, admin_site):
    if not can_view_overview(request.user):
        raise PermissionDenied

    now = timezone.now()
    exception_statuses = (MonitorTask.Status.PARTIAL, MonitorTask.Status.FAILED)
    tasks = MonitorTask.objects.filter(deleted_at__isnull=True).aggregate(
        active_count=Count("pk", filter=Q(enabled=True)),
        paused_count=Count("pk", filter=Q(enabled=False)),
        exception_count=Count("pk", filter=Q(enabled=True, status__in=exception_statuses)),
        never_checked=Count("pk", filter=Q(last_checked_at__isnull=True)),
    )
    deliveries = Delivery.objects.aggregate(
        pending=Count("pk", filter=Q(status=Delivery.Status.PENDING)),
        retry=Count("pk", filter=Q(status=Delivery.Status.RETRY)),
        failed=Count("pk", filter=Q(status=Delivery.Status.FAILED)),
    )
    detections = Detection.objects.filter(task__deleted_at__isnull=True).select_related("task").order_by(
        F("last_checked_at").desc(nulls_last=True), "pk",
    )
    attention = detections.filter(task__enabled=True, enabled=True, consecutive_failures__gt=0)[:8]
    detection_page = Paginator(detections, 50).get_page(request.GET.get("page"))
    detections = list(detection_page)
    task_ids = {item.task_id for item in detections}
    listed_tasks = MonitorTask.objects.filter(pk__in=task_ids)
    available = set(unthrottled_tasks(now, listed_tasks).values_list("pk", flat=True))
    for item in detections:
        if not item.task.enabled or not item.enabled:
            item.display_status = "暂停"
        elif item.task_id not in available:
            item.display_status = "等待限流"
        elif item.consecutive_failures:
            item.display_status = "失败"
        elif item.initialized_at is None:
            item.display_status = "未初始化"
        else:
            item.display_status = "正常"

    latest_attempt = Delivery.objects.filter(channel_id=OuterRef("pk"), attempts__gt=0).order_by("-updated_at", "-pk")
    channels = list(WebhookChannel.objects.annotate(latest_id=Subquery(latest_attempt.values("pk")[:1])))
    latest_deliveries = Delivery.objects.in_bulk(channel.latest_id for channel in channels if channel.latest_id)
    for channel in channels:
        channel.latest_delivery = latest_deliveries.get(channel.latest_id)

    heartbeat = WorkerHeartbeat.objects.filter(pk=1).first()
    heartbeat_stale = heartbeat is not None and now - heartbeat.last_seen_at >= timedelta(
        seconds=settings.WORKER_STALE_AFTER,
    )

    def changelist(model, **query):
        return reverse(f"admin:monitoring_{model}_changelist", current_app=admin_site.name, query=query)

    exception_tasks_url = changelist("monitortask", enabled__exact=1, status__in=",".join(exception_statuses))
    metrics = [
        {"label": label, "value": value, "icon": icon, "url": url}
        for label, value, icon, url in (
            ("启用任务", tasks["active_count"], "play_circle", changelist("monitortask", enabled__exact=1)),
            ("暂停任务", tasks["paused_count"], "pause_circle", changelist("monitortask", enabled__exact=0)),
            ("异常任务", tasks["exception_count"], "warning", exception_tasks_url),
            ("待投递通知", deliveries["pending"], "outgoing_mail", changelist("delivery", status__exact=Delivery.Status.PENDING)),
            ("等待重试", deliveries["retry"], "schedule", changelist("delivery", status__exact=Delivery.Status.RETRY)),
            ("失败通知", deliveries["failed"], "error", changelist("delivery", status__exact=Delivery.Status.FAILED)),
        )
    ]
    request.current_app = admin_site.name
    return TemplateResponse(request, "monitoring/overview.html", {
        **admin_site.each_context(request),
        "title": "运行概览",
        "task_counts": tasks,
        "delivery_counts": deliveries,
        "overview_metrics": metrics,
        "attention": attention,
        "exception_tasks_url": exception_tasks_url,
        "detection_page": detection_page,
        "detections": detections,
        "channels": channels,
        "latest_events": UpdateEvent.objects.order_by("-discovered_at", "-pk")[:10],
        "heartbeat": heartbeat,
        "heartbeat_stale": heartbeat_stale,
    })
