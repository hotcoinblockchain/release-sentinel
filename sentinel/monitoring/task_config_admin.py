from django.contrib import admin, messages
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse

from sentinel.admin_labels import SOURCE_LABELS

from .task_config_io import (
    FORMAT_VERSION,
    MAX_BYTES,
    MAX_TASKS,
    TaskConfigError,
    apply_task_configs,
    export_task_configs,
    prepare_task_configs,
)


CONFIRMATION_SALT = "release-sentinel.task-config-import"
CONFIRMATION_AGE = 15 * 60


class TaskConfigAdminMixin:
    change_list_template = "admin/monitoring/monitortask/change_list.html"

    def has_task_transfer_permission(self, request):
        return request.user.is_active and request.user.is_staff and request.user.is_superuser

    def changelist_view(self, request, extra_context=None):
        extra_context = {**(extra_context or {}), "can_transfer_task_config": self.has_task_transfer_permission(request)}
        return super().changelist_view(request, extra_context=extra_context)

    def get_urls(self):
        route = path(
            "import-config/", self.admin_site.admin_view(self.import_task_configuration),
            name="monitoring_monitortask_import_config",
        )
        return [route, *super().get_urls()]

    @admin.action(description="导出选中任务配置（JSON）", permissions=["task_transfer"])
    def export_task_configs(self, request, queryset):
        if not self.has_task_transfer_permission(request):
            raise PermissionDenied
        try:
            file_bytes = export_task_configs(queryset)
        except TaskConfigError as error:
            self.message_user(request, str(error), messages.ERROR)
            return None
        return HttpResponse(
            file_bytes, content_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="release-sentinel-tasks.json"'},
        )

    def import_task_configuration(self, request):
        if not self.has_task_transfer_permission(request):
            raise PermissionDenied

        context = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": "导入任务配置",
            "format_version": FORMAT_VERSION,
            "max_tasks": MAX_TASKS,
            "max_size_kib": MAX_BYTES // 1024,
        }
        if request.method == "POST":
            try:
                if request.POST.get("stage") == "preview":
                    raw = _import_data(request)
                    plans = prepare_task_configs(raw, self.form)
                    context["plans"] = plans
                    context["plan_rows"] = [(plan, SOURCE_LABELS.get(plan.task.source, plan.task.get_source_display()))
                                            for plan in plans]
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8-sig")
                    context["confirmation"] = signing.dumps(
                        {"user": request.user.pk, "document": raw}, salt=CONFIRMATION_SALT, compress=True,
                    )
                elif request.POST.get("stage") == "confirm":
                    raw = _confirmed_config(request)
                    imported = apply_task_configs(raw, self.form)
                    self.message_user(request, f"已新增 {imported} 个任务，全部处于暂停状态。", messages.SUCCESS)
                    return HttpResponseRedirect(
                        reverse("admin:monitoring_monitortask_changelist", current_app=self.admin_site.name)
                    )
                else:
                    raise TaskConfigError("请选择预览或确认导入。")
            except TaskConfigError as error:
                context["import_error"] = str(error)
        request.current_app = self.admin_site.name
        return TemplateResponse(request, "admin/monitoring/monitortask/import_config.html", context)


def _import_data(request):
    upload = request.FILES.get("configuration_file")
    document = request.POST.get("document", "")
    if upload is not None and document.strip():
        raise TaskConfigError("请选择上传文件或粘贴 JSON。")
    return upload.read(MAX_BYTES + 1) if upload is not None else document


def _confirmed_config(request):
    try:
        signed = signing.loads(
            request.POST.get("confirmation", ""), salt=CONFIRMATION_SALT, max_age=CONFIRMATION_AGE,
        )
    except signing.BadSignature:
        raise TaskConfigError("确认已过期或无效，请重新预览。") from None
    if not isinstance(signed, dict) or signed.get("user") != request.user.pk or not isinstance(signed.get("document"), str):
        raise TaskConfigError("确认无效，请重新预览。")
    return signed["document"]
