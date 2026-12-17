from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected as django_delete_selected
from django.contrib.admin.utils import display_for_field, flatten, unquote
from django.contrib.admin.views.autocomplete import AutocompleteJsonView
from django.contrib.admin.widgets import AutocompleteSelectMultiple
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import Http404, HttpResponseBadRequest, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import formats, timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html, format_html_join
from django.utils.text import Truncator
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST
from unfold import widgets as unfold_widgets
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import display
from unfold.widgets import UnfoldAdminTextInputWidget, UnfoldAdminTextareaWidget

from sentinel.admin_labels import SOURCE_LABELS
from sentinel.presentation_time import local_timestamp
from sentinel.system_settings.models import ProxyServer

from .channel_config import (
    channel_bark_device_key, channel_dingtalk_app_secret, normalize_bark_icon_url, normalize_bark_server_url,
    valid_native_channel_secret,
)
from .configuration import (
    GITHUB_RELEASE_NOTIFICATION_FIELDS,
    RELEASE_EMPHASIS_FIELDS,
    clear_default_channels,
    queue_checks,
    queue_connection_tests,
    rebaseline_detections,
    save_channel_configuration,
    save_credential_configuration,
    save_task_configuration,
    set_default_channel,
    set_tasks_enabled,
    task_status,
    validate_channel_target_change,
    validate_credential_change,
)
from .credentials import (
    MANAGED_FIELDS,
    decrypt_secret,
    encrypt_managed_credential,
    encrypt_secret,
    read_access_credential,
    read_managed_credential,
)
from .delivery import ACTIVE_STATUSES, enqueue_test, retry_failed
from .git_remote import git_transport, normalize_git_remote
from .github_rate_limits import github_rate_deferral
from .models import (
    DINGTALK_STANDARD_CARD,
    CredentialReference,
    Delivery,
    Detection,
    MonitorTask,
    ObservedObject,
    QueueRecord,
    ReleaseSummary,
    UpdateEvent,
    WebhookChannel,
    WorkerHeartbeat,
)
from .notifiers import (
    channel_bot_token,
    channel_signing_secret,
    channel_webhook_address,
    normalize_telegram_bot_token,
    normalize_telegram_chat_id,
    normalize_webhook_url,
)
from .ops_overview import can_view_overview, monitoring_overview
from .pattern_filters import serialize_patterns
from .registry_config import (
    DEFAULT_NPM_REGISTRY,
    normalize_docker_repository,
    normalize_docker_username,
    normalize_maven_coordinate,
    normalize_npm_name,
    normalize_npm_registry,
    normalize_pypi_name,
    normalize_registry_rules,
    normalize_registry_token,
)
from .release_emphasis import DEFAULT_KEYWORDS, GROUP_LABELS, normalize_emphasis_keywords
from .source_config import (
    GITHUB_RELEASE_DEFAULT_SCAN_PAGES,
    GITHUB_RELEASE_MAX_SCAN_PAGES,
    GITLAB_COM_API,
    github_release_scan_pages,
    normalize_gitlab_api_url,
    normalize_gitlab_project,
    normalize_web_url,
)
from .source_errors import SourceError
from .task_config_admin import TaskConfigAdminMixin
from .web_versions import MAX_PATTERN_LENGTH, validate_version_rules


WEB_SOURCES = {MonitorTask.Source.WEB, MonitorTask.Source.DIRECTORY}
CONDITIONAL_PREFIX = "show-for-"
API_SOURCES = MonitorTask.RELEASE_SOURCES
RELEASE_SOURCE_GROUPS = tuple((source, "release") for source in API_SOURCES)
REPOSITORY_SOURCES = (*API_SOURCES, "git")
TASK_WEB_GROUP = ("web",), ("directory",)
RELEASE_NOTIFICATION_MARKER = "release_notification_fields_present"
FIRST_CHECK_NOTIFICATION_MARKER = "first_check_notification_field_present"
EMPHASIS_GROUP_FIELDS = {f"emphasis_{group}": group for group in GROUP_LABELS}
REGISTRY_LABELS = {
    "docker": {"target": "Docker Hub 镜像仓库", "mode": "新 Tag", "tag": "目标 Tag",
               "auth": "用户名 + Personal Access Token", "token": "Personal Access Token",
               "mode_help": "新 Tag 模式首轮可通知当前最高版本，之后只记录新名称。跟踪已有 Tag 的镜像内容变化请选择指定 Tag。"},
    "pypi": {"target": "Python 包名", "prereleases": "包含预发布和开发版"},
    "npm": {"target": "npm 包名", "mode": "新版本", "tag": "dist-tag 名称",
            "auth": "Bearer Token", "token": "Bearer Token", "prereleases": "包含预发布版本",
            "mode_help": "新版本模式首轮可通知最新的匹配版本，之后检测新增版本。要跟踪标签当前指向的版本，请选择 dist-tag。"},
    "maven": {"target": "artifactId"},
}
REGISTRY_SOURCE_GROUPS = tuple((source,) for source in REGISTRY_LABELS)
REGISTRY_AUTH_GROUPS = (("docker",), ("npm",))
REGISTRY_MODE_CHOICES = (("new", "新版本"), ("digest", "指定 Tag 的镜像更新"), ("dist_tag", "dist-tag 指向变化"))

TASK_FIELDSETS = (
    ("基本信息", {"fields": ("name", "software_group", "source", "enabled")}),
    ("数据源配置", {"fields": (
        "github_url", "gitlab_api_url", "gitlab_project", "api_access", "git_remote_url", "git_auth",
        "git_username_credential", "token_credential", "ssh_key_credential", "web_url",
        "maven_group", "registry_target", "registry_url", "registry_auth", "registry_username", "registry_token",
    )}),
    ("检测规则", {"fields": (
        "checks", "commit_branch", "github_release_scan_pages", "include_prereleases", *GITHUB_RELEASE_NOTIFICATION_FIELDS,
        "release_include", "release_exclude", "tag_include", "tag_exclude",
        "entry_type", "version_pattern", "entry_include", "entry_exclude", "version_strategy", "version_strip_v",
        "version_include", "version_exclude", "registry_mode", "registry_tag", "registry_include", "registry_exclude",
        "registry_include_prereleases", "registry_include_yanked",
    )}),
    ("检查与网络", {"fields": ("interval_minutes", "proxy", "auth_scope")}),
    ("通知与故障告警", {"fields": (
        "channels", "notify_on_first_check", "failure_alerts_enabled", "failure_threshold",
    )}),
    ("发布告警强调", {"fields": ("emphasis_enabled", *EMPHASIS_GROUP_FIELDS), "classes": ("release-emphasis-settings",)}),
    ("AI 摘要", {"fields": ("release_summary_enabled", "release_summary_provider"),
                 "classes": ("release-summary-settings",)}),
)
TASK_FIELD_CONDITIONS = {
    "github_url": (("github",),),
    "gitlab_api_url": (("gitlab",),),
    "gitlab_project": (("gitlab",),),
    "api_access": (("github",), ("gitlab",)),
    "git_remote_url": (("git",),),
    "git_auth": (("git",),),
    "git_username_credential": (("git", "https_token"),),
    "token_credential": (("github", "token"), ("gitlab", "token"), ("git", "https_token")),
    "ssh_key_credential": (("git", "ssh_key"),),
    "checks": tuple((source,) for source in REPOSITORY_SOURCES),
    "commit_branch": (("commit",),),
    **dict.fromkeys(("github_release_scan_pages", "include_prereleases", *GITHUB_RELEASE_NOTIFICATION_FIELDS),
                   (("github", "release"),)),
    **dict.fromkeys(("release_include", "release_exclude"), RELEASE_SOURCE_GROUPS),
    "tag_include": (("tag",),),
    "tag_exclude": (("tag",),),
    **dict.fromkeys(("entry_type", "entry_include", "entry_exclude"), (("directory",),)),
    **dict.fromkeys((
        "web_url", "version_pattern", "version_strategy", "version_strip_v", "version_include", "version_exclude",
    ), TASK_WEB_GROUP),
    "registry_target": REGISTRY_SOURCE_GROUPS,
    "maven_group": (("maven",),),
    "registry_url": (("npm",),),
    "registry_auth": REGISTRY_AUTH_GROUPS,
    "registry_username": (("docker", "registry-token"),),
    "registry_token": (("docker", "registry-token"), ("npm", "registry-token")),
    "registry_mode": REGISTRY_AUTH_GROUPS,
    "registry_tag": (("docker", "digest"), ("npm", "dist_tag")),
    **dict.fromkeys(("registry_include", "registry_exclude"), tuple((source, "new") for source in REGISTRY_LABELS)),
    "registry_include_prereleases": (("pypi", "new"), ("npm", "new")),
    "registry_include_yanked": (("pypi", "new"),),
    "extraction_preview": (*TASK_WEB_GROUP, *REGISTRY_SOURCE_GROUPS),
    "auth_scope": (("github", "token"), ("gitlab", "token"), ("github", "legacy"), ("gitlab", "legacy")),
    "notify_on_first_check": (
        *RELEASE_SOURCE_GROUPS,
        ("commit",), ("tag",), *TASK_WEB_GROUP, *REGISTRY_SOURCE_GROUPS,
    ),
    "failure_threshold": (("failure-alerts",),),
    "emphasis_enabled": RELEASE_SOURCE_GROUPS,
    **dict.fromkeys(EMPHASIS_GROUP_FIELDS, tuple((*group, "release-emphasis") for group in RELEASE_SOURCE_GROUPS)),
    "release_summary_enabled": RELEASE_SOURCE_GROUPS,
    "release_summary_provider": tuple((*group, "release-summary") for group in RELEASE_SOURCE_GROUPS),
}


def inactive_configuration_fields(fieldsets, *active_groups):
    active_classes = {f"{CONDITIONAL_PREFIX}{group}" for group in active_groups}
    for _, options in fieldsets:
        conditions = {name for name in options.get("classes", ()) if name.startswith(CONDITIONAL_PREFIX)}
        if conditions and not conditions & active_classes:
            yield from flatten(options["fields"])


def preserve_hidden_fields(form, fieldsets, *active_groups):
    preserve_omitted_fields(form, inactive_configuration_fields(fieldsets, *active_groups))


def preserve_omitted_fields(form, fields):
    if form.instance.pk is None:
        return
    model_fields = {field.name for field in form.instance._meta.concrete_fields}
    for field in fields:
        if field in model_fields and field in form.cleaned_data and form.add_prefix(field) not in form.data:
            form.cleaned_data[field] = getattr(form.instance, field)


class ConditionalFieldsAdminMixin:
    change_form_template = "admin/monitoring/conditional_change_form.html"
    conditional_primary = None
    conditional_secondary = None
    conditional_choices = {}

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        form = context["adminform"].form

        def selection(name):
            return {"name": name, "fallback": getattr(form.instance, name)}

        context["conditional_fields"] = {
            "form": f"{self.model._meta.model_name}_form",
            "prefix": CONDITIONAL_PREFIX,
            "primary": selection(self.conditional_primary),
            "secondary": selection(self.conditional_secondary) if self.conditional_secondary else None,
            "choices": self.conditional_choices,
        }
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)


class ConfigurationDeletionAdminMixin:
    @admin.action(permissions=["delete"], description=django_delete_selected.short_description)
    def delete_selected(self, request, queryset):
        with transaction.atomic(using=queryset.db):
            return django_delete_selected(self, request, queryset)


def filter_credential_choices(form, **fields):
    for field, kinds in fields.items():
        if field in form.fields:
            if isinstance(kinds, str):
                kinds = (kinds,)
            form.fields[field].queryset = CredentialReference.objects.filter(kind__in=kinds).order_by("name", "alias")


def notification_channel_label(channel):
    state = "已启用" if channel.enabled else "已停用"
    default = " · 全局默认" if channel.is_default else ""
    return f"{channel.name} · {channel.get_kind_display()} · {state}{default}"


class NotificationChannelAutocomplete(AutocompleteSelectMultiple):
    url_name = "%s:monitoring_notification_channel_choices"

    def build_attrs(self, base_attrs, extra_attrs=None):
        attrs = super().build_attrs(base_attrs, extra_attrs=extra_attrs)
        attrs["class"] = f'{attrs["class"]} unfold-admin-autocomplete'
        attrs["data-placeholder"] = "不发送通知"
        return attrs

    def optgroups(self, name, value, attrs=None):
        # An invalid selected ID can reach the widget when the form is re-rendered with errors.
        pks = []
        for raw in value:
            try:
                pk = int(raw)
            except (TypeError, ValueError):
                continue
            if 0 < pk < 2**63:
                pks.append(str(pk))
        return super().optgroups(name, pks, attrs)


class NotificationChannelAutocompleteView(AutocompleteJsonView):
    def process_request(self, request):
        term, model_admin, source_field, to_field_name = super().process_request(request)
        if source_field is not MonitorTask._meta.get_field("channels"):
            raise PermissionDenied
        return term, model_admin, source_field, to_field_name

    def has_perm(self, request):
        task_admin = self.admin_site.get_model_admin(MonitorTask)
        return super().has_perm(request) and (
            task_admin.has_add_permission(request) or task_admin.has_change_permission(request)
        )

    def get_queryset(self):
        return super().get_queryset().filter(enabled=True)

    def serialize_result(self, obj, to_field_name):
        result = super().serialize_result(obj, to_field_name)
        result["text"] = notification_channel_label(obj)
        return result


class PatternListFormField(forms.CharField):
    def __init__(self, **kwargs):
        super().__init__(required=False, widget=UnfoldAdminTextareaWidget(attrs={"rows": 3}), **kwargs)

    def prepare_value(self, value):
        return "\n".join(value) if isinstance(value, list) else value

    def clean(self, value):
        # API and JSON import supply lists directly. Only the textarea uses line breaks.
        if not isinstance(value, list):
            text = super().clean(value)
            value = [line.strip() for line in text.splitlines() if line.strip()]
        try:
            return serialize_patterns(value, self.label)
        except ValueError as error:
            raise ValidationError(str(error)) from None


class MonitorTaskForm(forms.ModelForm):
    legacy_references = {
        "token_credential": "token_env", "git_username_credential": "git_username_env", "ssh_key_credential": "ssh_key_env",
    }
    github_url = forms.CharField(
        label="GitHub 仓库链接", max_length=2048, required=False,
        widget=forms.TextInput(attrs={"inputmode": "url", "placeholder": "https://github.com/owner/repo"}),
        help_text="粘贴仓库首页或 HTTPS 克隆链接，格式为 https://github.com/owner/repository。",
    )
    api_access = forms.ChoiceField(label="访问方式", required=False, choices=(
        ("anonymous", "匿名访问"), ("token", "使用 API Token"),
    ))
    checks = forms.MultipleChoiceField(
        label="仓库检测项", choices=[(kind, label) for kind, label in Detection.Kind.choices
                                   if kind != Detection.Kind.VERSION],
        widget=forms.CheckboxSelectMultiple, required=False,
    )
    commit_branch = forms.CharField(
        label="Commit 分支", max_length=255, required=False, strip=False,
        help_text="启用 Commit 时请填写分支名，例如 release/1.x。修改分支后，Commit 将建立新基线。",
    )
    github_release_scan_pages = forms.IntegerField(
        label="GitHub Release 最大扫描页数", required=False, initial=GITHUB_RELEASE_DEFAULT_SCAN_PAGES,
        min_value=1, max_value=GITHUB_RELEASE_MAX_SCAN_PAGES, widget=unfold_widgets.UnfoldAdminIntegerFieldWidget,
        help_text=f"每次从第一页开始扫描，每页最多 100 条。留空使用默认 {GITHUB_RELEASE_DEFAULT_SCAN_PAGES} 页。",
    )
    include_prereleases = forms.BooleanField(label="GitHub 包含预发布", required=False)
    notify_release_title = forms.BooleanField(label="通知中显示 Release 标题", required=False, initial=True)
    notify_release_notes = forms.BooleanField(label="通知中显示 Release notes", required=False, initial=True)
    emphasis_enabled = forms.BooleanField(
        label="启用强调模式", required=False, initial=False,
        help_text="按完整 Release Notes 和关键词为通知分级，匹配不区分大小写。每行一个词组，清空一组可停用该组。",
    )
    emphasis_keywords = forms.JSONField(required=False, widget=forms.HiddenInput)
    for field, group in EMPHASIS_GROUP_FIELDS.items():
        locals()[field] = forms.CharField(label=GROUP_LABELS[group], required=False, widget=forms.Textarea(attrs={"rows": 3}))
    del field, group
    release_include = PatternListFormField(
        label="Release 包含模式", help_text="每行一个 glob，区分大小写。匹配任一项即可，留空包含全部标签。",
    )
    release_exclude = PatternListFormField(
        label="Release 排除模式", help_text="每行一个 glob，区分大小写。排除优先，例如 *-rc* 和 *-beta* 分两行填写。",
    )
    tag_include = PatternListFormField(
        label="Tag 包含模式", help_text="每行一个 glob，区分大小写。匹配任一项即可，留空包含全部标签。",
    )
    tag_exclude = PatternListFormField(
        label="Tag 排除模式", help_text="每行一个 glob，区分大小写。排除优先，例如 *-rc* 和 *-beta* 分两行填写。",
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
    version_include = PatternListFormField(
        label="版本包含模式", help_text="每行一个区分大小写的 glob，作用于规范化版本；留空匹配全部。",
    )
    version_exclude = PatternListFormField(
        label="版本排除模式", help_text="每行一个 glob，区分大小写。排除优先，例如 *-rc* 和 *-beta* 分两行填写。",
    )
    entry_type = forms.ChoiceField(
        label="目录条目类型", required=False,
        choices=(("", "默认 · 文件和目录"), ("any", "文件和目录"), ("file", "仅文件"), ("directory", "仅目录")),
    )
    entry_include = PatternListFormField(
        label="目录条目包含模式", help_text="每行一个区分大小写的 glob，作用于解码后的条目名称。",
    )
    entry_exclude = PatternListFormField(
        label="目录条目排除模式", help_text="每行一个 glob，区分大小写。排除优先，例如 *-rc* 和 *-beta* 分两行填写。",
    )
    registry_mode = forms.ChoiceField(
        label="监控模式", choices=REGISTRY_MODE_CHOICES, initial="new", required=False,
        help_text="按集合新增或标签指向变化选择监控模式。",
    )
    registry_tag = forms.CharField(label="标签", max_length=255, initial="latest", required=False)
    registry_include = PatternListFormField(
        label="名称包含模式", help_text="每行一个 glob，区分大小写。匹配任一项即可，留空匹配全部。",
    )
    registry_exclude = PatternListFormField(
        label="名称排除模式", help_text="每行一个 glob，区分大小写。排除优先，例如 *-rc* 和 *-beta* 分两行填写。",
    )
    registry_include_prereleases = forms.BooleanField(label="包含预发布版本", required=False)
    registry_include_yanked = forms.BooleanField(label="包含已撤回版本", required=False)
    registry_token = forms.CharField(
        label="访问令牌", max_length=4096, required=False, strip=False,
        widget=forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false", "autocapitalize": "off"}),
    )

    class Meta:
        model = MonitorTask
        fields = (
            "name", "software_group", "source", "owner", "repo", "gitlab_api_url", "gitlab_project",
            "git_remote_url", "git_auth", "git_username_env", "ssh_key_env", "web_url", "enabled", "interval_minutes",
            "token_env", "auth_scope", "channels", "token_credential", "git_username_credential", "ssh_key_credential",
            "failure_alerts_enabled", "failure_threshold", "proxy", "registry_target", "maven_group", "registry_url",
            "registry_auth", "registry_username", "release_summary_enabled", "release_summary_provider",
            "notify_on_first_check",
        )
        help_texts = {
            "channels": "新建任务会预选默认通道，可增加、取消或清空。清空后仍执行监控并保存历史，但不为后续事件生成通知投递。",
            "gitlab_api_url": "留空使用 GitLab.com。自建实例可填写 https://gitlab.example.org/team。",
            "gitlab_project": "填写数字项目 ID 或完整项目路径，例如 group/subgroup/project。",
            "git_remote_url": "支持 HTTPS、ssh:// 和 git@host:group/project.git 形式。",
            "web_url": "填写静态网页或下载目录索引的 HTTP 或 HTTPS URL。",
            "token_credential": "通用 Git 使用账号密码凭据时可留空。",
            "auth_scope": "高级设置。同一 API Token 的访问权限改变时，可更新此标记以使用新的请求缓存。",
            "proxy": "仅用于此任务访问数据源，覆盖正式检查、连接测试和提取预览。",
            "registry_url": f"留空使用 {DEFAULT_NPM_REGISTRY}。支持兼容 Registry 的地址与路径前缀。",
            "release_summary_enabled": "为新发现的 GitHub 或 GitLab Release 生成中文摘要。",
            "release_summary_provider": "使用此接入配置的模型和代理。",
        }
        labels = {
            "gitlab_api_url": "GitLab 实例地址", "token_credential": "API Token 凭据",
            "git_username_credential": "通用账号密码或用户名凭据", "ssh_key_credential": "SSH 密钥凭据",
        }

    def __init__(self, *args, allow_empty_checks=False, allow_disabled_channel_bindings=False,
                 allow_missing_registry_token=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.allow_empty_checks = allow_empty_checks
        self.allow_disabled_channel_bindings = allow_disabled_channel_bindings
        self.allow_missing_registry_token = allow_missing_registry_token
        self.admin_configuration = "token_env" not in self.fields
        if self.admin_configuration:
            widget_types = {
                forms.TextInput: unfold_widgets.UnfoldAdminTextInputWidget,
                forms.Textarea: unfold_widgets.UnfoldAdminTextareaWidget,
                forms.Select: unfold_widgets.UnfoldAdminSelectWidget,
                forms.CheckboxInput: unfold_widgets.UnfoldBooleanWidget,
                forms.CheckboxSelectMultiple: unfold_widgets.UnfoldAdminCheckboxSelectMultipleWidget,
            }
            for field in self.fields.values():
                if widget := widget_types.get(type(field.widget)):
                    field.widget = widget(attrs=field.widget.attrs)
                    if isinstance(field, forms.ChoiceField):
                        field.widget.choices = field.choices
        if source := self.fields.get("source"):
            source.choices = [(value, SOURCE_LABELS.get(value, label)) for value, label in source.choices]
        self.setup_api_access()
        for field, old_field in self.legacy_references.items():
            if (
                field in self.fields and old_field not in self.fields
                and getattr(self.instance, old_field) and not getattr(self.instance, f"{field}_id")
            ):
                self.fields[field].help_text = "该任务仍使用旧版认证配置。选择已录入实际值的访问凭据可完成转换。"
        for field in ("source", "git_auth", "failure_threshold", "registry_auth"):
            if field in self.fields:
                self.fields[field].required = False
        kind = CredentialReference.Kind
        filter_credential_choices(
            self, token_credential=kind.TOKEN, git_username_credential=(kind.ACCOUNT, kind.USERNAME),
            ssh_key_credential=kind.SSH_KEY,
        )
        if git_auth := self.fields.get("git_auth"):
            git_auth.choices = [
                (value, {"https_token": "HTTPS 账号密码或 Token", "ssh_key": "SSH 密钥"}.get(value, label))
                for value, label in git_auth.choices
            ]
        if proxy := self.fields.get("proxy"):
            proxy.empty_label = "不使用代理（直连）"
            proxy.queryset = proxy.queryset.filter(Q(enabled=True) | Q(pk=self.instance.proxy_id))
            proxy.error_messages["invalid_choice"] = "请选择已启用的代理，或保留当前绑定的已停用代理。"
        if provider := self.fields.get("release_summary_provider"):
            provider.queryset = provider.queryset.select_related("proxy").filter(
                Q(enabled=True) & (Q(proxy__isnull=True) | Q(proxy__enabled=True))
                | Q(pk=self.instance.release_summary_provider_id)
            )
            provider.error_messages["invalid_choice"] = "请选择可用的 LLM 接入配置。"
        if channel_field := self.fields.get("channels"):
            channel_field.label_from_instance = notification_channel_label
            if self.instance.pk is None and not self.is_bound and "channels" not in self.initial:
                channel_id = WebhookChannel.objects.filter(is_default=True, enabled=True).values_list("pk", flat=True).first()
                if channel_id is not None:
                    self.initial["channels"] = [channel_id]
        self.setup_detection_initials()
        self.setup_release_emphasis_initials()
        self.setup_registry_token_initial()
        state = self.task_configuration_state()
        self.inactive_task_fields = [name for name, groups in TASK_FIELD_CONDITIONS.items()
                                     if not any(state.issuperset(group) for group in groups)]
        self.update_source_labels(state)
        if self.admin_configuration and "failure_threshold" in self.fields:
            self.fields["failure_threshold"].required = "failure-alerts" in state
        if self.is_bound and self.admin_configuration:
            self.data = self.data.copy()
            self.data.pop(self.add_prefix("emphasis_keywords"), None)
            for field in self.inactive_task_fields:
                self.data.pop(self.add_prefix(field), None)
            if self.add_prefix("proxy") not in self.data and self.instance.proxy_id is not None:
                self.data[self.add_prefix("proxy")] = str(self.instance.proxy_id)
            first_check_field = self.add_prefix("notify_on_first_check")
            if "notify_on_first_check" in self.fields and (
                "notify_on_first_check" in self.inactive_task_fields
                or (first_check_field not in self.data and self.add_prefix(FIRST_CHECK_NOTIFICATION_MARKER) not in self.data)
            ):
                self.data[first_check_field] = self.instance.notify_on_first_check

    def setup_api_access(self):
        has_legacy_token = bool(self.instance.token_env and not self.instance.token_credential_id)
        mode = "legacy" if has_legacy_token else "token" if self.instance.token_credential_id else "anonymous"
        self.initial.setdefault("api_access", mode)
        field = self.fields.get("api_access")
        if field is not None and has_legacy_token:
            field.choices = [*field.choices, ("legacy", "沿用旧版认证配置")]
        if self.is_bound and self.admin_configuration and field is not None and self.add_prefix("api_access") not in self.data:
            self.data = self.data.copy()
            mode = "token" if self.data.get(self.add_prefix("token_credential")) else "legacy" if has_legacy_token else "anonymous"
            self.data[self.add_prefix("api_access")] = mode

    def task_value(self, field, default=None):
        value = self[field].value() if field in self.fields else self.initial.get(field)
        return default if value in (None, "") else value

    def task_configuration_state(self):
        source = self.task_value("source", self.instance.source)
        state = {source}
        if source in REPOSITORY_SOURCES:
            state.update(self.task_value("checks", []))
        if source in API_SOURCES:
            state.add(self.task_value("api_access", "anonymous"))
        elif source == "git":
            state.add(self.task_value("git_auth", self.instance.git_auth))
        elif source in WEB_SOURCES:
            state.add(self.task_value("version_strategy", "all" if source == "directory" else "single"))
        elif source in REGISTRY_LABELS:
            state.add(self.task_value("registry_mode", "new") if source in ("docker", "npm") else "new")
            if self.task_value("registry_auth", "anonymous") == "token":
                state.add("registry-token")
        if self.task_value("failure_alerts_enabled", self.instance.failure_alerts_enabled):
            state.add("failure-alerts")
        if self.task_value("emphasis_enabled", False):
            state.add("release-emphasis")
        if self.task_value("release_summary_enabled", False):
            state.add("release-summary")
        return state

    def update_source_labels(self, state):
        directory = "directory" in state
        if field := self.fields.get("web_url"):
            field.label = "目录索引 URL" if directory else "页面 URL"
        if field := self.fields.get("version_pattern"):
            field.label = "文件名／目录名的版本提取正则" if directory else "版本提取正则"
        if field := self.fields.get("version_strategy"):
            field.choices = [("", "all · 默认" if directory else "single · 默认"), *list(field.choices)[1:]]
        source = next((source for source in REGISTRY_LABELS if source in state), None)
        labels = REGISTRY_LABELS.get(source, {})
        if field := self.fields.get("registry_target"):
            field.label = labels.get("target", "包或镜像名称")
        if field := self.fields.get("registry_tag"):
            field.label = labels.get("tag", "标签")
        if field := self.fields.get("registry_token"):
            field.label = labels.get("token", "访问令牌")
        if field := self.fields.get("registry_auth"):
            field.choices = [(value, labels.get("auth", label) if value == "token" else label)
                             for value, label in field.choices]
        if field := self.fields.get("registry_mode"):
            field.choices = [(value, labels.get("mode", label) if value == "new" else label)
                             for value, label in field.choices]
            field.help_text = labels.get("mode_help", field.help_text)
        if field := self.fields.get("registry_include_prereleases"):
            field.label = labels.get("prereleases", field.label)

    def setup_detection_initials(self):
        self.saved_release_notification_settings = {}
        if self.instance.pk is None:
            return
        if "github_url" in self.fields:
            self.initial.setdefault("github_url", self.instance.github_repository_url)
        existing = {item.kind: item for item in self.instance.detections.all()}
        self.initial.setdefault("checks", [kind for kind, item in existing.items()
                                          if item.enabled and kind != Detection.Kind.VERSION])
        if commit := existing.get(Detection.Kind.COMMIT):
            self.initial.setdefault("commit_branch", commit.rules.get("branch", ""))
        if release := existing.get(Detection.Kind.RELEASE):
            self.initial.setdefault("include_prereleases", release.rules.get("include_prereleases", False))
            if self.instance.source == MonitorTask.Source.GITHUB and "scan_pages" in release.rules:
                self.initial.setdefault("github_release_scan_pages", github_release_scan_pages(release.rules, allow_legacy=True))
            for option in (*GITHUB_RELEASE_NOTIFICATION_FIELDS, *RELEASE_EMPHASIS_FIELDS):
                if option in release.rules:
                    self.saved_release_notification_settings[option] = release.rules[option]
                    self.initial.setdefault(option, release.rules[option])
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
            if self.instance.is_registry_source:
                for rule in ("mode", "tag", "include", "exclude", "include_prereleases", "include_yanked"):
                    if rule in version.rules:
                        self.initial.setdefault(f"registry_{rule}", version.rules[rule])

    @sensitive_variables()
    def setup_registry_token_initial(self):
        self.initial.pop("registry_token", None)
        if (not self.admin_configuration or self.is_bound or "registry_token" not in self.fields
                or self.instance.source not in ("docker", "npm") or self.instance.registry_auth != "token"):
            return
        field = self.fields["registry_token"]
        if not self.instance.registry_token_encrypted:
            field.help_text = "此任务尚缺访问令牌，请填写后再执行监控。"
            return
        try:
            self.initial["registry_token"] = decrypt_secret(self.instance.registry_token_encrypted)
        except SourceError:
            field.help_text = "已保存的访问令牌无法读取，请重新填写。"

    def setup_release_emphasis_initials(self):
        overrides = self.saved_release_notification_settings.get("emphasis_keywords", {})
        for field, group in EMPHASIS_GROUP_FIELDS.items():
            if field in self.fields:
                self.initial.setdefault(field, "\n".join(overrides.get(group, DEFAULT_KEYWORDS[group])))

    def clean_emphasis_keywords(self):
        value = self.cleaned_data["emphasis_keywords"]
        try:
            return normalize_emphasis_keywords({} if value is None else value)
        except ValueError as error:
            raise ValidationError(str(error)) from None

    def clean_release_emphasis_groups(self):
        cleaned = self.cleaned_data
        overrides = self.saved_release_notification_settings.get("emphasis_keywords", {}).copy()
        for field, group in EMPHASIS_GROUP_FIELDS.items():
            if field not in cleaned or self.add_prefix(field) not in self.data:
                continue
            lines = [line for line in cleaned[field].splitlines() if line.strip()]
            try:
                terms = normalize_emphasis_keywords({group: lines})[group]
            except ValueError as error:
                self.add_error(field, str(error))
                continue
            if terms == list(DEFAULT_KEYWORDS[group]):
                overrides.pop(group, None)
            else:
                overrides[group] = terms
        cleaned["emphasis_keywords"] = overrides

    def clean_channels(self):
        channels = self.cleaned_data["channels"]
        if self.allow_disabled_channel_bindings:
            return channels
        disabled = channels.filter(enabled=False)
        if self.instance.pk is not None:
            disabled = disabled.exclude(pk__in=self.instance.channels.values("pk"))
        if disabled.exists():
            raise ValidationError("不能新增绑定已停用的通知通道。请先启用该通道，或将其从选择中移除。")
        return channels

    @sensitive_variables("cleaned")
    def clean(self):
        cleaned = super().clean()
        if "source" not in cleaned:
            return cleaned
        source = cleaned["source"] or self.instance.source
        cleaned["source"] = source
        if "git_auth" in cleaned:
            cleaned["git_auth"] = cleaned["git_auth"] or self.instance.git_auth
        if self.admin_configuration:
            inactive = set(self.inactive_task_fields)
            inactive.add("software_group")
            access = cleaned.get("api_access")
            clear_token = source in API_SOURCES and access == "anonymous"
            preserve_omitted_fields(self, inactive - {"token_credential"} if clear_token else inactive)
            if clear_token:
                self.instance.token_env = ""
            elif source in API_SOURCES and access == "token":
                self.require_field("token_credential", "请选择 API Token 凭据，或改为匿名访问。")
            for field, old_field in self.legacy_references.items():
                if field not in inactive and cleaned.get(field):
                    setattr(self.instance, old_field, "")
            account = cleaned.get("git_username_credential")
            if source == MonitorTask.Source.GIT and cleaned.get("git_auth") == MonitorTask.GitAuth.HTTPS_TOKEN:
                if account is not None and account.kind == CredentialReference.Kind.ACCOUNT:
                    self.instance.token_env = ""
        if "failure_threshold" in cleaned and cleaned["failure_threshold"] is None:
            cleaned["failure_threshold"] = self.instance.failure_threshold
        self.clean_release_summary(source)
        if source in REGISTRY_LABELS:
            self.clean_registry_configuration(source)
            return cleaned
        if self.instance.is_registry_source and self.admin_configuration:
            cleaned["registry_auth"] = "anonymous"
            cleaned["registry_username"] = ""
            self.instance.registry_token_encrypted = ""
        elif "registry_auth" in cleaned and not cleaned["registry_auth"]:
            cleaned["registry_auth"] = "anonymous"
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
        if self.admin_configuration and source in API_SOURCES and Detection.Kind.RELEASE in checks:
            self.clean_release_emphasis_groups()
        if source == MonitorTask.Source.GITHUB:
            self.clean_github_configuration()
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

    def clean_release_summary(self, source):
        cleaned = self.cleaned_data
        fields = {"release_summary_enabled", "release_summary_provider"}
        if not fields <= cleaned.keys():
            return
        eligible = source in API_SOURCES and Detection.Kind.RELEASE in cleaned.get("checks", ())
        if self.admin_configuration and not eligible:
            # Changing the source or removing Release hides and turns off the summary switch.
            cleaned["release_summary_enabled"] = False
        enabled = cleaned["release_summary_enabled"]
        provider = cleaned["release_summary_provider"]
        if enabled and not eligible:
            self.add_error("release_summary_enabled", "启用 AI 摘要需要 GitHub 或 GitLab 来源和 Release 检测项。")
        if enabled and provider is None:
            self.add_error("release_summary_provider", "启用 AI 摘要时请选择 LLM 接入配置。")
        if provider is not None and (provider.pk != self.instance.release_summary_provider_id or (
            enabled and not self.instance.release_summary_enabled
        )) and not provider.is_available:
            self.add_error("release_summary_provider", "该 LLM 接入配置或其代理已停用。")

    @sensitive_variables()
    def clean_registry_configuration(self, source):
        cleaned = self.cleaned_data
        normalize = {
            "docker": normalize_docker_repository, "pypi": normalize_pypi_name, "npm": normalize_npm_name,
        }.get(source)
        if normalize:
            self.normalize_field("registry_target", normalize, "请填写该来源的有效包名或镜像仓库名称。")
        elif {"maven_group", "registry_target"} <= cleaned.keys():
            try:
                cleaned["maven_group"], cleaned["registry_target"] = normalize_maven_coordinate(
                    cleaned["maven_group"], cleaned["registry_target"],
                )
            except ValueError as error:
                self.add_error(None, str(error))
        if source == "npm":
            self.normalize_field("registry_url", normalize_npm_registry, "请输入有效的 npm Registry 地址。",
                                 default=DEFAULT_NPM_REGISTRY)
        if source != "maven":
            cleaned["maven_group"] = ""
        if source != "npm":
            cleaned["registry_url"] = ""
        self.clean_registry_rules(source)
        self.clean_registry_material(source)

    def clean_registry_rules(self, source):
        cleaned = self.cleaned_data
        mode = cleaned.get("registry_mode") or "new"
        supported = {"docker": ("new", "digest"), "npm": ("new", "dist_tag")}.get(source, ("new",))
        if mode not in supported:
            self.add_error("registry_mode", "所选监控模式不适用于当前数据源。")
            return
        rules = {"mode": mode}
        if mode == "new":
            rules.update(include=cleaned.get("registry_include", ""), exclude=cleaned.get("registry_exclude", ""))
            if source in ("pypi", "npm"):
                rules["include_prereleases"] = cleaned.get("registry_include_prereleases", False)
            if source == "pypi":
                rules["include_yanked"] = cleaned.get("registry_include_yanked", False)
        else:
            rules["tag"] = cleaned.get("registry_tag") or "latest"
        try:
            self.registry_rules = normalize_registry_rules(source, rules)
        except ValueError as error:
            self.add_error("registry_tag" if mode != "new" else None, str(error))

    @sensitive_variables()
    def clean_registry_material(self, source):
        cleaned = self.cleaned_data
        if "registry_auth" not in cleaned:
            return
        auth = (cleaned["registry_auth"] or "anonymous") if source in ("docker", "npm") else "anonymous"
        cleaned["registry_auth"] = auth
        if auth != "token" or source != "docker":
            cleaned["registry_username"] = ""
        if auth != "token":
            self.instance.registry_token_encrypted = ""
            return
        if source == "docker":
            self.normalize_field("registry_username", normalize_docker_username, "请输入有效的 Docker Hub 用户名。")
        if "registry_token" not in cleaned:
            return
        value = cleaned.pop("registry_token")
        if not value and self.allow_missing_registry_token:
            return
        try:
            token = normalize_registry_token(value)
        except ValueError as error:
            self.add_error("registry_token", str(error))
            return
        if not self.errors:
            try:
                self.instance.registry_token_encrypted = replace_encrypted_value(token, self.instance.registry_token_encrypted)
            except SourceError as error:
                self.add_error("registry_token", str(error))

    def clean_github_configuration(self):
        if "owner" in self.fields:
            self.require_field("owner", "GitHub 任务必须填写 Owner。")
            self.require_field("repo", "GitHub 任务必须填写仓库名。")
            return
        if "github_url" not in self.cleaned_data:
            return
        url = self.cleaned_data["github_url"]
        if not url:
            self.add_error("github_url", "请填写 GitHub 仓库链接。")
            return

        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in ("http", "https") or parsed.netloc.lower() != "github.com"
                or "\\" in url or any(char.isspace() or not char.isprintable() for char in url)
            ):
                raise ValueError
            owner, repo = parsed.path.removeprefix("/").removesuffix("/").split("/")
            repo = repo.removesuffix(".git")
            if not owner or not repo:
                raise ValueError
            owner = MonitorTask._meta.get_field("owner").clean(owner, self.instance)
            repo = MonitorTask._meta.get_field("repo").clean(repo, self.instance)
        except (ValueError, ValidationError):
            self.add_error("github_url", "请输入形如 https://github.com/owner/repo 的 GitHub 仓库链接。")
            return
        self.instance.owner = owner
        self.instance.repo = repo

    def require_field(self, field, error):
        if field in self.cleaned_data and not self.cleaned_data[field]:
            self.add_error(field, error)

    def require_reference(self, credential_field, env_field, error):
        if credential_field in self.cleaned_data and not self.cleaned_data[credential_field]:
            if env_field in self.fields:
                self.require_field(env_field, error)
            elif not getattr(self.instance, env_field):
                self.add_error(credential_field, error)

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
                account = self.cleaned_data.get("git_username_credential")
                if account is not None and account.kind == CredentialReference.Kind.ACCOUNT:
                    return
                self.require_reference("git_username_credential", "git_username_env", "请选择通用账号密码凭据或已有的用户名凭据。")
                self.require_reference("token_credential", "token_env", "使用单独的用户名时，请同时选择 Token 凭据。")
            elif auth != kinds.ANONYMOUS:
                self.add_error("git_auth", "HTTPS 仓库请选择匿名或 HTTPS Token 认证。")
        elif auth == kinds.SSH_KEY:
            self.require_reference("ssh_key_credential", "ssh_key_env", "请选择 SSH 密钥凭据。")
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
        if cleaned["source"] in REGISTRY_LABELS:
            return {Detection.Kind.VERSION: self.registry_rules}
        release_rules = {}
        if cleaned["source"] in API_SOURCES and Detection.Kind.RELEASE in cleaned["checks"]:
            github = cleaned["source"] == MonitorTask.Source.GITHUB
            release_rules.update({rule: cleaned[f"release_{rule}"] for rule in ("include", "exclude")
                                  if not github or cleaned[f"release_{rule}"]})
            use_checkboxes = self.add_prefix(RELEASE_NOTIFICATION_MARKER) in self.data
            options = RELEASE_EMPHASIS_FIELDS
            if github:
                release_rules["include_prereleases"] = cleaned["include_prereleases"]
                scan_pages = cleaned.get("github_release_scan_pages")
                if self.add_prefix("github_release_scan_pages") not in self.data:
                    scan_pages = self.initial.get("github_release_scan_pages")
                if scan_pages not in (None, GITHUB_RELEASE_DEFAULT_SCAN_PAGES):
                    release_rules["scan_pages"] = scan_pages
                options = (*options, *GITHUB_RELEASE_NOTIFICATION_FIELDS)
            release_rules.update({name: self.saved_release_notification_settings[name] for name in options
                                  if name in self.saved_release_notification_settings})
            if github:
                for name in GITHUB_RELEASE_NOTIFICATION_FIELDS:
                    if use_checkboxes or self.add_prefix(name) in self.data:
                        release_rules[name] = cleaned[name]
            if (self.admin_configuration and use_checkboxes) or self.add_prefix("emphasis_enabled") in self.data:
                if cleaned.get("emphasis_enabled"):
                    release_rules["emphasis_enabled"] = True
                else:
                    release_rules.pop("emphasis_enabled", None)
            if self.admin_configuration or self.add_prefix("emphasis_keywords") in self.data:
                if overrides := cleaned.get("emphasis_keywords"):
                    release_rules["emphasis_keywords"] = overrides
                else:
                    release_rules.pop("emphasis_keywords", None)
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


class DetectionInline(TabularInline):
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


class TaskSourceFilter(admin.SimpleListFilter):
    title = "数据源"
    parameter_name = "source__exact"

    def lookups(self, request, model_admin):
        return [(value, SOURCE_LABELS.get(value, label)) for value, label in MonitorTask.Source.choices]

    def queryset(self, request, queryset):
        return queryset.filter(source=self.value()) if self.value() is not None else queryset


def queue_feedback(model_admin, request, batch_id, text):
    url = reverse(
        f"{model_admin.admin_site.name}:monitoring_queuerecord_changelist", query={"batch": batch_id},
    )
    model_admin.message_user(
        request, format_html('<a class="font-semibold underline" href="{}">{}</a>', url, text), messages.SUCCESS,
    )


@admin.register(MonitorTask)
class MonitorTaskAdmin(ConfigurationDeletionAdminMixin, TaskConfigAdminMixin, ModelAdmin):
    force_delete_confirmation_salt = "release-sentinel.force-delete-tasks"
    form = MonitorTaskForm
    change_form_template = "admin/monitoring/monitortask/change_form.html"
    inlines = (DetectionInline,)
    list_display = (
        "name", "repository_name", "task_source", "active_checks", "task_status_summary", "last_checked_at",
        "next_check_at", "task_runtime_link",
    )
    list_filter = (TaskSourceFilter, "enabled", "status")
    search_fields = (
        "name", "software_group", "owner", "repo", "gitlab_project", "git_remote_url", "web_url",
        "registry_target", "maven_group", "registry_url",
    )
    autocomplete_fields = ("channels",)
    actions = (
        "enable_tasks", "pause_tasks", "request_checks", "request_connection_tests", "export_task_configs", "delete_selected",
    )
    runtime_fields = ("status", "queue_status", "check_requested_at", "last_checked_at", "next_check_at")
    connection_fields = ("connection_test_status", "connection_checked_at", "connection_error")
    readonly_fields = (
        *runtime_fields, *connection_fields, "github_rate_wait", "extraction_preview", "config_id", "task_source",
        "notification_channels",
    )
    fieldsets = TASK_FIELDSETS

    def get_queryset(self, request):
        return super().get_queryset(request).filter(deleted_at__isnull=True).prefetch_related("detections", "channels")

    def get_urls(self):
        return [
            path("overview/", self.admin_site.admin_view(self.overview), name="monitoring_overview"),
            path(
                "force-delete/", self.admin_site.admin_view(self.force_delete_view),
                name="monitoring_monitortask_force_delete",
            ),
            path(
                "channel-choices/",
                self.admin_site.admin_view(NotificationChannelAutocompleteView.as_view(admin_site=self.admin_site)),
                name="monitoring_notification_channel_choices",
            ),
            path(
                "<path:object_id>/operate/<str:operation>/", self.admin_site.admin_view(self.operate_task),
                name="monitoring_monitortask_operation",
            ),
        ] + super().get_urls()

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "channels":
            kwargs.setdefault("widget", NotificationChannelAutocomplete(db_field, self.admin_site, using=kwargs.get("using")))
        return super().formfield_for_manytomany(db_field, request, **kwargs)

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
        if obj is not None and not self.has_change_permission(request, obj):
            inactive = set(self.form(instance=obj).inactive_task_fields)
            inactive.add("registry_token")
            fields = tuple(
                (title, {**options, "fields": tuple({"source": "task_source", "channels": "notification_channels"}
                                                    .get(name, name) for name in options["fields"] if name not in inactive)})
                for title, options in fields if set(options["fields"]) - inactive
            )
        if obj is not None:
            connection_fields = self.connection_fields + (("extraction_preview",) if obj.uses_version_detection else ())
            runtime_fields = self.runtime_fields
            if obj.enabled and obj.source == MonitorTask.Source.GITHUB:
                runtime_fields += ("github_rate_wait",)
            return (
                *fields,
                ("检查状态", {"fields": (*runtime_fields, "config_id"), "classes": ("task-runtime",)}),
                ("连接测试", {"fields": connection_fields, "classes": ("task-runtime",)}),
            )
        return fields

    @method_decorator(sensitive_post_parameters("registry_token", "registry_username"))
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        form = context["adminform"].form
        context.update(
            inactive_task_fields=form.inactive_task_fields,
            task_configuration={
                "conditions": TASK_FIELD_CONDITIONS, "state": sorted(form.task_configuration_state()),
                "registries": REGISTRY_LABELS,
            },
            release_notification_marker=form.add_prefix(RELEASE_NOTIFICATION_MARKER),
            first_check_notification_marker=form.add_prefix(FIRST_CHECK_NOTIFICATION_MARKER),
        )
        if obj is not None and not context.get("is_popup"):
            context["tab_list"] = [*context.get("tab_list", []), {
                "models": [{"name": self.opts.label_lower, "detail": True}],
                "items": [
                    {"title": "任务配置", "inline": "general", "link": "", "has_permission": True},
                    {"title": "运行状态", "inline": "task-runtime", "link": "", "has_permission": True},
                ],
            }]
            self.add_task_runtime_context(request, context, obj)
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    def add_task_runtime_context(self, request, context, task):
        context["task_history_links"] = [
            (label, reverse(
                f"admin:monitoring_{model._meta.model_name}_changelist", current_app=self.admin_site.name,
            ) + "?" + urlencode({"task": task.pk}))
            for model, label in (
                (Detection, "检测项"), (ObservedObject, "已观测对象"),
                (UpdateEvent, "事件记录"), (Delivery, "投递记录"),
            )
            if self.admin_site.get_model_admin(model).has_view_or_change_permission(request)
        ]
        if self.has_operate_permission(request):
            operations = [("pause", "暂停任务"), ("check", "立即检查")] if task.enabled else [("enable", "启用任务")]
            operations.append(("connection", "测试连接／提取预览" if task.uses_version_detection else "测试连接"))
            context["task_operations"] = [(f"task-{operation}", label, reverse(
                "admin:monitoring_monitortask_operation", args=(task.pk, operation), current_app=self.admin_site.name,
            )) for operation, label in operations]

    def task_runtime_url(self, task):
        return reverse("admin:monitoring_monitortask_change", args=(task.pk,), current_app=self.admin_site.name) + "#task-runtime"

    @method_decorator(require_POST)
    def operate_task(self, request, object_id, operation):
        if not self.has_operate_permission(request):
            raise PermissionDenied
        task = self.get_object(request, unquote(object_id))
        if task is None:
            raise Http404
        if not self.has_view_or_change_permission(request, task):
            raise PermissionDenied
        handler = {
            "enable": self.enable_tasks, "pause": self.pause_tasks,
            "check": self.request_checks, "connection": self.request_connection_tests,
        }.get(operation)
        if handler is None:
            raise Http404
        handler(request, self.get_queryset(request).filter(pk=task.pk))
        return HttpResponseRedirect(self.task_runtime_url(task))

    @admin.display(description="目标")
    def repository_name(self, obj):
        target = obj.repository
        return format_html('<span class="task-list-target" title="{}">{}</span>', target, target)

    @admin.display(description="数据源", ordering="source")
    def task_source(self, obj):
        return SOURCE_LABELS.get(obj.source, obj.get_source_display())

    @admin.display(description="状态", ordering="status")
    def task_status_summary(self, obj):
        states = [f"连接：{self.connection_test_status(obj)}"]
        if obj.check_requested_at is not None and obj.enabled:
            states.append("检查已排队")
        if not obj.channels.all():
            states.append("不发送通知")
        return format_html("<strong>{}</strong><br><small>{}</small>", obj.get_status_display(), " · ".join(states))

    @admin.display(description="操作")
    def task_runtime_link(self, obj):
        return format_html('<a href="{}">运行状态</a>', self.task_runtime_url(obj))

    @admin.display(description="GitHub 仓库链接", empty_value="—")
    def github_url(self, obj):
        if url := obj.github_repository_url:
            return format_html('<a href="{}">{}</a>', url, url)
        return None

    @admin.display(description="通知通道")
    def notification_channels(self, obj):
        return "、".join(notification_channel_label(channel) for channel in obj.channels.all()) or "不发送通知"

    @admin.display(description="检测项", empty_value="—")
    def active_checks(self, obj):
        return ", ".join(item.get_kind_display() for item in obj.detections.all() if item.enabled) or None

    @admin.display(description="排队状态", ordering="check_requested_at", empty_value="—")
    def queue_status(self, obj):
        return "已排队" if obj.check_requested_at is not None else None

    @admin.display(description="GitHub 限流等待", empty_value="—")
    def github_rate_wait(self, obj):
        if wait := github_rate_deferral(obj):
            available = formats.date_format(timezone.localtime(wait.retry_at), "DATETIME_FORMAT")
            return format_html("{}<br>最早可执行时间为 {}", wait, available)
        return None

    @admin.display(description="连接测试")
    def connection_test_status(self, obj):
        if obj is None:
            return "尚未执行"
        if obj.connection_requested_at is not None:
            return "已排队"
        return obj.get_connection_status_display()

    @admin.display(description="最近提取预览", empty_value="—")
    def extraction_preview(self, obj):
        preview = obj.connection_preview if obj else None
        if not preview:
            return "使用「测试连接／提取预览」排队生成预览。"
        if obj.is_registry_source:
            return self.display_registry_preview(obj.source, preview)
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

    def display_registry_preview(self, source, preview):
        labels = {
            "invalid_version": "无法解析的版本", "unrecognized_file": "无法识别的发行文件",
            "no_files": "缺少发行文件", "yanked": "已撤回", "prerelease": "预发布或开发版",
            "name_filter": "名称筛选", "snapshot": "SNAPSHOT 版本",
        }
        reasons = format_html_join(
            "、", "{} {}", ((labels.get(key, key), count) for key, count in preview.get("excluded", {}).items()),
        )
        samples = format_html_join("", "<li>{}</li>", ((value,) for value in preview.get("samples", [])))
        mode = preview.get("mode", "new")
        mode_label = REGISTRY_LABELS[source].get("mode", "新版本") if mode == "new" else dict(REGISTRY_MODE_CHOICES).get(mode, mode)
        current = ""
        if preview.get("tag"):
            current = format_html("<p>当前标签 {}：{}</p>", preview["tag"], preview.get("current") or "—")
        status = "请求成功" if preview.get("request_ok") else "请求失败"
        flags = (
            "完整读取" if preview.get("complete") else "读取未完成",
            "使用缓存" if preview.get("cached") else "未使用缓存",
            "受到限流" if preview.get("rate_limited") else "未触发限流",
        )
        return format_html(
            "<p>{} · {}<br>监控目标 {}<br>监控模式 {}<br>网络路线 {}</p>"
            "<p>获取 {} · 符合条件 {}<br>跳过或排除 {}</p>{}<p>样例</p><ul>{}</ul>",
            status, " · ".join(flags), preview.get("target", "—"), mode_label, preview.get("network", "—"),
            preview.get("received", 0), preview.get("eligible", 0), reasons or "—", current, samples,
        )

    def save_model(self, request, obj, form, change):
        save_task_configuration(obj, form.detection_rules())

    def get_deleted_objects(self, objs, request):
        deleted, counts, permissions, protected = super().get_deleted_objects(objs, request)
        # These records are task-owned and can only be deleted as part of deleting their task.
        permissions.difference_update((Detection._meta.verbose_name, ObservedObject._meta.verbose_name,
                                       ReleaseSummary._meta.verbose_name))
        if protected:
            permissions.discard(UpdateEvent._meta.verbose_name)
        return deleted, counts, permissions, protected

    @method_decorator(require_POST)
    def force_delete_view(self, request):
        dependency_admins = (self.admin_site.get_model_admin(model) for model in (UpdateEvent, Delivery))
        if not self.has_delete_permission(request) or not all(
            model_admin.has_delete_permission(request) for model_admin in dependency_admins
        ):
            raise PermissionDenied

        signed = request.POST.get("confirmation")
        selection = None
        if signed:
            try:
                selection = signing.loads(signed, salt=self.force_delete_confirmation_salt, max_age=15 * 60)
            except signing.BadSignature:
                return HttpResponseBadRequest("删除确认无效或已过期，请重新选择任务。")
            if selection["user"] != request.user.pk:
                raise PermissionDenied
            task_ids = selection["task_ids"]
        else:
            try:
                task_ids = sorted({int(value) for value in request.POST.getlist("task_id")})
            except ValueError:
                return HttpResponseBadRequest("请选择有效的监控任务。")
        if not task_ids or any(not 0 < task_id < 2**63 for task_id in task_ids):
            return HttpResponseBadRequest("请选择有效的监控任务。")

        queryset = self.get_queryset(request).prefetch_related(None).filter(pk__in=task_ids)
        with transaction.atomic(using=queryset.db):
            tasks = list(queryset.select_for_update())
            if len(tasks) != len(task_ids):
                raise Http404("所选任务已变更，请重新选择。")
            if not all(self.has_delete_permission(request, obj) for obj in tasks):
                raise PermissionDenied
            events = UpdateEvent.objects.using(queryset.db).filter(detection__task_id__in=task_ids)
            deliveries = Delivery.objects.using(queryset.db).filter(event__in=events)
            counts = [events.count(), deliveries.count()]
            if selection is not None and selection["counts"] == counts:
                self.log_deletions(request, tasks)
                deliveries.delete()
                events.delete()
                self.delete_queryset(request, queryset)
                self.message_user(
                    request, f"已强制删除 {len(tasks)} 个监控任务、{counts[0]} 条事件记录和 {counts[1]} 条投递记录。",
                    messages.SUCCESS,
                )
                return HttpResponseRedirect(reverse(f"{self.admin_site.name}:monitoring_monitortask_changelist"))

        request.current_app = self.admin_site.name
        return TemplateResponse(request, "admin/monitoring/monitortask/force_delete_confirmation.html", {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": "确认强制删除监控任务",
            "tasks": tasks,
            "event_count": counts[0],
            "delivery_count": counts[1],
            "selection_changed": selection is not None,
            "confirmation": signing.dumps(
                {"user": request.user.pk, "task_ids": task_ids, "counts": counts},
                salt=self.force_delete_confirmation_salt, compress=True,
            ),
        })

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
        batch_id = uuid4()
        count = queue_checks(list(queryset.values_list("pk", flat=True)), batch_id=batch_id)
        if count:
            queue_feedback(self, request, batch_id, f"{count} 个任务已排队。")
        else:
            self.message_user(request, "没有启用的任务可以排队检查。", messages.WARNING)

    @admin.action(description="测试连接／提取预览（加入队列）", permissions=["operate"])
    def request_connection_tests(self, request, queryset):
        batch_id = uuid4()
        count = queue_connection_tests(list(queryset.values_list("pk", flat=True)), batch_id=batch_id)
        if count:
            queue_feedback(self, request, batch_id, f"{count} 个任务的连接测试已排队。")


def localize_json_timestamps(value, *keys):
    if not isinstance(value, dict):
        return value
    result = value.copy()
    for key in keys:
        if (local := local_timestamp(value.get(key))) is not None:
            result[key] = local.isoformat()
    return result


class ReadOnlyAdmin(ModelAdmin):
    readonly_display_fields = {}

    def get_fields(self, request, obj=None):
        return self.fields or self.get_readonly_fields(request, obj)

    def get_readonly_fields(self, request, obj=None):
        return tuple(
            self.readonly_display_fields.get(field.name, field.name) for field in self.model._meta.concrete_fields
        )

    def display_json(self, field_name, value):
        return display_for_field(value, self.model._meta.get_field(field_name), self.get_empty_value_display())

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class DeletableReadOnlyAdmin(ConfigurationDeletionAdminMixin, ReadOnlyAdmin):
    actions = ("delete_selected",)
    has_delete_permission = admin.ModelAdmin.has_delete_permission

    def selected_for_deletion(self, objs):
        if isinstance(objs, QuerySet):
            return objs
        return self.model.objects.filter(pk__in=[obj.pk for obj in objs])


def incident_is_active(event):
    return event is not None and event.incident_id is not None and event.incident_id == event.detection.incident_id


class TaskHistoryFilter(admin.SimpleListFilter):
    title = "监控任务"
    parameter_name = "task"

    def lookups(self, request, model_admin):
        self.task_field = model_admin.history_task_field
        name_field = f'{self.task_field.removesuffix("_id")}__name'
        return (
            model_admin.get_queryset(request).exclude(**{self.task_field: None})
            .order_by(name_field, self.task_field).values_list(self.task_field, name_field).distinct()
        )

    def has_output(self):
        return super().has_output() or self.value() is not None

    def queryset(self, request, queryset):
        value = self.value()
        if value is None:
            return queryset
        try:
            task_id = int(value)
        except (TypeError, ValueError):
            return queryset.none()
        return queryset.filter(**{self.task_field: task_id})


class DeliveryOriginFilter(admin.SimpleListFilter):
    title = "投递类型"
    parameter_name = "origin"

    def lookups(self, request, model_admin):
        return (("event", "事件通知"), ("test", "测试通知"))

    def queryset(self, request, queryset):
        value = self.value()
        if value in {"event", "test"}:
            return queryset.filter(event__isnull=value == "test")
        return queryset


@admin.register(Detection)
class DetectionAdmin(DeletableReadOnlyAdmin):
    change_form_outer_before_template = "admin/monitoring/detection/rebaseline_form.html"
    readonly_display_fields = {"last_value": "display_last_value"}
    list_display = (
        "task", "kind", "enabled", "initialized_at", "last_checked_at", "last_success_at",
        "consecutive_failures", "incident_id", "last_notice", "error_category", "last_error",
    )
    list_select_related = ("task",)
    history_task_field = "task_id"
    list_filter = (TaskHistoryFilter, "kind", "enabled", "error_category")
    search_fields = ("task__name", "task__owner", "task__repo")
    actions = ("rebaseline", "delete_selected")

    def get_urls(self):
        return [path(
            "<int:object_id>/rebaseline/", self.admin_site.admin_view(self.rebaseline_view),
            name="monitoring_detection_rebaseline",
        ), *super().get_urls()]

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        context["show_rebaseline"] = (
            obj is not None and obj.task.deleted_at is None and self.has_rebaseline_permission(request)
        )
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    @method_decorator(require_POST)
    def rebaseline_view(self, request, object_id):
        if not self.has_rebaseline_permission(request) or not self.has_view_permission(request):
            raise PermissionDenied
        obj = self.get_object(request, str(object_id))
        if obj is None or obj.task.deleted_at is not None:
            raise Http404
        if not self.has_view_permission(request, obj):
            raise PermissionDenied
        self.rebaseline(request, self.get_queryset(request).filter(pk=obj.pk))
        return HttpResponseRedirect(reverse(
            "admin:monitoring_detection_change", args=(obj.pk,), current_app=self.admin_site.name,
        ))

    @admin.display(description=Detection._meta.get_field("last_value").verbose_name)
    def display_last_value(self, obj):
        value = obj.last_value
        if obj.kind == Detection.Kind.COMMIT:
            value = localize_json_timestamps(value, "upstream_at")
        return self.display_json("last_value", value)

    def get_deleted_objects(self, objs, request):
        deleted, counts, permissions, protected = super().get_deleted_objects(objs, request)
        # Observation rows belong to the detection and can be deleted with it.
        permissions.discard(ObservedObject._meta.verbose_name)
        if protected:
            permissions.discard(UpdateEvent._meta.verbose_name)
        return deleted, counts, permissions, protected

    def delete_model(self, request, obj):
        queryset = Detection.objects.using(obj._state.db).filter(pk=obj.pk)
        self.delete_queryset(request, queryset)

    def delete_queryset(self, request, queryset):
        removed = list(queryset.values_list("task_id", "enabled", "kind"))
        super().delete_queryset(request, queryset)
        task_ids = {task_id for task_id, _, _ in removed}
        changed_scope = {task_id for task_id, enabled, _ in removed if enabled}
        release_removed = {task_id for task_id, _, kind in removed if kind == Detection.Kind.RELEASE}
        tasks = MonitorTask.objects.using(queryset.db).filter(
            pk__in=task_ids, deleted_at__isnull=True,
        ).prefetch_related("detections")
        now = timezone.now()
        for task in tasks:
            task.status = task_status(task.enabled, task.detections.all())
            fields = ["status", "updated_at"]
            if task.pk in release_removed and task.release_summary_enabled:
                task.release_summary_enabled = False
                fields.append("release_summary_enabled")
            if task.pk in changed_scope:
                task.schedule_revision += 1
                task.next_check_at = now
                status = MonitorTask.ConnectionStatus
                expired = task.uses_version_detection and (
                    task.connection_checked_at is not None or task.connection_status == status.STALE
                )
                task.connection_status = status.STALE if expired else status.UNTESTED
                task.connection_checked_at = None
                task.connection_error = ""
                task.connection_preview = {}
                fields.extend((
                    "schedule_revision", "next_check_at", "connection_status", "connection_checked_at",
                    "connection_error", "connection_preview",
                ))
            task.save(update_fields=fields)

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
    history_task_field = "detection__task_id"
    list_filter = (TaskHistoryFilter, "detection__kind")
    search_fields = ("key", "value", "detection__task__name")
    ordering = ("-last_seen_at",)


@admin.register(UpdateEvent)
class UpdateEventAdmin(DeletableReadOnlyAdmin):
    readonly_display_fields = {"details": "display_details"}
    list_display = (
        "task_name", "source", "repository", "kind", "event_type", "incident_id", "old_value", "new_value",
        "discovered_at", "upstream_at",
    )
    history_task_field = "detection__task_id"
    list_filter = (TaskHistoryFilter, "source", "kind", "event_type", "discovered_at")
    search_fields = ("task_name", "repository", "old_value", "new_value")
    ordering = ("-discovered_at",)

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(request, {"title": "事件记录", **(extra_context or {})})

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return super().change_view(request, object_id, form_url, {"title": "查看事件记录", **(extra_context or {})})

    @admin.display(description=UpdateEvent._meta.get_field("details").verbose_name)
    def display_details(self, obj):
        return self.display_json("details", localize_json_timestamps(obj.details, "first_failed_at"))

    def get_readonly_fields(self, request, obj=None):
        return (*super().get_readonly_fields(request, obj), "display_release_summary")

    @admin.display(description="AI 摘要")
    def display_release_summary(self, obj):
        summary = obj.summary_result()
        if summary["status"] == "not_generated":
            return "未生成"
        generated_at = summary["generated_at"]
        rows = [("状态", obj.release_summary.get_status_display()), ("接入", summary["provider"] or "—"),
                ("接入 ID", summary["provider_id"] or "—"), ("模型", summary["model"] or "—"),
                ("生成时间", timezone.localtime(generated_at).isoformat(timespec="seconds") if generated_at else "—"),
                ("输入截断", "是" if summary["input_truncated"] else "否")]
        if summary["error"]:
            rows.append(("原因", summary["error"]))
        return format_html(
            '{}<div class="whitespace-pre-wrap break-words">{}</div>',
            format_html_join("", "<div>{} · {}</div>", rows), summary["text"],
        )

    def get_deleted_objects(self, objs, request):
        deleted, counts, permissions, protected = super().get_deleted_objects(objs, request)
        permissions.discard(ReleaseSummary._meta.verbose_name)
        if protected:
            permissions.discard(Delivery._meta.verbose_name)
        events = self.selected_for_deletion(objs).filter(incident_id__isnull=False)
        events = events.select_related("detection")
        protected.extend(f"{event}（故障周期仍在进行）" for event in events if incident_is_active(event))
        return deleted, counts, permissions, protected


DINGTALK_IDENTIFIERS = ("dingtalk_app_key", "dingtalk_robot_code", "dingtalk_open_conversation_id")
DINGTALK_FIELDS = (
    "dingtalk_app_key", "dingtalk_app_secret", "dingtalk_robot_code", "dingtalk_open_conversation_id",
    "dingtalk_card_template_id", "dingtalk_notes",
)
BARK_CONNECTION_FIELDS = ("bark_server_url", "bark_device_key")
BARK_NOTIFICATION_FIELDS = ("bark_group", "bark_level", "bark_sound", "bark_icon_url")
NEW_CHANNEL_SECRET_FIELDS = {
    "dingtalk_app_secret": "encrypted_dingtalk_app_secret",
    "bark_device_key": "encrypted_bark_device_key",
}

CHANNEL_FIELDSETS = (
    (None, {"fields": ("name", "alias", "kind", "enabled", "is_default")}),
    ("通用 Webhook 与飞书／Lark", {
        "fields": ("webhook_url",),
        "classes": ("show-for-webhook", "show-for-lark"),
    }),
    ("飞书／Lark", {
        "fields": ("signing_secret", "message_prefix"),
        "classes": ("show-for-lark",),
    }),
    ("Telegram", {
        "fields": ("bot_token", "chat_id", "message_thread_id"),
        "classes": ("show-for-telegram",),
    }),
    ("DingTalk · 群聊互动卡片", {
        "fields": DINGTALK_FIELDS,
        "description": "使用企业应用和机器人发送原生互动卡片。普通自定义机器人 Webhook URL 不能用于此接口。",
        "classes": ("show-for-dingtalk",),
    }),
    ("Bark · 基本连接", {
        "fields": BARK_CONNECTION_FIELDS,
        "classes": ("show-for-bark",),
    }),
    ("Bark · 通知选项", {
        "fields": BARK_NOTIFICATION_FIELDS,
        "classes": ("show-for-bark",),
    }),
    ("网络", {"fields": ("proxy",), "classes": ("show-for-dingtalk", "show-for-bark")}),
)


class WebhookChannelForm(forms.ModelForm):
    load_channel_values = True
    webhook_url = forms.CharField(
        label="Webhook URL", required=False, max_length=4096,
        widget=UnfoldAdminTextInputWidget(attrs={"autocomplete": "off"}),
        help_text="填写完整的 HTTP 或 HTTPS 地址。",
    )
    signing_secret = forms.CharField(
        label="签名密钥", required=False, strip=False, max_length=4096,
        widget=UnfoldAdminTextInputWidget(attrs={"autocomplete": "off"}),
        help_text="飞书／Lark 开启签名时填写。留空停用签名。",
    )
    bot_token = forms.CharField(
        label="Bot Token", required=False, max_length=256,
        widget=UnfoldAdminTextInputWidget(attrs={"autocomplete": "off"}),
    )
    dingtalk_app_secret = forms.CharField(
        label="AppSecret / Client Secret", required=False, max_length=1024,
        widget=UnfoldAdminTextInputWidget(attrs={"autocomplete": "off"}),
    )
    bark_device_key = forms.CharField(
        label="Device Key", required=False, max_length=512,
        widget=UnfoldAdminTextInputWidget(attrs={"autocomplete": "off"}),
    )
    proxy = forms.ModelChoiceField(
        label="代理", queryset=ProxyServer.objects.none(), to_field_name="alias", required=False,
        empty_label="未指定通道代理", widget=unfold_widgets.UnfoldAdminSelectWidget,
        help_text="未指定通道代理时沿用 Worker 默认通知网络。",
        error_messages={"invalid_choice": "请选择已启用的代理，或保留当前绑定的已停用代理。"},
    )

    class Meta:
        model = WebhookChannel
        fields = (
            "name", "alias", "kind", "enabled", "webhook_url", "signing_secret",
            "bot_token", "chat_id", "message_thread_id", "message_prefix",
            *DINGTALK_FIELDS, *BARK_CONNECTION_FIELDS, *BARK_NOTIFICATION_FIELDS, "proxy",
        )
        help_texts = {
            "alias": "用于任务配置的导入和导出。",
            "chat_id": "填写数字聊天 ID 或 @username。群组数字 ID 可为负数。",
            "message_thread_id": "填写正整数话题 ID，留空使用默认话题。",
            "message_prefix": "飞书／Lark 可选。机器人配置关键词时，可将关键词作为文本前缀。",
            "dingtalk_card_template_id": "普通版群聊互动卡片使用固定模板 StandardCard。",
            "bark_server_url": "填写 Bark 服务的 HTTP 或 HTTPS 基础地址。系统会追加 /push。",
            "bark_level": "critical 的提醒行为取决于设备的系统权限和设置。",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in ("alias", "kind", "dingtalk_card_template_id", "bark_level"):
            if field in self.fields:
                self.fields[field].required = False
        for field in ("webhook_url", "signing_secret", "bot_token", *NEW_CHANNEL_SECRET_FIELDS):
            self.initial.pop(field, None)
        if proxy := self.fields.get("proxy"):
            proxy.queryset = ProxyServer.objects.filter(Q(enabled=True) | Q(pk=self.instance.proxy_id))
            if self.instance.proxy_id:
                self.initial["proxy"] = self.instance.proxy.alias
        if self.is_bound:
            self.discard_inactive_inputs()
        elif self.load_channel_values and self.instance.pk is not None:
            self.populate_channel_values()

    def discard_inactive_inputs(self):
        kind = self.data.get(self.add_prefix("kind")) or self.instance.kind
        inactive_keys = [
            self.add_prefix(name)
            for name in inactive_configuration_fields(CHANNEL_FIELDSETS, kind)
            if self.add_prefix(name) in self.data
        ]
        if inactive_keys:
            self.data = self.data.copy()
            for key in inactive_keys:
                self.data.pop(key)

    @sensitive_variables()
    def populate_channel_values(self):
        channel = self.instance
        fields = (
            ("webhook_url", channel.encrypted_webhook_url, lambda: channel_webhook_address(channel, required=False)),
            ("signing_secret", channel.encrypted_signing_secret, lambda: channel_signing_secret(channel)),
            ("bot_token", channel.encrypted_bot_token, lambda: channel_bot_token(channel, required=False)),
        )
        if channel.kind == WebhookChannel.Kind.DINGTALK:
            fields += (("dingtalk_app_secret", channel.encrypted_dingtalk_app_secret,
                        lambda: channel_dingtalk_app_secret(channel, required=False)),)
        elif channel.kind == WebhookChannel.Kind.BARK:
            fields += (("bark_device_key", channel.encrypted_bark_device_key,
                        lambda: channel_bark_device_key(channel, required=False)),)
        for name, ciphertext, load in fields:
            if name not in self.fields:
                continue
            try:
                self.initial[name] = load()
            except SourceError:
                message = "已保存的值无法读取，请填写实际值。" if ciphertext else "旧配置无法读取，请填写实际值。"
                if name == "signing_secret":
                    message += "如无需签名，可留空。"
                self.fields[name].help_text = message

    def clean(self):
        cleaned = super().clean()
        if "alias" in cleaned:
            cleaned["alias"] = cleaned["alias"] or self.instance.alias
        if "kind" not in cleaned:
            return cleaned
        kind = cleaned["kind"] or self.instance.kind
        cleaned["kind"] = kind
        preserve_hidden_fields(self, CHANNEL_FIELDSETS, kind)
        if kind not in (WebhookChannel.Kind.DINGTALK, WebhookChannel.Kind.BARK) and "proxy" in cleaned:
            cleaned["proxy"] = None
        if kind == WebhookChannel.Kind.TELEGRAM:
            self.clean_telegram_material()
        elif kind == WebhookChannel.Kind.DINGTALK:
            self.clean_dingtalk_material()
        elif kind == WebhookChannel.Kind.BARK:
            self.clean_bark_material()
        else:
            self.clean_webhook_material(kind)
        return cleaned

    def provider_field_value(self, name):
        if name in self.cleaned_data and self.add_prefix(name) not in self.data:
            self.cleaned_data[name] = getattr(self.instance, name)
        return self.cleaned_data.get(name)

    def clean_dingtalk_material(self):
        for name in DINGTALK_IDENTIFIERS:
            if name in self.cleaned_data and not self.cleaned_data[name]:
                self.add_error(name, "此字段为必填项。")
        template = self.provider_field_value("dingtalk_card_template_id")
        if template is not None and template != DINGTALK_STANDARD_CARD:
            self.add_error("dingtalk_card_template_id", "普通版群聊互动卡片的模板 ID 必须为 StandardCard。")
        self.clean_provider_secret("dingtalk_app_secret")

    def clean_bark_material(self):
        self.provider_field_value("bark_group")
        if self.provider_field_value("bark_level") == "":
            self.add_error("bark_level", "请选择通知优先级。")
        for name, normalize in (("bark_server_url", normalize_bark_server_url), ("bark_icon_url", normalize_bark_icon_url)):
            value = self.provider_field_value(name)
            if value is not None:
                try:
                    self.cleaned_data[name] = normalize(value)
                except ValueError as error:
                    self.add_error(name, str(error))
        self.clean_provider_secret("bark_device_key")

    @sensitive_variables()
    def clean_provider_secret(self, name):
        if name not in self.cleaned_data:
            return
        secret = self.cleaned_data[name]
        if not valid_native_channel_secret(secret):
            self.add_error(name, "请输入有效的值，不能包含空白或控制字符。")
        if self.errors:
            return
        field = NEW_CHANNEL_SECRET_FIELDS[name]
        try:
            ciphertext = replace_encrypted_value(secret, getattr(self.instance, field))
        except SourceError as error:
            self.add_error(None, str(error))
        else:
            setattr(self.instance, field, ciphertext)

    @sensitive_variables()
    def clean_telegram_material(self):
        cleaned = self.cleaned_data
        if "chat_id" in cleaned:
            try:
                cleaned["chat_id"] = normalize_telegram_chat_id(cleaned["chat_id"])
            except ValueError as error:
                self.add_error("chat_id", str(error))
        if "bot_token" in cleaned:
            if cleaned["bot_token"]:
                try:
                    cleaned["bot_token"] = normalize_telegram_bot_token(cleaned["bot_token"])
                except ValueError as error:
                    self.add_error("bot_token", str(error))
            else:
                self.add_error("bot_token", "请输入 Bot Token。")
        if self.errors:
            return
        try:
            self.instance.encrypted_bot_token = replace_encrypted_value(
                cleaned["bot_token"], self.instance.encrypted_bot_token,
            )
        except SourceError as error:
            self.add_error(None, str(error))
        else:
            self.instance.bot_token_credential = None
            self.instance.bot_token_env = ""

    @sensitive_variables()
    def clean_webhook_material(self, kind):
        cleaned = self.cleaned_data
        url = cleaned.get("webhook_url")
        if url:
            try:
                url = str(normalize_webhook_url(url))
            except ValueError:
                self.add_error("webhook_url", "请输入有效的 HTTP 或 HTTPS Webhook URL。")
        elif url == "":
            self.add_error("webhook_url", "请输入 Webhook URL。")

        lark = kind == WebhookChannel.Kind.LARK
        secret = cleaned.get("signing_secret") if lark else ""
        if secret and not secret.strip():
            self.add_error("signing_secret", "签名密钥不能只包含空白字符。")
        if self.errors:
            return

        try:
            self.instance.encrypted_webhook_url = replace_encrypted_value(url, self.instance.encrypted_webhook_url)
            self.instance.url_credential = None
            self.instance.url_env = ""
            if lark:
                self.instance.encrypted_signing_secret = (
                    replace_encrypted_value(secret, self.instance.encrypted_signing_secret) if secret else ""
                )
                self.instance.signing_credential = None
                self.instance.signing_secret_env = ""
                self.instance.direct_webhook_config = True
        except SourceError as error:
            self.add_error(None, str(error))

    def _post_clean(self):
        super()._post_clean()
        if self.instance.pk is not None and not self.errors:
            existing = WebhookChannel.objects.get(pk=self.instance.pk)
            try:
                validate_channel_target_change(existing, self.instance)
            except ValidationError as error:
                self.add_error(None, error)


@sensitive_variables()
def replace_encrypted_value(value, ciphertext):
    if ciphertext:
        try:
            if decrypt_secret(ciphertext) == value:
                return ciphertext
        except SourceError:
            # A complete replacement can repair material encrypted with an unavailable key.
            pass
    return encrypt_secret(value)


@admin.register(WebhookChannel)
class WebhookChannelAdmin(ConditionalFieldsAdminMixin, ConfigurationDeletionAdminMixin, ModelAdmin):
    form = WebhookChannelForm
    conditional_primary = "kind"
    list_display = ("name", "alias", "kind", "enabled", "is_default", "updated_at")
    list_filter = ("kind", "enabled", "is_default")
    search_fields = ("name", "alias", "kind")
    actions = ("set_channel_default", "clear_channel_default", "queue_test_messages", "delete_selected")
    readonly_fields = ("is_default",)
    fieldsets = CHANNEL_FIELDSETS

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        form.load_channel_values = obj is not None and self.has_change_permission(request, obj)
        return form

    @method_decorator(sensitive_post_parameters("webhook_url", "signing_secret", "bot_token", *NEW_CHANNEL_SECRET_FIELDS))
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        if save_channel_configuration(obj):
            self.message_user(request, "已停用原默认通道，当前没有默认通知通道。", messages.WARNING)

    def get_deleted_objects(self, objs, request):
        deleted, counts, permissions, protected = super().get_deleted_objects(objs, request)
        task_names = MonitorTask.objects.filter(channels__in=objs).order_by("name").values_list("name", flat=True).distinct()
        protected.extend(f"绑定的监控任务 {name}" for name in task_names)
        if protected:
            permissions.discard(Delivery._meta.verbose_name)
        return deleted, counts, permissions, protected

    @admin.action(description="设为全局默认通知通道", permissions=["change"])
    def set_channel_default(self, request, queryset):
        channel_ids = list(queryset.values_list("pk", flat=True)[:2])
        if len(channel_ids) != 1:
            self.message_user(request, "请只选择一个通道设为全局默认。", messages.WARNING)
            return
        try:
            set_default_channel(channel_ids[0])
        except ValidationError as error:
            self.message_user(request, " ".join(error.messages), messages.ERROR)
        else:
            self.message_user(request, "已设置全局默认通知通道。", messages.SUCCESS)

    @admin.action(description="取消所选通道的默认设置", permissions=["change"])
    def clear_channel_default(self, request, queryset):
        if clear_default_channels(queryset.values_list("pk", flat=True)):
            self.message_user(request, "已取消全局默认通知通道。", messages.SUCCESS)
        else:
            self.message_user(request, "所选通道中没有全局默认通知通道。", messages.WARNING)

    @admin.action(description="发送测试通知（加入队列）", permissions=["change"])
    def queue_test_messages(self, request, queryset):
        batch_id = uuid4()
        count = 0
        for channel_id in queryset.values_list("pk", flat=True):
            if enqueue_test(channel_id, batch_id=batch_id) is not None:
                count += 1
        if count:
            queue_feedback(self, request, batch_id, f"{count} 条测试通知已排队。")
        else:
            self.message_user(request, "没有可发送测试通知的通道。", messages.WARNING)


CREDENTIAL_MATERIAL_LABELS = {
    "token": "Token",
    "private_key": "私钥",
    "username": "用户名",
    "password": "密码或 Token",
}
SECRET_INPUT_ATTRS = {"autocomplete": "off", "autocapitalize": "none", "spellcheck": "false"}


class CredentialReferenceForm(forms.ModelForm):
    token = forms.CharField(
        label=CREDENTIAL_MATERIAL_LABELS["token"], required=False, strip=False,
        widget=UnfoldAdminTextInputWidget(attrs=SECRET_INPUT_ATTRS),
    )
    private_key = forms.CharField(
        label=CREDENTIAL_MATERIAL_LABELS["private_key"], required=False, strip=False,
        widget=UnfoldAdminTextareaWidget(attrs={**SECRET_INPUT_ATTRS, "rows": 8}),
        help_text="填写完整私钥。带口令的密钥请使用 SSH agent。",
    )
    username = forms.CharField(
        label=CREDENTIAL_MATERIAL_LABELS["username"], required=False, strip=False,
        widget=UnfoldAdminTextInputWidget(attrs=SECRET_INPUT_ATTRS),
    )
    password = forms.CharField(
        label=CREDENTIAL_MATERIAL_LABELS["password"], required=False, strip=False,
        widget=UnfoldAdminTextInputWidget(attrs=SECRET_INPUT_ATTRS),
    )

    class Meta:
        model = CredentialReference
        fields = ("name", "kind", "token", "private_key", "username", "password", "description")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.replaces_material = False
        for name in CREDENTIAL_MATERIAL_LABELS:
            self.initial.pop(name, None)
        if "name" in self.fields:
            self.fields["name"].required = True
            if self.instance.pk is not None and not self.initial.get("name"):
                self.initial["name"] = self.instance.alias
        if "kind" not in self.fields:
            return
        kind_type = CredentialReference.Kind
        new_kinds = (kind_type.TOKEN, kind_type.SSH_KEY, kind_type.ACCOUNT)
        choices = [(kind, kind.label) for kind in new_kinds]
        if self.instance.pk is not None and self.instance.kind not in new_kinds:
            current_choice = (self.instance.kind, self.instance.get_kind_display())
            choices = choices + [current_choice] if self.instance.kind in MANAGED_FIELDS else [current_choice]
        self.fields["kind"].choices = choices
        if not self.initial.get("kind") and not self.is_bound:
            self.initial["kind"] = kind_type.TOKEN

        submitted_kind = self.data.get(self.add_prefix("kind"))
        for name in CREDENTIAL_MATERIAL_LABELS:
            if field := self.fields.get(name):
                kinds = [kind for kind, _ in choices if name in MANAGED_FIELDS.get(kind, ())]
                field.widget.attrs["data-credential-kind"] = " ".join(kinds)
                field.disabled = self.is_bound and submitted_kind not in kinds

    @sensitive_variables()
    def clean(self):
        cleaned = super().clean()
        kind = cleaned.get("kind")
        fields = MANAGED_FIELDS.get(kind)
        if not fields or not fields <= cleaned.keys():
            return cleaned
        values = {name: cleaned[name] for name in fields}
        missing = [name for name, value in values.items() if not value.strip()]
        if missing:
            for name in missing:
                self.add_error(name, "请输入此字段。")
            return cleaned
        if kind == CredentialReference.Kind.TOKEN:
            token = values["token"].strip()
            if any(not 33 <= ord(character) <= 126 for character in token):
                self.add_error("token", "Token 只能包含不含空白的可打印 ASCII 字符。")
                return cleaned
            values["token"] = token
        elif kind == CredentialReference.Kind.SSH_KEY:
            values["private_key"] = values["private_key"].replace("\r\n", "\n")
        else:
            for name, value in values.items():
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                    self.add_error(name, "不能包含换行或控制字符。")
        if self.errors:
            return cleaned
        if self.instance.pk is not None and kind == self.instance.kind and self.instance.encrypted_data:
            try:
                stored = read_managed_credential(self.instance)
                if kind == CredentialReference.Kind.SSH_KEY:
                    stored["private_key"] = stored["private_key"].replace("\r\n", "\n")
                if values == stored:
                    return cleaned
            except SourceError:
                # Reentering the values can replace material encrypted with an unavailable key.
                pass
        try:
            self.instance.encrypted_data = encrypt_managed_credential(values)
        except SourceError as error:
            self.add_error(None, str(error))
        else:
            self.instance.env_name = ""
            self.replaces_material = True
        return cleaned

    def _post_clean(self):
        super()._post_clean()
        if self.instance.pk is not None and not self.errors:
            existing = CredentialReference.objects.get(pk=self.instance.pk)
            try:
                validate_credential_change(existing, self.instance)
            except ValidationError as error:
                self.add_error(None, error)


@admin.register(CredentialReference)
class CredentialReferenceAdmin(ModelAdmin):
    form = CredentialReferenceForm
    change_form_template = "admin/monitoring/credentialreference/change_form.html"
    list_display = ("name", "kind", "material_status", "description")
    list_filter = ("kind",)
    search_fields = ("name", "alias")

    @admin.display(description="存储方式")
    def material_status(self, obj):
        return "加密保存" if obj.encrypted_data else "旧版引用"

    def get_fields(self, request, obj=None):
        if obj is not None and not self.has_change_permission(request, obj):
            return ("name", "kind", "description")
        return self.form.Meta.fields

    @method_decorator(sensitive_post_parameters(*CREDENTIAL_MATERIAL_LABELS))
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)

    @sensitive_variables()
    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        form = context["adminform"].form
        if (obj is not None and obj.kind in MANAGED_FIELDS and not form.is_bound
                and self.has_change_permission(request, obj) and request.user.has_perm("monitoring.view_credentialreference")):
            try:
                form.initial.update(read_access_credential(obj))
            except SourceError as error:
                context["credential_material_error"] = str(error)
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    def save_model(self, request, obj, form, change):
        save_credential_configuration(obj, preserve_material=not form.replaces_material)


@admin.register(Delivery)
class DeliveryAdmin(DeletableReadOnlyAdmin):
    readonly_display_fields = {"payload": "display_payload"}
    list_display = (
        "id", "display_event", "channel", "status", "attempts", "manual_retries", "next_attempt_at",
        "response_status", "last_error", "updated_at",
    )
    history_task_field = "event__detection__task_id"
    list_filter = (TaskHistoryFilter, DeliveryOriginFilter, "status", "channel")
    list_select_related = ("event", "channel")
    ordering = ("-created_at",)
    actions = ("queue_failed_deliveries", "delete_selected")

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is not None and obj.event_id is None:
            return tuple("display_event" if field == "event" else field for field in fields)
        return fields

    @admin.display(description="事件／测试通知", ordering="event")
    def display_event(self, obj):
        return obj.event if obj.event_id is not None else "测试通知"

    @admin.display(description=Delivery._meta.get_field("payload").verbose_name)
    def display_payload(self, obj):
        payload = localize_json_timestamps(obj.payload, "discovered_at", "upstream_at")
        if isinstance(payload, dict) and "details" in payload:
            payload["details"] = localize_json_timestamps(payload["details"], "first_failed_at")
        return self.display_json("payload", payload)

    def get_deleted_objects(self, objs, request):
        deleted, counts, permissions, protected = super().get_deleted_objects(objs, request)
        deliveries = self.selected_for_deletion(objs).select_related("channel", "event__detection")
        for delivery in deliveries:
            if delivery.status in ACTIVE_STATUSES:
                protected.append(f"{delivery}（投递仍待处理或重试）")
            elif incident_is_active(delivery.event):
                protected.append(f"{delivery}（故障周期仍在进行）")
        return deleted, counts, permissions, protected

    def has_retry_permission(self, request):
        return request.user.has_perm("monitoring.retry_delivery") or request.user.has_perm("monitoring.change_delivery")

    @admin.action(description="排队补发失败的通知", permissions=["retry"])
    def queue_failed_deliveries(self, request, queryset):
        batch_id = uuid4()
        count = retry_failed(list(queryset.values_list("pk", flat=True)), batch_id=batch_id)
        if count:
            queue_feedback(self, request, batch_id, f"{count} 条失败通知已排队补发。")
        else:
            self.message_user(request, "所选记录中没有可补发的失败通知。", messages.WARNING)


class QueueBatchFilter(admin.SimpleListFilter):
    title = "操作批次"
    parameter_name = "batch"

    def lookups(self, request, model_admin):
        value = self.value()
        return ((value, "本次提交"),) if value else ()

    def queryset(self, request, queryset):
        value = self.value()
        if value is None:
            return queryset
        try:
            batch_id = UUID(value)
        except ValueError:
            return queryset.none()
        return queryset.filter(batch_id=batch_id)


@admin.register(QueueRecord)
class QueueRecordAdmin(ReadOnlyAdmin):
    change_list_template = "admin/monitoring/queuerecord/change_list.html"
    list_display = (
        "object_name", "kind", "status_label", "queued_at", "available_at", "finished_at", "result_summary", "error_summary",
    )
    list_display_links = ("object_name",)
    list_filter = (QueueBatchFilter, "kind", "status")
    search_fields = ("object_name", "result", "error")
    search_help_text = "搜索目标、执行结果或失败原因"
    actions = None

    def visible_kinds(self, request):
        kinds = QueueRecord.Kind
        get_admin = self.admin_site.get_model_admin
        visible = []
        if get_admin(MonitorTask).has_view_or_change_permission(request):
            visible.extend((kinds.CHECK, kinds.CONNECTION_TEST))
        if get_admin(Delivery).has_view_or_change_permission(request):
            visible.extend((kinds.TEST_NOTIFICATION, kinds.RETRY_DELIVERY))
        elif get_admin(WebhookChannel).has_change_permission(request):
            visible.append(kinds.TEST_NOTIFICATION)
        return visible

    def has_module_permission(self, request):
        return self.has_view_permission(request)

    def has_view_permission(self, request, obj=None):
        visible = self.visible_kinds(request)
        return obj.kind in visible if obj is not None else bool(visible)

    def get_queryset(self, request):
        return super().get_queryset(request).filter(kind__in=self.visible_kinds(request))

    def get_readonly_fields(self, request, obj=None):
        fields = [
            "object_name", "kind", "status", "queued_at", "available_at", "started_at", "finished_at", "result", "error",
            "batch_id",
        ]
        if obj is not None:
            get_admin = self.admin_site.get_model_admin
            if obj.task_id and get_admin(MonitorTask).has_view_or_change_permission(request, obj.task):
                fields.append("related_task")
            if obj.delivery_id and get_admin(Delivery).has_view_or_change_permission(request, obj.delivery):
                fields.append("related_delivery")
        return tuple(fields)

    @display(description="状态", ordering="status", label={
        QueueRecord.Status.PENDING: "info", QueueRecord.Status.RUNNING: "info", QueueRecord.Status.RETRY: "warning",
        QueueRecord.Status.SUCCEEDED: "success", QueueRecord.Status.FAILED: "danger", QueueRecord.Status.CANCELED: "warning",
    })
    def status_label(self, obj):
        if obj.status == QueueRecord.Status.PENDING and obj.available_at is not None:
            return obj.status, "限流等待"
        return obj.status, obj.get_status_display()

    @admin.display(description="执行结果")
    def result_summary(self, obj):
        return Truncator(obj.result).chars(120) or None

    @admin.display(description="失败原因")
    def error_summary(self, obj):
        return Truncator(obj.error).chars(120) or None

    @admin.display(description="关联监控任务")
    def related_task(self, obj):
        if obj.task.deleted_at is not None:
            return f"{obj.task.name}（已删除）"
        url = self.admin_site.get_model_admin(MonitorTask).task_runtime_url(obj.task)
        return format_html('<a href="{}">{}</a>', url, obj.task.name)

    @admin.display(description="关联投递记录")
    def related_delivery(self, obj):
        url = reverse(f"{self.admin_site.name}:monitoring_delivery_change", args=(obj.delivery_id,))
        return format_html('<a href="{}">查看投递记录 #{}</a>', url, obj.delivery_id)


@admin.register(WorkerHeartbeat)
class WorkerHeartbeatAdmin(ReadOnlyAdmin):
    list_display = ("last_seen_at", "last_check_at")


admin.site.site_header = "Release Sentinel"
admin.site.site_title = "Release Sentinel"
