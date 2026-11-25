from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.urls import path
from django.utils.html import format_html, format_html_join

from .configuration import (
    queue_checks,
    queue_connection_tests,
    rebaseline_detections,
    save_channel_configuration,
    save_credential_configuration,
    save_task_configuration,
    set_tasks_enabled,
    validate_channel_target_change,
    validate_credential_change,
)
from .delivery import enqueue_test, retry_failed
from .git_remote import git_transport, normalize_git_remote
from .models import (
    CredentialReference,
    Delivery,
    Detection,
    MonitorTask,
    ObservedObject,
    UpdateEvent,
    WebhookChannel,
    WorkerHeartbeat,
)
from .notifiers import normalize_telegram_chat_id
from .ops_overview import can_view_overview, monitoring_overview
from .source_config import GITLAB_COM_API, normalize_gitlab_api_url, normalize_gitlab_project, normalize_web_url
from .task_config_admin import TaskConfigAdminMixin
from .web_versions import MAX_PATTERN_LENGTH, validate_version_rules


WEB_SOURCES = {MonitorTask.Source.WEB, MonitorTask.Source.DIRECTORY}


def filter_credential_choices(form, **fields):
    for field, kind in fields.items():
        if field in form.fields:
            form.fields[field].queryset = CredentialReference.objects.filter(kind=kind)


class MonitorTaskForm(forms.ModelForm):
    checks = forms.MultipleChoiceField(
        label="仓库检测项", choices=[(kind, label) for kind, label in Detection.Kind.choices
                                   if kind != Detection.Kind.VERSION],
        widget=forms.CheckboxSelectMultiple, required=False,
        help_text="通用 Git 支持 Commit 和 Tag。网页及目录自动使用 Version 检测。",
    )
    commit_branch = forms.CharField(
        label="Commit 分支", max_length=255, required=False, strip=False,
        help_text="启用 Commit 时请填写分支名，例如 release/1.x。修改分支后，Commit 将建立新基线。",
    )
    include_prereleases = forms.BooleanField(label="GitHub 包含预发布", required=False)
    release_include = forms.CharField(
        label="GitLab Release 包含模式", max_length=255, required=False,
        help_text="匹配 Release 的标签名，区分大小写。留空可包含所有标签。",
    )
    release_exclude = forms.CharField(
        label="GitLab Release 排除模式", max_length=255, required=False,
        help_text="排除优先。例如使用 *-rc* 排除常见的 RC 标签。",
    )
    tag_include = forms.CharField(
        label="Tag 包含模式", max_length=255, required=False,
        help_text="使用区分大小写的 glob 模式，例如 v1.*。留空可包含所有标签。",
    )
    tag_exclude = forms.CharField(
        label="Tag 排除模式", max_length=255, required=False,
        help_text="使用区分大小写的 glob 模式，例如 *-rc*。排除规则优先。",
    )
    version_pattern = forms.CharField(
        label="版本提取正则", max_length=MAX_PATTERN_LENGTH, required=False, strip=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="使用 (?P<version>...) 捕获版本。网页可用 (?P<url>...) 捕获链接，目录对解码后的条目名称匹配。",
    )
    version_strategy = forms.ChoiceField(
        label="结果选择策略", required=False,
        choices=(("", "按来源默认"), ("single", "single · 唯一版本"),
                 ("max", "max · 最大版本"), ("all", "all · 全部版本")),
        help_text="网页默认 single，目录默认 all。max 按 PEP 440 排序。修改提取范围后将建立新基线。",
    )
    version_strip_v = forms.BooleanField(label="去掉单个 v 或 V 前缀", required=False)
    version_include = forms.CharField(
        label="版本包含模式", max_length=255, required=False,
        help_text="对规范化版本使用区分大小写的 glob。留空匹配全部。",
    )
    version_exclude = forms.CharField(
        label="版本排除模式", max_length=255, required=False,
        help_text="排除优先。例如 *rc* 可排除版本号含 rc 的候选。",
    )
    entry_type = forms.ChoiceField(
        label="目录条目类型", required=False,
        choices=(("", "默认 · 文件和目录"), ("any", "文件和目录"), ("file", "仅文件"), ("directory", "仅目录")),
    )
    entry_include = forms.CharField(
        label="目录条目包含模式", max_length=255, required=False,
        help_text="对解码后的条目名称使用区分大小写的 glob，不含路径和末尾斜杠。",
    )
    entry_exclude = forms.CharField(label="目录条目排除模式", max_length=255, required=False)

    class Meta:
        model = MonitorTask
        fields = (
            "name", "software_group", "source", "owner", "repo", "gitlab_api_url", "gitlab_project",
            "git_remote_url", "git_auth", "git_username_env", "ssh_key_env", "web_url", "enabled", "interval_minutes",
            "token_env", "auth_scope", "channels", "token_credential", "git_username_credential", "ssh_key_credential",
            "failure_alerts_enabled", "failure_threshold",
        )
        help_texts = {
            "gitlab_api_url": "留空使用 GitLab.com。自建实例可填写 https://gitlab.example.org/team/api/v4。",
            "gitlab_project": "填写数字项目 ID 或完整项目路径，例如 group/subgroup/project。",
            "git_remote_url": "支持 HTTPS、ssh:// 和 git@host:group/project.git 形式。",
            "git_username_env": "未选择用户名凭据时，使用此环境变量名。",
            "ssh_key_env": "未选择 SSH 密钥凭据时，使用此环境变量名。值是 worker 可读的密钥路径。",
            "web_url": "填写静态网页或下载目录索引的 HTTP 或 HTTPS URL。",
            "token_env": "未选择 Token 凭据时，使用此环境变量名。GitHub 和 GitLab API 两项皆空时匿名访问。",
            "auth_scope": "同一 API Token 的访问权限改变时，更新此标记以使用新的请求缓存。",
        }

    def __init__(self, *args, allow_empty_checks=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.allow_empty_checks = allow_empty_checks
        for field in ("source", "git_auth", "failure_threshold"):
            if field in self.fields:
                self.fields[field].required = False
        kind = CredentialReference.Kind
        filter_credential_choices(
            self, token_credential=kind.TOKEN, git_username_credential=kind.USERNAME, ssh_key_credential=kind.SSH_KEY,
        )
        if self.instance.pk is None:
            return
        existing = {item.kind: item for item in self.instance.detections.all()}
        self.initial.setdefault("checks", [kind for kind, item in existing.items()
                                          if item.enabled and kind != Detection.Kind.VERSION])
        if commit := existing.get(Detection.Kind.COMMIT):
            self.initial.setdefault("commit_branch", commit.rules.get("branch", ""))
        if release := existing.get(Detection.Kind.RELEASE):
            self.initial.setdefault("include_prereleases", release.rules.get("include_prereleases", False))
            self.initial.setdefault("release_include", release.rules.get("include", ""))
            self.initial.setdefault("release_exclude", release.rules.get("exclude", ""))
        if tag := existing.get(Detection.Kind.TAG):
            self.initial.setdefault("tag_include", tag.rules.get("include", ""))
            self.initial.setdefault("tag_exclude", tag.rules.get("exclude", ""))
        if version := existing.get(Detection.Kind.VERSION):
            for rule in ("pattern", "strategy", "strip_v", "include", "exclude"):
                self.initial.setdefault(f"version_{rule}", version.rules.get(rule))
            for rule in ("entry_type", "entry_include", "entry_exclude"):
                self.initial.setdefault(rule, version.rules.get(rule))

    def clean(self):
        cleaned = super().clean()
        if "source" not in cleaned:
            return cleaned
        source = cleaned["source"] or self.instance.source
        cleaned["source"] = source
        if "git_auth" in cleaned:
            cleaned["git_auth"] = cleaned["git_auth"] or self.instance.git_auth
        if "failure_threshold" in cleaned and cleaned["failure_threshold"] is None:
            cleaned["failure_threshold"] = self.instance.failure_threshold
        if source in WEB_SOURCES:
            self.normalize_field("web_url", normalize_web_url, "请填写有效的 HTTP 或 HTTPS 页面地址。")
            if "version_pattern" in cleaned:
                try:
                    validate_version_rules(source, self.version_rules())
                except ValueError as error:
                    self.add_error("version_pattern", str(error))
            return cleaned

        checks = cleaned.get("checks", [])
        if not checks and "checks" not in self.errors and self.instance.pk is None and not self.allow_empty_checks:
            self.add_error("checks", "请至少选择一个检测项。")
        if Detection.Kind.COMMIT in checks and "commit_branch" in cleaned:
            branch = cleaned["commit_branch"]
            if not branch:
                self.add_error("commit_branch", "启用 Commit 时必须填写分支名称。")
            elif not is_branch_name(branch):
                self.add_error("commit_branch", "请填写有效的 Git 分支名称。")
        if source == MonitorTask.Source.GITHUB:
            self.require_field("owner", "GitHub 任务必须填写 Owner。")
            self.require_field("repo", "GitHub 任务必须填写仓库名。")
        elif source == MonitorTask.Source.GITLAB:
            self.normalize_field(
                "gitlab_api_url", normalize_gitlab_api_url, "请填写有效的 GitLab HTTPS 实例或 API v4 地址。",
                default=GITLAB_COM_API,
            )
            self.normalize_field("gitlab_project", normalize_gitlab_project, "请填写有效的 GitLab 项目 ID 或完整路径。")
        else:
            if Detection.Kind.RELEASE in checks:
                self.add_error("checks", "通用 Git 仅支持 Commit 和 Tag。")
            self.validate_git_configuration()
        return cleaned

    def require_field(self, field, error):
        if field in self.cleaned_data and not self.cleaned_data[field]:
            self.add_error(field, error)

    def require_reference(self, credential_field, env_field, error):
        if credential_field in self.cleaned_data and not self.cleaned_data[credential_field]:
            self.require_field(env_field, error)

    def normalize_field(self, field, normalize, error, *, default=""):
        if field not in self.cleaned_data:
            return None
        try:
            value = normalize(self.cleaned_data[field] or default)
        except ValueError:
            self.add_error(field, error)
            return None
        self.cleaned_data[field] = value
        return value

    def validate_git_configuration(self):
        remote = self.normalize_field("git_remote_url", normalize_git_remote, "请填写有效的 HTTPS 或 SSH Git 仓库地址。")
        if remote is None or "git_auth" not in self.cleaned_data:
            return
        auth = self.cleaned_data["git_auth"]
        kinds = MonitorTask.GitAuth
        if git_transport(remote) == "https":
            if auth == kinds.HTTPS_TOKEN:
                self.require_reference("git_username_credential", "git_username_env", "请选择用户名凭据或填写环境变量名。")
                self.require_reference("token_credential", "token_env", "请选择 Token 凭据或填写环境变量名。")
            elif auth != kinds.ANONYMOUS:
                self.add_error("git_auth", "HTTPS 仓库请选择匿名或 HTTPS Token 认证。")
        elif auth == kinds.SSH_KEY:
            self.require_reference("ssh_key_credential", "ssh_key_env", "请选择 SSH 密钥凭据或填写环境变量名。")
        elif auth != kinds.SSH_AGENT:
            self.add_error("git_auth", "SSH 仓库请选择 SSH agent 或 SSH 密钥文件认证。")

    def version_rules(self):
        cleaned = self.cleaned_data
        directory = cleaned["source"] == MonitorTask.Source.DIRECTORY
        rules = {
            "pattern": cleaned.get("version_pattern", ""),
            "strategy": cleaned.get("version_strategy") or ("all" if directory else "single"),
            "strip_v": cleaned.get("version_strip_v", False),
            "include": cleaned.get("version_include", ""),
            "exclude": cleaned.get("version_exclude", ""),
        }
        if directory:
            rules.update(
                entry_type=cleaned.get("entry_type") or "any",
                entry_include=cleaned.get("entry_include", ""),
                entry_exclude=cleaned.get("entry_exclude", ""),
            )
        return rules

    def detection_rules(self):
        cleaned = self.cleaned_data
        if cleaned["source"] in WEB_SOURCES:
            return {Detection.Kind.VERSION: self.version_rules()}
        release_rules = {"include_prereleases": cleaned["include_prereleases"]}
        if cleaned["source"] == MonitorTask.Source.GITLAB:
            release_rules = {"include": cleaned["release_include"], "exclude": cleaned["release_exclude"]}
        rules = {
            Detection.Kind.COMMIT: {"branch": cleaned["commit_branch"]},
            Detection.Kind.RELEASE: release_rules,
            Detection.Kind.TAG: {"include": cleaned["tag_include"], "exclude": cleaned["tag_exclude"]},
        }
        return {kind: rules[kind] for kind in cleaned["checks"]}


def is_branch_name(branch):
    if branch == "HEAD" or branch.startswith("-") or branch.endswith(".") or ".." in branch or "@{" in branch:
        return False
    if any(ord(char) <= 32 or ord(char) == 127 or char in "~^:?*[\\" for char in branch):
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock") for part in branch.split("/"))


class DetectionInline(admin.TabularInline):
    model = Detection
    extra = 0
    can_delete = False
    show_change_link = True
    fields = readonly_fields = (
        "kind", "enabled", "initialized_at", "last_checked_at", "last_success_at",
        "consecutive_failures", "incident_id", "last_notice", "last_error",
    )

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(MonitorTask)
class MonitorTaskAdmin(TaskConfigAdminMixin, admin.ModelAdmin):
    form = MonitorTaskForm
    inlines = (DetectionInline,)
    list_display = (
        "name", "source", "repository_name", "software_group", "enabled", "active_checks", "status",
        "queue_status", "last_checked_at", "next_check_at", "connection_test_status",
    )
    list_filter = ("source", "enabled", "status")
    search_fields = ("name", "software_group", "owner", "repo", "gitlab_project", "git_remote_url", "web_url")
    filter_horizontal = ("channels",)
    actions = ("enable_tasks", "pause_tasks", "request_checks", "request_connection_tests", "export_task_configs")
    runtime_fields = ("status", "queue_status", "check_requested_at", "last_checked_at", "next_check_at")
    connection_fields = ("connection_test_status", "connection_checked_at", "connection_error")
    readonly_fields = (*runtime_fields, *connection_fields, "extraction_preview", "config_id")
    fieldsets = (
        (None, {"fields": ("name", "software_group", "source", "enabled", "interval_minutes", "config_id")}),
        ("GitHub", {"fields": (("owner", "repo"),)}),
        ("GitLab API", {"fields": ("gitlab_api_url", "gitlab_project")}),
        ("通用 Git", {"fields": ("git_remote_url", "git_auth", "git_username_credential", "git_username_env",
                                "ssh_key_credential", "ssh_key_env")}),
        ("网页与下载目录", {"fields": ("web_url", "version_pattern", "version_strategy", "version_strip_v",
                               "version_include", "version_exclude", "entry_type", "entry_include", "entry_exclude")}),
        ("API 或 HTTPS Token", {"fields": ("token_credential", "token_env", "auth_scope")}),
        ("检测规则", {"fields": (
            "checks", "commit_branch", "include_prereleases", "release_include", "release_exclude",
            "tag_include", "tag_exclude",
        )}),
        ("通知", {"fields": ("channels",)}),
        ("运行故障告警", {"fields": ("failure_alerts_enabled", "failure_threshold")}),
        ("运行状态", {"fields": runtime_fields}),
        ("连接测试", {"fields": connection_fields}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("detections")

    def get_urls(self):
        return [
            path("overview/", self.admin_site.admin_view(self.overview), name="monitoring_overview"),
        ] + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(request, extra_context={
            **(extra_context or {}), "show_monitoring_overview": can_view_overview(request.user),
        })

    def overview(self, request):
        return monitoring_overview(request, self.admin_site)

    def get_inlines(self, request, obj):
        return self.inlines if obj is not None else ()

    def get_fieldsets(self, request, obj=None):
        fields = super().get_fieldsets(request, obj)
        if obj is not None and obj.source in WEB_SOURCES:
            return (*fields, ("提取预览", {"fields": ("extraction_preview",)}))
        return fields

    @admin.display(description="监控目标")
    def repository_name(self, obj):
        return obj.repository

    @admin.display(description="启用的检测项", empty_value="—")
    def active_checks(self, obj):
        return ", ".join(item.get_kind_display() for item in obj.detections.all() if item.enabled) or None

    @admin.display(description="排队状态", ordering="check_requested_at", empty_value="—")
    def queue_status(self, obj):
        return "已排队" if obj.check_requested_at is not None else None

    @admin.display(description="连接测试")
    def connection_test_status(self, obj):
        if obj is None:
            return "尚未执行"
        if obj.connection_requested_at is not None:
            return "已排队"
        return obj.get_connection_status_display()

    @admin.display(description="最近提取预览", empty_value="—")
    def extraction_preview(self, obj):
        preview = obj.connection_preview or {}
        if not preview:
            return None
        counts = format_html_join(
            "、", "{} {}", ((label, preview.get(key, "—")) for label, key in (
                ("原始匹配", "matches"), ("有效版本", "valid"), ("筛选后", "eligible"), ("归并后", "merged"),
            )),
        )
        samples = format_html_join(
            "", "<li>{} → {}<br>{}</li>",
            ((sample.get("raw", ""), sample.get("version", ""), sample.get("url", ""))
             for sample in preview.get("samples", [])),
        )
        selected = format_html_join(
            "", "<li>{}{}</li>", (
                (entry["version"], format_html_join("", "<div>{}</div>", ((url,) for url in entry.get("links", []))))
                for entry in preview.get("selected", [])
            ),
        )
        notices = []
        if preview.get("valid") and preview.get("eligible") == 0:
            notices.append("无符合条件版本")
        if preview.get("truncated"):
            notices.append("预览仅展示部分样例")
        return format_html(
            "<p>HTTP 请求{}<br>{}<br>{}</p><p>匹配样例</p><ul>{}</ul>"
            "<p>选中版本 {} 个</p><ul>{}</ul><p>{}</p>",
            "成功" if preview.get("request_ok") else "失败", preview.get("final_url") or "—", counts, samples,
            preview.get("selected_count", 0), selected, "。".join(notices),
        )

    def save_model(self, request, obj, form, change):
        save_task_configuration(obj, form.detection_rules())

    def has_delete_permission(self, request, obj=None):
        return False

    def has_operate_permission(self, request):
        return self.has_change_permission(request) or request.user.has_perm("monitoring.operate_monitortask")

    @admin.action(description="启用所选任务", permissions=["operate"])
    def enable_tasks(self, request, queryset):
        count = set_tasks_enabled(list(queryset.values_list("pk", flat=True)), enabled=True)
        self.message_user(request, f"已启用 {count} 个任务。", messages.SUCCESS)

    @admin.action(description="暂停所选任务", permissions=["operate"])
    def pause_tasks(self, request, queryset):
        count = set_tasks_enabled(list(queryset.values_list("pk", flat=True)), enabled=False)
        self.message_user(request, f"已暂停 {count} 个任务。", messages.SUCCESS)

    @admin.action(description="立即检查所选任务（加入队列）", permissions=["operate"])
    def request_checks(self, request, queryset):
        count = queue_checks(list(queryset.values_list("pk", flat=True)))
        if count:
            self.message_user(request, f"{count} 个任务已排队。", messages.SUCCESS)
        else:
            self.message_user(request, "没有启用的任务可以排队检查。", messages.WARNING)

    @admin.action(description="测试连接／提取预览（加入队列）", permissions=["operate"])
    def request_connection_tests(self, request, queryset):
        count = queue_connection_tests(list(queryset.values_list("pk", flat=True)))
        if count:
            self.message_user(request, f"{count} 个任务的连接测试已排队。", messages.SUCCESS)


class ReadOnlyAdmin(admin.ModelAdmin):
    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.concrete_fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Detection)
class DetectionAdmin(ReadOnlyAdmin):
    list_display = (
        "task", "kind", "enabled", "initialized_at", "last_checked_at", "last_success_at",
        "consecutive_failures", "incident_id", "last_notice", "error_category", "last_error",
    )
    list_select_related = ("task",)
    list_filter = ("kind", "enabled", "error_category")
    search_fields = ("task__name", "task__owner", "task__repo")
    actions = ("rebaseline",)

    def has_rebaseline_permission(self, request):
        return request.user.has_perm("monitoring.change_monitortask")

    @admin.action(description="重建所选检测项的基线", permissions=["rebaseline"])
    def rebaseline(self, request, queryset):
        count = rebaseline_detections(list(queryset.values_list("pk", flat=True)))
        self.message_user(request, f"已重置 {count} 个检测项。下次检查将建立新基线。", messages.SUCCESS)


@admin.register(ObservedObject)
class ObservedObjectAdmin(ReadOnlyAdmin):
    list_display = ("detection", "generation", "key", "value", "upstream_at", "first_seen_at", "last_seen_at")
    list_select_related = ("detection__task",)
    list_filter = ("detection__kind",)
    search_fields = ("key", "value", "detection__task__name")
    ordering = ("-last_seen_at",)


@admin.register(UpdateEvent)
class UpdateEventAdmin(ReadOnlyAdmin):
    list_display = (
        "task_name", "source", "repository", "kind", "event_type", "incident_id", "old_value", "new_value",
        "discovered_at", "upstream_at",
    )
    list_filter = ("source", "kind", "event_type", "discovered_at")
    search_fields = ("task_name", "repository", "old_value", "new_value")
    ordering = ("-discovered_at",)


class WebhookChannelForm(forms.ModelForm):
    class Meta:
        model = WebhookChannel
        fields = (
            "name", "alias", "kind", "enabled", "url_credential", "url_env", "signing_credential", "signing_secret_env",
            "bot_token_credential", "bot_token_env", "chat_id", "message_thread_id", "message_prefix",
        )
        help_texts = {
            "alias": "用于任务配置的导入和导出。",
            "url_env": "未选择地址凭据时，使用此环境变量名。",
            "signing_secret_env": "飞书／Lark 可选。未选择签名密钥凭据时，使用此环境变量名。",
            "bot_token_env": "Telegram 未选择 Bot Token 凭据时，使用此环境变量名。",
            "chat_id": "填写数字聊天 ID 或 @username。群组数字 ID 可为负数。",
            "message_thread_id": "填写正整数话题 ID，留空使用默认话题。",
            "message_prefix": "飞书／Lark 可选。机器人配置关键词时，可将关键词作为文本前缀。",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in ("alias", "kind"):
            if field in self.fields:
                self.fields[field].required = False
        kind = CredentialReference.Kind
        filter_credential_choices(
            self, url_credential=kind.WEBHOOK, signing_credential=kind.SIGNING_SECRET, bot_token_credential=kind.BOT_TOKEN,
        )

    def clean(self):
        cleaned = super().clean()
        if "alias" in cleaned:
            cleaned["alias"] = cleaned["alias"] or self.instance.alias
        if "kind" not in cleaned:
            return cleaned
        kind = cleaned["kind"] or self.instance.kind
        cleaned["kind"] = kind
        if kind == WebhookChannel.Kind.TELEGRAM:
            if "chat_id" in cleaned:
                try:
                    cleaned["chat_id"] = normalize_telegram_chat_id(cleaned["chat_id"])
                except ValueError as error:
                    self.add_error("chat_id", str(error))
            if "bot_token_credential" in cleaned and "bot_token_env" in cleaned:
                if not (cleaned["bot_token_credential"] or cleaned["bot_token_env"]):
                    self.add_error("bot_token_env", "请选择 Bot Token 凭据或填写环境变量名。")
        elif "url_credential" in cleaned and "url_env" in cleaned:
            if not (cleaned["url_credential"] or cleaned["url_env"]):
                self.add_error("url_env", "请选择地址凭据或填写环境变量名。")
        return cleaned

    def _post_clean(self):
        super()._post_clean()
        if self.instance.pk is not None and not self.errors:
            existing = WebhookChannel.objects.get(pk=self.instance.pk)
            try:
                validate_channel_target_change(existing, self.instance)
            except ValidationError as error:
                self.add_error(None, error)


@admin.register(WebhookChannel)
class WebhookChannelAdmin(admin.ModelAdmin):
    form = WebhookChannelForm
    list_display = ("name", "alias", "kind", "enabled", "updated_at")
    list_filter = ("kind", "enabled")
    search_fields = ("name", "alias")
    actions = ("queue_test_messages",)
    fieldsets = (
        (None, {"fields": ("name", "alias", "kind", "enabled")}),
        ("通用 Webhook 与飞书／Lark", {"fields": ("url_credential", "url_env")}),
        ("飞书／Lark", {"fields": ("signing_credential", "signing_secret_env", "message_prefix")}),
        ("Telegram", {"fields": ("bot_token_credential", "bot_token_env", "chat_id", "message_thread_id")}),
    )

    def save_model(self, request, obj, form, change):
        save_channel_configuration(obj)

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="发送测试通知（加入队列）", permissions=["change"])
    def queue_test_messages(self, request, queryset):
        count = 0
        for channel_id in queryset.values_list("pk", flat=True):
            if enqueue_test(channel_id) is not None:
                count += 1
        if count:
            self.message_user(request, f"{count} 条测试通知已排队。", messages.SUCCESS)
        else:
            self.message_user(request, "没有可发送测试通知的通道。", messages.WARNING)


class CredentialReferenceForm(forms.ModelForm):
    class Meta:
        model = CredentialReference
        fields = ("alias", "kind", "env_name", "description")
        help_texts = {"env_name": "只填写 worker 环境中的变量名。实际值由 worker 在执行时读取。"}

    def _post_clean(self):
        super()._post_clean()
        if self.instance.pk is not None and not self.errors:
            existing = CredentialReference.objects.get(pk=self.instance.pk)
            try:
                validate_credential_change(existing, self.instance)
            except ValidationError as error:
                self.add_error(None, error)


@admin.register(CredentialReference)
class CredentialReferenceAdmin(admin.ModelAdmin):
    form = CredentialReferenceForm
    list_display = ("alias", "kind", "env_name", "description")
    list_filter = ("kind",)
    search_fields = ("alias", "env_name")

    def save_model(self, request, obj, form, change):
        save_credential_configuration(obj)


@admin.register(Delivery)
class DeliveryAdmin(ReadOnlyAdmin):
    list_display = (
        "id", "event", "channel", "status", "attempts", "manual_retries", "next_attempt_at",
        "response_status", "last_error", "updated_at",
    )
    list_filter = ("status", "channel")
    list_select_related = ("event", "channel")
    ordering = ("-created_at",)
    actions = ("queue_failed_deliveries",)

    def has_retry_permission(self, request):
        return request.user.has_perm("monitoring.retry_delivery") or request.user.has_perm("monitoring.change_delivery")

    @admin.action(description="排队补发失败的通知", permissions=["retry"])
    def queue_failed_deliveries(self, request, queryset):
        count = retry_failed(list(queryset.values_list("pk", flat=True)))
        if count:
            self.message_user(request, f"{count} 条失败通知已排队补发。", messages.SUCCESS)
        else:
            self.message_user(request, "所选记录中没有可补发的失败通知。", messages.WARNING)


@admin.register(WorkerHeartbeat)
class WorkerHeartbeatAdmin(ReadOnlyAdmin):
    list_display = ("last_seen_at", "last_check_at")


admin.site.site_header = "Release Sentinel"
admin.site.site_title = "Release Sentinel"
