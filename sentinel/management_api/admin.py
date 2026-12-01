from django.contrib import admin
from django.template.response import TemplateResponse
from django.views.decorators.debug import sensitive_variables
from unfold.admin import ModelAdmin

from .authentication import generate_key
from .models import APIKey


@admin.register(APIKey)
class APIKeyAdmin(ModelAdmin):
    change_list_template = "admin/management_api/apikey/change_list.html"
    list_display = ("name", "user", "prefix", "enabled", "expires_at", "created_at", "last_used_at")
    list_filter = ("enabled",)
    search_fields = ("name", "user__username", "prefix")
    list_select_related = ("user",)
    fields = ("name", "user", "enabled", "expires_at", "prefix", "created_at", "last_used_at")
    readonly_fields = ("prefix", "created_at", "last_used_at")
    actions = ("delete_selected",)

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    def get_readonly_fields(self, request, obj=None):
        if obj is not None:
            return (*self.readonly_fields, "user")
        return self.readonly_fields

    def save_model(self, request, obj, form, change):
        if not change:
            obj._plain_key = generate_key(obj)
        super().save_model(request, obj, form, change)

    @sensitive_variables("token")
    def response_add(self, request, obj, post_url_continue=None):
        token = obj._plain_key
        del obj._plain_key
        return TemplateResponse(request, "admin/management_api/apikey/issued.html", {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": "API Key 已创建",
            "token": token,
        }, headers={"Cache-Control": "no-store, private"})
