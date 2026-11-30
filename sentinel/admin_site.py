from django.apps import apps
from django.conf import settings
from django.contrib.admin import AdminSite
from django.contrib.admin.apps import AdminConfig
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_safe

from .build_info import get_build_info


ABOUT_TITLE = "关于版本"


class ReleaseSentinelAdminConfig(AdminConfig):
    default_site = "sentinel.admin_site.ReleaseSentinelAdminSite"


class ReleaseSentinelAdminSite(AdminSite):
    def get_app_list(self, request, app_label=None):
        # Build the menu from Django's permission-filtered entries so regrouping does not grant access.
        app_list = super().get_app_list(request, None if app_label == "system_settings" else app_label)
        monitoring = next((app for app in app_list if app["app_label"] == "monitoring"), None)
        channel = None
        if monitoring is not None:
            channel = next((model for model in monitoring["models"] if model["object_name"] == "WebhookChannel"), None)
            if channel is not None:
                monitoring["models"].remove(channel)

        if app_label in (None, "system_settings") and self.has_permission(request):
            system = next((app for app in app_list if app["app_label"] == "system_settings"), None)
            if system is None:
                system = {
                    "name": apps.get_app_config("system_settings").verbose_name,
                    "app_label": "system_settings",
                    "app_url": reverse("admin:app_list", kwargs={"app_label": "system_settings"}, current_app=self.name),
                    "has_module_perms": True,
                    "models": [],
                }
                app_list.append(system)
                app_list.sort(key=lambda app: app["name"].lower())
            if channel is not None:
                system["models"].append(channel)
                system["models"].sort(key=lambda model: model["name"])
            system["models"].append({
                "model": None,
                "name": ABOUT_TITLE,
                "object_name": "AboutVersion",
                "perms": {"add": False, "change": False, "delete": False, "view": True},
                "admin_url": reverse("admin:system_settings_about", current_app=self.name),
                "add_url": None,
                "view_only": True,
            })

        return [app for app in app_list if app["models"] and app_label in (None, app["app_label"])]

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
