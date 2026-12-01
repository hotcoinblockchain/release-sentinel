import re

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods
from unfold.admin import ModelAdmin
from unfold.widgets import (
    UnfoldAdminFileFieldWidget, UnfoldAdminIntegerFieldWidget, UnfoldAdminPasswordWidget,
    UnfoldAdminSelectWidget, UnfoldAdminTextInputWidget,
)

from sentinel.monitoring.credentials import decrypt_secret, encrypt_secret
from sentinel.monitoring.proxy_probe import probe_proxy
from sentinel.monitoring.source_errors import SourceError

from .backup_codec import MAX_BACKUP_BYTES, MAX_BACKUP_PASSWORD_LENGTH, MIN_BACKUP_PASSWORD_LENGTH, BackupError
from .backup_config import create_backup, restore_backup
from .llm import LLMError, probe_provider, save_provider
from .models import (
    MAX_RETENTION_DAYS, ConfigurationBackup, LLMProvider, LogRetentionSettings, ProxyServer, validate_proxy_credentials,
)


PRESET_RETENTION_DAYS = (7, 30, 90)


def can_view_log_retention_tab(request):
    return request.user.has_perm("system_settings.change_logretentionsettings") or (
        request.user.has_perm("system_settings.view_logretentionsettings")
        and LogRetentionSettings.objects.filter(pk=1).exists()
    )


def can_view_backup_tab(request):
    user = request.user
    return user.is_active and user.is_staff and user.is_superuser


class ProxyServerForm(forms.ModelForm):
    username = forms.CharField(
        label="用户名", max_length=255, required=False, strip=False, widget=UnfoldAdminTextInputWidget,
    )
    password = forms.CharField(
        label="密码", required=False, strip=False, widget=UnfoldAdminTextInputWidget(attrs={"autocomplete": "off"}),
    )

    class Meta:
        model = ProxyServer
        fields = ("name", "alias", "scheme", "host", "port", "auth", "username", "password", "enabled", "notes")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "password" not in self.fields:
            return
        if self.is_bound and self.data.get(self.add_prefix("auth")) != ProxyServer.Auth.PASSWORD:
            data = self.data.copy()
            for name in ("username", "password"):
                data.pop(self.add_prefix(name), None)
            self.data = data
        if not self.is_bound and self.instance.auth == ProxyServer.Auth.PASSWORD and self.instance.encrypted_password:
            try:
                self.initial["password"] = decrypt_secret(self.instance.encrypted_password)
            except SourceError:
                self.fields["password"].help_text = "无法读取已保存的密码，请重新填写。"

    @sensitive_variables("cleaned", "password")
    def clean(self):
        cleaned = super().clean()
        if cleaned.get("auth") == ProxyServer.Auth.NONE:
            cleaned["username"] = ""
            self.instance.encrypted_password = ""
        elif cleaned.get("auth") == ProxyServer.Auth.PASSWORD:
            password = cleaned.get("password")
            for name in ("username", "password"):
                if name in cleaned and not cleaned[name]:
                    self.add_error(name, "此项必填。")
            if "username" in cleaned and "password" in cleaned and "scheme" in cleaned:
                try:
                    validate_proxy_credentials(cleaned["scheme"], cleaned["username"], password)
                    if not self.errors:
                        self.instance.encrypted_password = encrypt_secret(password)
                except ValidationError as error:
                    self.add_error(None, error)
                except SourceError as error:
                    self.add_error("password", error.message)
        return cleaned


@admin.register(ProxyServer)
class ProxyServerAdmin(ModelAdmin):
    form = ProxyServerForm
    change_form_template = "admin/system_settings/proxyserver/change_form.html"
    list_display = ("name", "scheme", "host", "port", "enabled", "task_count")
    list_filter = ("scheme", "enabled")
    search_fields = ("name", "alias", "host")
    actions = ("test_proxy_connectivity",)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_task_count=Count("tasks"))

    @admin.display(description="引用任务数", ordering="_task_count")
    def task_count(self, obj):
        return obj._task_count

    @admin.action(permissions=["change"], description="测试代理连通性（Google）")
    def test_proxy_connectivity(self, request, queryset):
        selected = list(queryset[:2])
        if len(selected) != 1:
            self.message_user(request, "请每次选择一个代理进行测试。", messages.WARNING)
            return

        proxy = selected[0]
        if not self.has_change_permission(request, proxy):
            raise PermissionDenied
        try:
            elapsed_ms = probe_proxy(proxy)
        except SourceError as error:
            self.message_user(request, f"「{proxy.name}」测试失败。{error}", messages.ERROR)
        else:
            self.message_user(
                request, f"「{proxy.name}」连接 Google 成功（HTTP 204，耗时 {elapsed_ms} ms）。", messages.SUCCESS,
            )

    def get_fieldsets(self, request, obj=None):
        fields = self.form.Meta.fields
        if obj is not None and not self.has_change_permission(request, obj):
            fields = tuple(name for name in fields if name not in ("username", "password"))
            return [(None, {"fields": fields})]
        auth = (request.POST if request.method == "POST" else request.GET).get(
            "auth", obj.auth if obj else ProxyServer.Auth.NONE,
        )
        classes = ("proxy-auth-fields",) if auth == ProxyServer.Auth.PASSWORD else ("proxy-auth-fields", "hidden")
        return [
            (None, {"fields": fields[:6]}),
            ("代理认证", {"fields": ("username", "password"), "classes": classes}),
            (None, {"fields": ("enabled", "notes")}),
        ]

    @method_decorator(sensitive_post_parameters("username", "password"))
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)


class LLMProviderForm(forms.ModelForm):
    api_key = forms.CharField(
        label="API Key", required=False, max_length=4096,
        widget=UnfoldAdminTextInputWidget(attrs={"autocomplete": "off"}),
        help_text="无需认证的服务可留空。清空后使用无认证请求。",
    )

    class Meta:
        model = LLMProvider
        fields = (
            "name", "alias", "enabled", "base_url", "api_key", "model", "proxy", "timeout_seconds", "wait_seconds",
            "max_input_chars", "max_output_tokens",
        )

    @sensitive_variables()
    def __init__(self, *args, keep_api_key=False, **kwargs):
        super().__init__(*args, **kwargs)
        if "proxy" in self.fields:
            self.fields["proxy"].queryset = ProxyServer.objects.filter(Q(enabled=True) | Q(pk=self.instance.proxy_id))
        if keep_api_key:
            self.fields.pop("api_key", None)
        elif "api_key" in self.fields and not self.is_bound and self.instance.encrypted_api_key:
            try:
                self.initial["api_key"] = decrypt_secret(self.instance.encrypted_api_key)
            except SourceError:
                self.fields["api_key"].help_text = "无法读取已保存的 API Key，请重新填写。"

    @sensitive_variables()
    def clean_api_key(self):
        value = self.cleaned_data["api_key"]
        if value and re.fullmatch(r"[!-~]+", value) is None:
            raise forms.ValidationError("API Key 不能含有空白或非 ASCII 字符。")
        try:
            self.instance.encrypted_api_key = encrypt_secret(value) if value else ""
        except SourceError as error:
            raise forms.ValidationError(str(error)) from None
        return value


@admin.register(LLMProvider)
class LLMProviderAdmin(ModelAdmin):
    form = LLMProviderForm
    list_display = ("name", "alias", "model", "enabled", "proxy")
    list_filter = ("enabled",)
    list_select_related = ("proxy",)
    search_fields = ("name", "alias", "model")
    actions = ("test_model",)

    def get_fieldsets(self, request, obj=None):
        fields = self.form.Meta.fields[:7]
        if obj is not None and not self.has_change_permission(request, obj):
            fields = tuple(field for field in fields if field != "api_key")
        return [
            (None, {"fields": fields}),
            ("高级设置", {"fields": self.form.Meta.fields[7:], "classes": ("collapse",)}),
        ]

    @method_decorator(sensitive_post_parameters("api_key"))
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        save_provider(obj)

    @admin.action(permissions=["change"], description="测试模型")
    def test_model(self, request, queryset):
        selected = list(queryset.select_related("proxy")[:2])
        if len(selected) != 1:
            self.message_user(request, "请每次选择一个 LLM 接入配置进行模型测试。", messages.WARNING)
            return
        provider = selected[0]
        if not self.has_change_permission(request, provider):
            raise PermissionDenied
        try:
            result = probe_provider(provider)
        except LLMError as error:
            self.message_user(request, f"模型测试失败（{error.elapsed_ms} ms）。{error}", messages.ERROR)
        else:
            self.message_user(
                request, f"模型 {result.model} 响应（{result.elapsed_ms} ms）。{result.text}", messages.SUCCESS,
            )


class LogRetentionForm(forms.ModelForm):
    retention_policy = forms.ChoiceField(
        label="保留期限",
        widget=UnfoldAdminSelectWidget,
        choices=(
            ("forever", "永久保留"),
            *((str(days), f"保留 {days} 天") for days in PRESET_RETENTION_DAYS),
            ("custom", "自定义天数"),
        ),
    )
    retention_days = forms.IntegerField(
        label="自定义天数", min_value=1, max_value=MAX_RETENTION_DAYS, required=False,
        widget=UnfoldAdminIntegerFieldWidget,
    )

    class Meta:
        model = LogRetentionSettings
        fields = ("retention_policy", "retention_days")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        days = self.instance.retention_days
        if days is None:
            policy = "forever"
        else:
            policy = str(days) if days in PRESET_RETENTION_DAYS else "custom"
        self.initial.setdefault("retention_policy", policy)
        if self.is_bound and "retention_days" in self.fields:
            self.fields["retention_days"].disabled = self.data.get(self.add_prefix("retention_policy")) != "custom"

    def clean(self):
        cleaned = super().clean()
        policy = cleaned.get("retention_policy")
        if policy == "custom":
            if "retention_days" in cleaned and cleaned["retention_days"] is None:
                self.add_error("retention_days", "请输入自定义保留天数。")
        elif policy is not None:
            cleaned["retention_days"] = None if policy == "forever" else int(policy)
        return cleaned


@admin.register(LogRetentionSettings)
class LogRetentionAdmin(ModelAdmin):
    form = LogRetentionForm
    change_form_template = "admin/system_settings/logretentionsettings/change_form.html"
    fields = ("retention_policy", "retention_days", "last_cleanup_at")
    readonly_fields = ("retention_summary", "last_cleanup_at")

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        settings = self.get_queryset(request)
        if self.has_change_permission(request):
            settings.get_or_create(pk=1)
        elif not settings.filter(pk=1).exists():
            raise Http404
        return HttpResponseRedirect(reverse(
            "admin:system_settings_logretentionsettings_change", args=(1,), current_app=self.admin_site.name,
        ))

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_fields(self, request, obj=None):
        if not self.has_change_permission(request, obj):
            return ("retention_summary", "last_cleanup_at")
        return super().get_fields(request, obj)

    @admin.display(description="保留期限")
    def retention_summary(self, obj):
        return "永久保留" if obj.retention_days is None else f"保留 {obj.retention_days} 天"

    def save_model(self, request, obj, form, change):
        saved_days = self.get_queryset(request).values_list("retention_days", flat=True).get(pk=obj.pk)
        if saved_days != obj.retention_days:
            obj.last_cleanup_at = None
            obj.save(update_fields=("retention_days", "last_cleanup_at"))


class BackupExportForm(forms.Form):
    password = forms.CharField(
        label="备份密码", min_length=MIN_BACKUP_PASSWORD_LENGTH, max_length=MAX_BACKUP_PASSWORD_LENGTH,
        strip=False, widget=UnfoldAdminPasswordWidget(attrs={"autocomplete": "new-password"}),
        help_text=f"请输入 {MIN_BACKUP_PASSWORD_LENGTH} 至 {MAX_BACKUP_PASSWORD_LENGTH} 个字符。还原时需要此密码。",
    )
    password_confirmation = forms.CharField(
        label="确认密码", max_length=MAX_BACKUP_PASSWORD_LENGTH, strip=False,
        widget=UnfoldAdminPasswordWidget(attrs={"autocomplete": "new-password"}),
    )

    def clean(self):
        cleaned = super().clean()
        password = cleaned.get("password")
        confirmation = cleaned.get("password_confirmation")
        if password is not None and confirmation is not None and password != confirmation:
            self.add_error("password_confirmation", "两次输入的备份密码不一致。")
        return cleaned


class BackupRestoreForm(forms.Form):
    file = forms.FileField(
        label="备份文件", widget=UnfoldAdminFileFieldWidget(attrs={"accept": ".rsbackup"}),
        help_text=f"选择 .rsbackup 文件，最大 {MAX_BACKUP_BYTES // (1024 * 1024)} MiB。",
    )
    password = forms.CharField(
        label="备份密码", min_length=MIN_BACKUP_PASSWORD_LENGTH, max_length=MAX_BACKUP_PASSWORD_LENGTH,
        strip=False, widget=UnfoldAdminPasswordWidget(attrs={"autocomplete": "off"}),
    )

    def clean_file(self):
        upload = self.cleaned_data["file"]
        if upload.size > MAX_BACKUP_BYTES:
            raise forms.ValidationError("备份文件超过大小限制。")
        return upload


@admin.register(ConfigurationBackup)
class ConfigurationBackupAdmin(ModelAdmin):
    def has_module_permission(self, request):
        return can_view_backup_tab(request)

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_urls(self):
        return [path(
            "", self.admin_site.admin_view(self.changelist_view), name="system_settings_configurationbackup_changelist",
        )]

    @method_decorator(sensitive_post_parameters("export-password", "export-password_confirmation", "restore-password"))
    @method_decorator(require_http_methods(["GET", "HEAD", "POST"]))
    @sensitive_variables("export_form", "restore_form", "file_bytes", "upload")
    def changelist_view(self, request, extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied

        action = request.POST.get("action") if request.method == "POST" else None
        if request.method == "POST" and action not in {"export", "restore"}:
            return HttpResponseBadRequest("请选择导出或还原。")
        export_form = BackupExportForm(request.POST if action == "export" else None, prefix="export")
        restore_form = BackupRestoreForm(
            request.POST if action == "restore" else None,
            request.FILES if action == "restore" else None, prefix="restore",
        )
        if action == "export" and export_form.is_valid():
            try:
                file_bytes = create_backup(export_form.cleaned_data["password"])
            except BackupError as error:
                export_form.add_error(None, str(error))
            else:
                return HttpResponse(file_bytes, content_type="application/octet-stream", headers={
                    "Content-Disposition": 'attachment; filename="release-sentinel-configuration.rsbackup"',
                })
        elif action == "restore" and restore_form.is_valid():
            upload = restore_form.cleaned_data["file"]
            try:
                result = restore_backup(upload.read(MAX_BACKUP_BYTES + 1), restore_form.cleaned_data["password"])
            except BackupError as error:
                restore_form.add_error(None, str(error))
            else:
                self.message_user(
                    request,
                    f"还原完成。新增凭据 {result.credentials} 项、通知通道 {result.channels} 个、监控任务 {result.tasks} 个。",
                    messages.SUCCESS,
                )
                return HttpResponseRedirect(reverse(
                    "admin:system_settings_configurationbackup_changelist", current_app=self.admin_site.name,
                ))

        request.current_app = self.admin_site.name
        context = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": self.opts.verbose_name,
            "backup_forms": (
                ("export", "导出加密备份", "下载备份", export_form),
                ("restore", "从备份还原", "还原配置", restore_form),
            ),
            **(extra_context or {}),
        }
        return TemplateResponse(request, "admin/system_settings/configurationbackup/change_list.html", context)
