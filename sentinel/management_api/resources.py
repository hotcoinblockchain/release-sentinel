from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import Count, F, Q
from django.shortcuts import get_object_or_404
from django.urls import path
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response

from sentinel.monitoring.configuration import rebaseline_detections
from sentinel.monitoring.delivery import retry_failed
from sentinel.monitoring.models import (
    Delivery, Detection, MonitorTask, ObservedObject, QueueRecord, UpdateEvent, WorkerHeartbeat,
)
from sentinel.monitoring.ops_overview import can_view_overview

from .common import APIBase, require_permissions
from .queue_receipts import delivery_receipt
from .related_config import Conflict, apply_filters, require_empty_body, urlpatterns as related_urls


class DetectionSerializer(serializers.ModelSerializer):
    task_name = serializers.CharField(source="task.name", read_only=True)
    config_id = serializers.UUIDField(source="task.config_id", read_only=True)

    class Meta:
        model = Detection
        fields = ("id", "task_id", "task_name", "config_id", "kind", "enabled", "rules", "generation", "initialized_at",
                  "last_value", "last_checked_at", "last_success_at", "consecutive_failures", "error_category",
                  "last_error", "last_notice")


class ObservationSerializer(serializers.ModelSerializer):
    task_id = serializers.IntegerField(source="detection.task_id", read_only=True)
    config_id = serializers.UUIDField(source="detection.task.config_id", read_only=True)
    task_name = serializers.CharField(source="detection.task.name", read_only=True)

    class Meta:
        model = ObservedObject
        fields = ("id", "task_id", "task_name", "config_id", "detection_id", "generation", "key", "value", "details",
                  "upstream_at", "first_seen_at", "last_seen_at")


class EventSerializer(serializers.ModelSerializer):
    task_id = serializers.IntegerField(source="detection.task_id", read_only=True)
    config_id = serializers.UUIDField(source="detection.task.config_id", read_only=True)
    release_summary = serializers.SerializerMethodField()

    def get_release_summary(self, obj):
        data = obj.summary_result()
        data["generated_at"] = serializers.DateTimeField().to_representation(data["generated_at"])
        return data

    class Meta:
        model = UpdateEvent
        fields = ("id", "task_id", "config_id", "task_name", "repository", "detection_id", "source", "kind", "event_type",
                  "incident_id", "old_value", "new_value", "details", "url", "discovered_at", "upstream_at",
                  "release_summary")


class DeliverySerializer(serializers.ModelSerializer):
    task_id = serializers.IntegerField(source="event.detection.task_id", read_only=True, allow_null=True)
    task_name = serializers.CharField(source="event.task_name", read_only=True, allow_null=True)
    config_id = serializers.UUIDField(source="event.detection.task.config_id", read_only=True, allow_null=True)

    class Meta:
        model = Delivery
        fields = ("id", "task_id", "task_name", "config_id", "event_id", "channel_id", "status", "attempts",
                  "cycle_attempts", "manual_retries", "last_manual_retry_at", "next_attempt_at", "last_error",
                  "response_status", "upstream_request_id", "upstream_code", "created_at", "updated_at")


class QueueRecordSerializer(serializers.ModelSerializer):
    channel_id = serializers.IntegerField(read_only=True, allow_null=True)

    class Meta:
        model = QueueRecord
        fields = ("id", "batch_id", "kind", "status", "object_name", "task_id", "delivery_id", "channel_id",
                  "revision", "queued_at", "available_at", "started_at", "finished_at", "result", "error")


class ReadResource(APIBase):
    model = None
    filters = {}
    queryset = None

    def get_queryset(self):
        require_permissions(self.request, f"{self.model._meta.app_label}.view_{self.model._meta.model_name}")
        return super().get_queryset()

    def get(self, request, pk=None):
        queryset = self.get_queryset()
        if pk is not None:
            return Response(self.get_serializer(get_object_or_404(queryset, pk=pk)).data)
        page = self.paginate_queryset(apply_filters(queryset, request, self.filters))
        return self.get_paginated_response(self.get_serializer(page, many=True).data)


def row_id():
    return serializers.IntegerField(min_value=1, max_value=2**63 - 1)


class Detections(ReadResource):
    model = Detection
    queryset = Detection.objects.select_related("task").order_by("pk")
    serializer_class = DetectionSerializer
    filters = {
        "task_id": (row_id(), "task_id"),
        "kind": (serializers.ChoiceField(Detection.Kind), "kind"),
        "enabled": (serializers.BooleanField(), "enabled"),
    }


class Observations(ReadResource):
    model = ObservedObject
    queryset = ObservedObject.objects.select_related("detection__task").order_by("-last_seen_at", "-pk")
    serializer_class = ObservationSerializer
    filters = {
        "task_id": (row_id(), "detection__task_id"),
        "detection_id": (row_id(), "detection_id"),
        "generation": (row_id(), "generation"),
    }


class Events(ReadResource):
    model = UpdateEvent
    queryset = UpdateEvent.objects.select_related("detection__task", "release_summary").order_by("-discovered_at", "-pk")
    serializer_class = EventSerializer
    filters = {
        "task_id": (row_id(), "detection__task_id"),
        "detection_id": (row_id(), "detection_id"),
        "event_type": (serializers.ChoiceField(UpdateEvent.Type), "event_type"),
        "source": (serializers.ChoiceField(MonitorTask.Source), "source"),
        "kind": (serializers.ChoiceField(Detection.Kind), "kind"),
    }


class Deliveries(ReadResource):
    model = Delivery
    queryset = Delivery.objects.select_related("event__detection__task").order_by("-created_at", "-pk")
    serializer_class = DeliverySerializer
    filters = {
        "task_id": (row_id(), "event__detection__task_id"),
        "event_id": (serializers.UUIDField(), "event_id"),
        "channel_id": (row_id(), "channel_id"),
        "status": (serializers.ChoiceField(Delivery.Status), "status"),
    }


class QueueRecords(ReadResource):
    model = QueueRecord
    serializer_class = QueueRecordSerializer
    filters = {
        "batch_id": (serializers.UUIDField(), "batch_id"), "task_id": (row_id(), "task_id"),
        "delivery_id": (row_id(), "delivery_id"),
        "channel_id": (row_id(), "delivery__channel_id"),
        "kind": (serializers.ChoiceField(QueueRecord.Kind), "kind"),
        "status": (serializers.ChoiceField(QueueRecord.Status), "status"),
    }

    def get_queryset(self):
        user = self.request.user
        kinds = []
        if user.has_perm("monitoring.view_monitortask"):
            kinds.extend((QueueRecord.Kind.CHECK, QueueRecord.Kind.CONNECTION_TEST))
        if user.has_perm("monitoring.view_delivery"):
            kinds.extend((QueueRecord.Kind.TEST_NOTIFICATION, QueueRecord.Kind.RETRY_DELIVERY))
        elif user.has_perm("monitoring.view_webhookchannel"):
            kinds.append(QueueRecord.Kind.TEST_NOTIFICATION)
        if not kinds:
            raise PermissionDenied("当前用户无权查看队列记录。")
        return QueueRecord.objects.filter(kind__in=kinds).annotate(channel_id=F("delivery__channel_id"))


class Rebaseline(APIBase):
    @transaction.atomic
    def post(self, request, pk):
        require_permissions(request, "monitoring.view_detection", "monitoring.change_monitortask")
        require_empty_body(request)
        get_object_or_404(Detection, pk=pk, task__deleted_at__isnull=True)
        count = rebaseline_detections([pk])
        return Response({"message": "已重置基线", "count": count})


class RetryDelivery(APIBase):
    @transaction.atomic
    def post(self, request, pk):
        require_permissions(request, "monitoring.view_delivery")
        if not (request.user.has_perm("monitoring.retry_delivery") or request.user.has_perm("monitoring.change_delivery")):
            raise PermissionDenied("当前用户无权补发投递。")
        require_empty_body(request)
        delivery = get_object_or_404(Delivery.objects.select_related("event__detection__task"), pk=pk)
        if delivery.event_id is not None and delivery.event.detection.task.deleted_at is not None:
            raise Conflict("所属监控任务已删除，无法补发。")
        batch_id = uuid4()
        if not retry_failed([pk], batch_id=batch_id):
            raise Conflict("当前投递无法补发。请检查投递状态、通道启用状态和目标配置。")
        return Response(delivery_receipt(batch_id, delivery), status=status.HTTP_202_ACCEPTED)


class Overview(APIBase):
    def get(self, request):
        if not can_view_overview(request.user):
            raise PermissionDenied("当前用户无权查看运行概览。")

        tasks = MonitorTask.objects.filter(deleted_at__isnull=True).aggregate(
            total=Count("pk"),
            active=Count("pk", filter=Q(enabled=True)),
            paused=Count("pk", filter=Q(enabled=False)),
            exceptions=Count("pk", filter=Q(enabled=True, status__in=(MonitorTask.Status.PARTIAL, MonitorTask.Status.FAILED))),
            never_checked=Count("pk", filter=Q(last_checked_at__isnull=True)),
        )
        deliveries = Delivery.objects.aggregate(
            pending=Count("pk", filter=Q(status=Delivery.Status.PENDING)),
            retry=Count("pk", filter=Q(status=Delivery.Status.RETRY)),
            failed=Count("pk", filter=Q(status=Delivery.Status.FAILED)),
        )
        heartbeat = WorkerHeartbeat.objects.filter(pk=1).first()
        worker = None
        if heartbeat is not None:
            worker = {
                "last_seen_at": heartbeat.last_seen_at,
                "last_check_at": heartbeat.last_check_at,
                "stale": timezone.now() - heartbeat.last_seen_at >= timedelta(seconds=settings.WORKER_STALE_AFTER),
            }
        return Response({"tasks": tasks, "deliveries": deliveries, "worker": worker})


urlpatterns = [
    *related_urls,
    path("detections/", Detections.as_view(), name="detection-list"),
    path("detections/<int:pk>/", Detections.as_view(), name="detection-detail"),
    path("detections/<int:pk>/rebaseline/", Rebaseline.as_view(), name="detection-rebaseline"),
    path("observations/", Observations.as_view(), name="observation-list"),
    path("observations/<int:pk>/", Observations.as_view(), name="observation-detail"),
    path("events/", Events.as_view(), name="event-list"),
    path("events/<uuid:pk>/", Events.as_view(), name="event-detail"),
    path("deliveries/", Deliveries.as_view(), name="delivery-list"),
    path("deliveries/<int:pk>/", Deliveries.as_view(), name="delivery-detail"),
    path("deliveries/<int:pk>/retry/", RetryDelivery.as_view(), name="delivery-retry"),
    path("queue-records/", QueueRecords.as_view(), name="queue-record-list"),
    path("queue-records/<int:pk>/", QueueRecords.as_view(), name="queue-record-detail"),
    path("overview/", Overview.as_view(), name="overview"),
]
