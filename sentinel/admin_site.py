from django.conf import settings
from django.contrib import admin
from django.contrib.admin.apps import AdminConfig
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_safe
from unfold.sites import UnfoldAdminSite

from .build_info import get_build_info


ABOUT_TITLE = "系统信息"


def _can_list(site, request, model):
    model_admin = site.get_model_admin(model)
    return model_admin.has_module_permission(request) and model_admin.has_view_or_change_permission(request)


def can_list_users(request):
    from django.contrib.auth import get_user_model

    return _can_list(admin.site, request, get_user_model())


def can_list_groups(request):
    from django.contrib.auth.models import Group

    return _can_list(admin.site, request, Group)


def sidebar_navigation(request):
    return admin.site.business_navigation(request)


class ReleaseSentinelAdminConfig(AdminConfig):
    default_site = "sentinel.admin_site.ReleaseSentinelAdminSite"

    def ready(self):
        super().ready()
        from .auth_admin import register_auth_admin

        register_auth_admin(admin.site)


class ReleaseSentinelAdminSite(UnfoldAdminSite):
    def business_navigation(self, request):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Group

        from .management_api.models import APIKey
        from .monitoring.models import CredentialReference, Delivery, MonitorTask, QueueRecord, UpdateEvent, WebhookChannel
        from .monitoring.ops_overview import can_view_overview
        from .system_settings.admin import can_view_backup_tab, can_view_log_retention_tab
        from .system_settings.models import LLMProvider, ProxyServer

        def item(title, icon, url_name):
            return {"title": title, "icon": icon, "link": reverse(f"{self.name}:{url_name}")}

        def model_item(title, icon, model):
            if _can_list(self, request, model):
                return item(title, icon, f"{model._meta.app_label}_{model._meta.model_name}_changelist")

        account = model_item("用户与权限", "manage_accounts", get_user_model()) or model_item(
            "用户与权限", "manage_accounts", Group,
        )
        maintenance = None
        if can_view_log_retention_tab(request):
            maintenance = item("数据维护", "storage", "system_settings_logretentionsettings_changelist")
        elif can_view_backup_tab(request):
            maintenance = item("数据维护", "storage", "system_settings_configurationbackup_changelist")

        overview = item("运行概览", "space_dashboard", "monitoring_overview")
        tasks = model_item("监控任务", "monitoring", MonitorTask)
        if tasks:
            tasks["active"] = request.path.startswith(tasks["link"]) and request.path != overview["link"]
        groups = []
        if can_view_overview(request.user):
            groups.append({"items": [overview]})
        for title, links in (
            ("监控管理", (
                tasks,
                model_item("事件记录", "event_note", UpdateEvent),
                model_item("队列记录", "pending_actions", QueueRecord),
            )),
            ("通知管理", (
                model_item("通知通道", "notifications", WebhookChannel),
                model_item("投递记录", "outgoing_mail", Delivery),
            )),
            ("系统设置", (
                model_item("代理管理", "lan", ProxyServer),
                model_item("LLM 接入", "psychology", LLMProvider),
                model_item("访问凭据", "key", CredentialReference),
                model_item("API 管理", "api", APIKey),
                account, maintenance, item(ABOUT_TITLE, "info", "system_settings_about"),
            )),
        ):
            items = [link for link in links if link is not None]
            if items:
                groups.append({"title": title, "items": items, "collapsible": True})
        return groups

    def index(self, request, extra_context=None):
        return HttpResponseRedirect(self.business_navigation(request)[0]["items"][0]["link"])

    def get_app_list(self, request, app_label=None):
        app_list = super().get_app_list(request, app_label)
        labels = {"UpdateEvent": "事件记录", "CredentialReference": "访问凭据"}
        for application in app_list:
            for model in application["models"]:
                if model["object_name"] in labels:
                    model["name"] = labels[model["object_name"]]
        return app_list

    def get_urls(self):
        return [
            path("system_settings/about/", self.admin_view(self.about_version), name="system_settings_about"),
            *super().get_urls(),
        ]

    @method_decorator(require_safe)
    def about_version(self, request):
        build = get_build_info()
        built_at = timezone.localtime(build.built_at, settings.SYSTEM_TIME_ZONE) if build.built_at else None
        request.current_app = self.name
        return TemplateResponse(request, "admin/system_settings/about.html", {
            **self.each_context(request),
            "title": ABOUT_TITLE,
            "build": build,
            "built_at": built_at,
        })
