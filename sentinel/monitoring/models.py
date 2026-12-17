import uuid
from urllib.parse import quote

from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone


env_name = RegexValidator(r"\A[A-Za-z_][A-Za-z0-9_]*\Z", "请输入环境变量名，例如 GITHUB_TOKEN。")
github_owner = RegexValidator(r"\A[A-Za-z0-9][A-Za-z0-9-]*\Z", "请输入 GitHub 用户或组织名称。")
github_repo = RegexValidator(r"\A(?!\.{1,2}\Z)[A-Za-z0-9_.-]+\Z", "请输入 GitHub 仓库名称。")
telegram_chat = RegexValidator(
    r"\A(?:-?[1-9][0-9]{0,15}|@[A-Za-z0-9_]{1,64})\Z", "请输入 Telegram 数字聊天 ID 或 @username。",
)
DINGTALK_STANDARD_CARD = "StandardCard"
BARK_DEFAULT_SERVER_URL = "https://api.day.app"


def channel_alias():
    return f"channel-{uuid.uuid4().hex[:16]}"


def credential_alias():
    return f"credential-{uuid.uuid4().hex}"


def protect_live_summary_provider_references(collector, field, tasks, using):
    live_tasks = tasks.filter(deleted_at__isnull=True)
    if live_tasks.exists():
        models.PROTECT(collector, field, live_tasks, using)
    # Django applies the unlink in the same transaction as the provider deletion.
    collector.add_field_update(field, None, tasks.filter(deleted_at__isnull=False))


protect_live_summary_provider_references.lazy_sub_objs = True


class CredentialReference(models.Model):
    class Kind(models.TextChoices):
        TOKEN = "token", "API Token"
        SSH_KEY = "ssh_key", "SSH密钥"
        ACCOUNT = "account", "通用账号密码"
        USERNAME = "username", "Git 用户名（旧版）"
        WEBHOOK = "webhook", "Webhook 地址"
        SIGNING_SECRET = "signing_secret", "飞书／Lark 签名密钥"
        BOT_TOKEN = "bot_token", "Telegram Bot Token"

    name = models.CharField("名称", max_length=150, blank=True)
    alias = models.SlugField("别名", max_length=80, unique=True, default=credential_alias, editable=False)
    kind = models.CharField("类型", max_length=20, choices=Kind)
    env_name = models.CharField("环境变量名", max_length=128, blank=True, editable=False, validators=[env_name])
    encrypted_data = models.TextField(blank=True, editable=False)
    description = models.TextField("说明", blank=True)

    class Meta:
        verbose_name = "凭据"
        verbose_name_plural = "凭据"
        ordering = ["alias"]

    def __str__(self):
        return self.name or self.alias


class WebhookChannel(models.Model):
    class Kind(models.TextChoices):
        WEBHOOK = "webhook", "通用 Webhook"
        LARK = "lark", "飞书／Lark"
        TELEGRAM = "telegram", "Telegram"
        DINGTALK = "dingtalk", "DingTalk"
        BARK = "bark", "Bark"

    class BarkLevel(models.TextChoices):
        ACTIVE = "active", "active"
        TIME_SENSITIVE = "timeSensitive", "timeSensitive"
        PASSIVE = "passive", "passive"
        CRITICAL = "critical", "critical"

    name = models.CharField("名称", max_length=150)
    alias = models.SlugField("通道别名", max_length=80, unique=True, default=channel_alias)
    kind = models.CharField("通知类型", max_length=10, choices=Kind, default=Kind.WEBHOOK)
    encrypted_webhook_url = models.TextField(blank=True, editable=False)
    encrypted_signing_secret = models.TextField(blank=True, editable=False)
    encrypted_bot_token = models.TextField(blank=True, editable=False)
    direct_webhook_config = models.BooleanField(default=False, editable=False)
    url_env = models.CharField("地址环境变量", max_length=128, blank=True, validators=[env_name])
    url_credential = models.ForeignKey(
        CredentialReference, verbose_name="地址凭据", null=True, blank=True, on_delete=models.PROTECT,
        related_name="webhook_channels",
    )
    signing_credential = models.ForeignKey(
        CredentialReference, verbose_name="签名密钥凭据", null=True, blank=True, on_delete=models.PROTECT,
        related_name="signed_channels",
    )
    bot_token_credential = models.ForeignKey(
        CredentialReference, verbose_name="Bot Token 凭据", null=True, blank=True, on_delete=models.PROTECT,
        related_name="telegram_channels",
    )
    signing_secret_env = models.CharField("签名密钥环境变量", max_length=128, blank=True, validators=[env_name])
    bot_token_env = models.CharField("Bot Token 环境变量", max_length=128, blank=True, validators=[env_name])
    message_prefix = models.CharField("消息前缀", max_length=128, blank=True)
    chat_id = models.CharField("Telegram 聊天 ID", max_length=65, blank=True, validators=[telegram_chat])
    message_thread_id = models.PositiveIntegerField("Telegram 话题 ID", null=True, blank=True, validators=[MinValueValidator(1)])
    dingtalk_app_key = models.CharField("AppKey / Client ID", max_length=256, blank=True)
    encrypted_dingtalk_app_secret = models.TextField(blank=True, editable=False)
    dingtalk_robot_code = models.CharField("Robot Code", max_length=256, blank=True)
    dingtalk_open_conversation_id = models.CharField("群会话 ID", max_length=512, blank=True)
    dingtalk_card_template_id = models.CharField(
        "Card Template ID", max_length=256, choices=[(DINGTALK_STANDARD_CARD, DINGTALK_STANDARD_CARD)],
        default=DINGTALK_STANDARD_CARD,
    )
    dingtalk_notes = models.TextField("备注", blank=True)
    bark_server_url = models.CharField("Server URL", max_length=2048, blank=True, default=BARK_DEFAULT_SERVER_URL)
    encrypted_bark_device_key = models.TextField(blank=True, editable=False)
    bark_group = models.CharField("分组", max_length=128, blank=True, default="Release Sentinel")
    bark_level = models.CharField("通知优先级", max_length=16, choices=BarkLevel, default=BarkLevel.ACTIVE)
    bark_sound = models.CharField("铃声", max_length=128, blank=True)
    bark_icon_url = models.CharField("图标 URL", max_length=2048, blank=True)
    proxy = models.ForeignKey(
        "system_settings.ProxyServer", verbose_name="代理", null=True, blank=True,
        on_delete=models.PROTECT, related_name="notification_channels",
    )
    target_revision = models.PositiveIntegerField(default=0)
    enabled = models.BooleanField("启用", default=True)
    is_default = models.BooleanField("全局默认通知通道", default=False, editable=False)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "通知通道"
        verbose_name_plural = "通知通道"
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"], condition=models.Q(is_default=True), name="monitor_unique_default_channel",
            ),
            models.CheckConstraint(
                condition=models.Q(is_default=False) | models.Q(enabled=True), name="monitor_default_channel_enabled",
            ),
        ]

    def __str__(self):
        return self.name


class MonitorTask(models.Model):
    class Source(models.TextChoices):
        GITHUB = "github", "Github"
        GITLAB = "gitlab", "Gitlab"
        GIT = "git", "通用Git"
        WEB = "web", "官网页面正则"
        DIRECTORY = "directory", "HTTP下载目录"
        DOCKER = "docker", "Docker Hub"
        PYPI = "pypi", "PyPI"
        NPM = "npm", "npm"
        MAVEN = "maven", "Maven Central"

    class RegistryAuth(models.TextChoices):
        ANONYMOUS = "anonymous", "匿名访问"
        TOKEN = "token", "令牌认证"

    class GitAuth(models.TextChoices):
        ANONYMOUS = "anonymous", "匿名 HTTPS"
        HTTPS_TOKEN = "https_token", "HTTPS 用户名和 Token"
        SSH_AGENT = "ssh_agent", "SSH agent"
        SSH_KEY = "ssh_key", "SSH 密钥文件"

    class ConnectionStatus(models.TextChoices):
        UNTESTED = "untested", "尚未执行"
        OK = "ok", "成功"
        FAILED = "failed", "失败"
        STALE = "stale", "已过期"

    class Status(models.TextChoices):
        PENDING = "pending", "待建立基线"
        OK = "ok", "正常"
        PARTIAL = "partial", "部分失败"
        FAILED = "failed", "失败"
        PAUSED = "paused", "已暂停"

    RELEASE_SOURCES = (Source.GITHUB, Source.GITLAB)

    name = models.CharField("任务名称", max_length=150)
    config_id = models.UUIDField("配置标识", default=uuid.uuid4, unique=True, editable=False)
    software_group = models.CharField("软件名称或分组", max_length=150, blank=True)
    source = models.CharField("数据源", max_length=16, choices=Source, default=Source.GITHUB)
    owner = models.CharField("GitHub Owner", max_length=100, blank=True, validators=[github_owner])
    repo = models.CharField("GitHub 仓库", max_length=100, blank=True, validators=[github_repo])
    gitlab_api_url = models.CharField("GitLab API 地址", max_length=512, blank=True)
    gitlab_project = models.CharField("GitLab 项目标识", max_length=512, blank=True)
    git_remote_url = models.CharField("Git 远程仓库地址", max_length=2048, blank=True)
    web_url = models.CharField("页面或目录 URL", max_length=2048, blank=True)
    registry_target = models.CharField("包或镜像仓库", max_length=512, blank=True)
    maven_group = models.CharField("groupId", max_length=512, blank=True)
    registry_url = models.CharField("Registry 地址", max_length=2048, blank=True)
    registry_auth = models.CharField("仓库认证方式", max_length=10, choices=RegistryAuth, default=RegistryAuth.ANONYMOUS)
    registry_username = models.CharField("Docker Hub 用户名", max_length=128, blank=True)
    registry_token_encrypted = models.TextField(blank=True, editable=False)
    git_auth = models.CharField("通用 Git 认证", max_length=12, choices=GitAuth, default=GitAuth.ANONYMOUS)
    git_username_env = models.CharField("Git 用户名环境变量", max_length=128, blank=True, validators=[env_name])
    ssh_key_env = models.CharField("SSH 密钥文件环境变量", max_length=128, blank=True, validators=[env_name])
    enabled = models.BooleanField("启用", default=True)
    interval_minutes = models.PositiveIntegerField(
        "检查间隔（分钟）",
        default=15,
        validators=[MinValueValidator(1), MaxValueValidator(525600)],
    )
    proxy = models.ForeignKey(
        "system_settings.ProxyServer", verbose_name="代理", null=True, blank=True,
        on_delete=models.PROTECT, related_name="tasks",
    )
    token_env = models.CharField("Token 环境变量", max_length=128, blank=True, validators=[env_name])
    token_credential = models.ForeignKey(
        CredentialReference, verbose_name="数据源 Token 凭据", null=True, blank=True, on_delete=models.PROTECT,
        related_name="token_tasks",
    )
    git_username_credential = models.ForeignKey(
        CredentialReference, verbose_name="Git 用户名凭据", null=True, blank=True, on_delete=models.PROTECT,
        related_name="username_tasks",
    )
    ssh_key_credential = models.ForeignKey(
        CredentialReference, verbose_name="SSH 密钥路径凭据", null=True, blank=True, on_delete=models.PROTECT,
        related_name="ssh_key_tasks",
    )
    auth_scope = models.CharField("授权范围版本", max_length=128, blank=True)
    failure_alerts_enabled = models.BooleanField("运行故障告警", default=False)
    failure_threshold = models.PositiveSmallIntegerField(
        "连续失败阈值", default=3, validators=[MinValueValidator(1), MaxValueValidator(1000)],
    )
    channels = models.ManyToManyField(WebhookChannel, verbose_name="通知通道", blank=True)
    notify_on_first_check = models.BooleanField(
        "首次检查通知当前版本", default=True,
        help_text="首次正式检查成功后，通知当前选中的版本，同时将其他已存在的版本建立为基线。后续仅通知实际变化。",
    )
    release_summary_enabled = models.BooleanField("启用 AI 摘要", default=False)
    release_summary_provider = models.ForeignKey(
        "system_settings.LLMProvider", verbose_name="LLM 接入配置", null=True, blank=True,
        on_delete=protect_live_summary_provider_references, related_name="monitor_tasks",
    )
    status = models.CharField("汇总状态", max_length=16, choices=Status, default=Status.PENDING)
    next_check_at = models.DateTimeField("下次检查", default=timezone.now, db_index=True)
    check_requested_at = models.DateTimeField("手动排队时间", null=True, blank=True)
    request_revision = models.PositiveIntegerField(default=0)
    connection_requested_at = models.DateTimeField("连接测试排队时间", null=True, blank=True)
    connection_request_revision = models.PositiveIntegerField(default=0)
    connection_checked_at = models.DateTimeField("最近连接测试", null=True, blank=True)
    connection_status = models.CharField("连接测试结果", max_length=8, choices=ConnectionStatus, default=ConnectionStatus.UNTESTED)
    connection_error = models.TextField("连接测试错误", blank=True)
    connection_preview = models.JSONField("提取预览", default=dict, blank=True)
    last_checked_at = models.DateTimeField("最近检查", null=True, blank=True)
    schedule_revision = models.PositiveIntegerField(default=0)
    deleted_at = models.DateTimeField("删除时间", null=True, blank=True, editable=False, db_index=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "监控任务"
        verbose_name_plural = "监控任务"
        ordering = ["name", "pk"]
        permissions = [("operate_monitortask", "可以启停任务并排队执行")]

    @property
    def is_web_source(self):
        return self.source in (self.Source.WEB, self.Source.DIRECTORY)

    @property
    def is_registry_source(self):
        return self.source in (self.Source.DOCKER, self.Source.PYPI, self.Source.NPM, self.Source.MAVEN)

    @property
    def uses_version_detection(self):
        return self.is_web_source or self.is_registry_source

    @property
    def github_repository_url(self):
        return f"https://github.com/{self.owner}/{self.repo}" if self.owner and self.repo else ""

    @property
    def repository(self):
        if self.is_web_source:
            return self.web_url
        if self.is_registry_source:
            return f"{self.maven_group}:{self.registry_target}" if self.source == self.Source.MAVEN else self.registry_target
        if self.source == self.Source.GITLAB:
            return f"{self.gitlab_api_url}/projects/{quote(self.gitlab_project, safe='')}"
        if self.source == self.Source.GIT:
            return self.git_remote_url
        return f"{self.owner}/{self.repo}"

    def __str__(self):
        return self.name


class Detection(models.Model):
    class Kind(models.TextChoices):
        COMMIT = "commit", "Commit"
        RELEASE = "release", "Release"
        TAG = "tag", "Tag"
        VERSION = "version", "版本"

    task = models.ForeignKey(
        MonitorTask, verbose_name="任务", on_delete=models.CASCADE, related_name="detections"
    )
    kind = models.CharField("检测类型", max_length=10, choices=Kind)
    enabled = models.BooleanField("启用", default=True)
    rules = models.JSONField("规则", default=dict, blank=True)
    revision = models.PositiveIntegerField(default=0)
    generation = models.PositiveIntegerField("基线代次", default=1)
    initialized_at = models.DateTimeField("基线建立时间", null=True, blank=True)
    first_check_completed = models.BooleanField(default=False, editable=False)
    last_value = models.JSONField("最近有效观测", null=True, blank=True)
    last_checked_at = models.DateTimeField("最近检查", null=True, blank=True)
    last_success_at = models.DateTimeField("最近成功", null=True, blank=True)
    consecutive_failures = models.PositiveIntegerField("连续失败次数", default=0)
    alert_failure_count = models.PositiveIntegerField("本轮告警计数", default=0)
    first_failed_at = models.DateTimeField("本轮首次失败", null=True, blank=True)
    incident_id = models.UUIDField("当前故障周期", null=True, blank=True)
    error_category = models.CharField("错误类型", max_length=40, blank=True)
    last_error = models.TextField("最近错误", blank=True)
    last_notice = models.CharField("观测提示", max_length=120, blank=True)

    class Meta:
        verbose_name = "检测项"
        verbose_name_plural = "检测项"
        constraints = [
            models.UniqueConstraint(fields=["task", "kind"], name="monitor_unique_detection_kind")
        ]

    def __str__(self):
        return f"{self.task} · {self.get_kind_display()}"


class ObservedObject(models.Model):
    detection = models.ForeignKey(Detection, verbose_name="检测项", on_delete=models.CASCADE)
    generation = models.PositiveIntegerField("基线代次")
    key = models.TextField("对象标识")
    value = models.TextField("对象值")
    details = models.JSONField("详情", default=dict, blank=True)
    upstream_at = models.DateTimeField("上游时间", null=True, blank=True)
    first_seen_at = models.DateTimeField("首次观测")
    last_seen_at = models.DateTimeField("最近观测")

    class Meta:
        verbose_name = "已观测对象"
        verbose_name_plural = "已观测对象"
        constraints = [
            models.UniqueConstraint(
                fields=["detection", "generation", "key"], name="monitor_unique_observed_object"
            )
        ]

    def __str__(self):
        return self.key


class RequestCache(models.Model):
    key = models.CharField(max_length=64, unique=True)
    etag = models.TextField(blank=True)
    last_modified = models.TextField(blank=True)
    payload = models.JSONField(null=True)
    next_url = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class GitHubThrottle(models.Model):
    next_allowed_at = models.DateTimeField(null=True, blank=True)


class GitHubTokenAccount(models.Model):
    fingerprint = models.CharField(max_length=64, primary_key=True)
    account_id = models.PositiveBigIntegerField(null=True)


class GitHubRateLimit(models.Model):
    scope = models.CharField(max_length=128, primary_key=True)
    next_allowed_at = models.DateTimeField()
    consecutive_failures = models.PositiveSmallIntegerField(default=0)


class GitLabThrottle(models.Model):
    instance = models.CharField(max_length=512, primary_key=True)
    next_allowed_at = models.DateTimeField()


class UpdateEvent(models.Model):
    class Type(models.TextChoices):
        INITIAL_OBSERVATION = "initial_observation", "首次观测"
        COMMIT_HEAD_CHANGED = "commit_head_changed", "分支 HEAD 变化"
        RELEASE_PUBLISHED = "release_published", "正式发布"
        RELEASE_PRERELEASED = "release_prereleased", "预发布"
        TAG_CREATED = "tag_created", "新增标签"
        TAG_TARGET_CHANGED = "tag_target_changed", "标签目标变化"
        VERSION_CHANGED = "version_changed", "当前版本变化"
        VERSION_DISCOVERED = "version_discovered", "发现版本"
        DIST_TAG_CHANGED = "dist_tag_changed", "npm dist-tag 指向变化"
        IMAGE_DIGEST_CHANGED = "image_digest_changed", "镜像摘要变化"
        SOURCE_FAILED = "source_failed", "运行故障"
        SOURCE_RECOVERED = "source_recovered", "运行恢复"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    detection = models.ForeignKey(Detection, verbose_name="检测项", on_delete=models.PROTECT)
    task_name = models.CharField("发现时的任务名称", max_length=150)
    repository = models.TextField("发现时的仓库")
    source = models.CharField("发现时的数据源", max_length=16, choices=MonitorTask.Source, default=MonitorTask.Source.GITHUB)
    kind = models.CharField("检测类型", max_length=10, choices=Detection.Kind)
    event_type = models.CharField("事件类型", max_length=30, choices=Type)
    incident_id = models.UUIDField("故障周期", null=True, blank=True, db_index=True)
    old_value = models.TextField("旧值", blank=True)
    new_value = models.TextField("新值")
    details = models.JSONField("详情", default=dict, blank=True)
    url = models.TextField("详情链接", blank=True)
    discovered_at = models.DateTimeField("发现时间", db_index=True)
    upstream_at = models.DateTimeField("上游时间", null=True, blank=True)

    class Meta:
        verbose_name = "更新事件"
        verbose_name_plural = "更新事件"
        ordering = ["-discovered_at"]

    def __str__(self):
        return f"{self.repository} · {self.get_event_type_display()} · {self.new_value}"

    def summary_result(self):
        summary = getattr(self, "release_summary", None)
        return summary.public_result() if summary is not None else {
            "status": "not_generated", "text": "", "provider": None, "provider_id": None,
            "model": "", "generated_at": None, "error": "", "input_truncated": False,
        }

    def webhook_payload(self):
        payload = {
            "event_id": str(self.pk),
            "task_name": self.task_name,
            "repository": self.repository,
            "detection_type": self.kind,
            "event_type": self.event_type,
            "old_value": self.old_value or None,
            "new_value": self.new_value,
            "details_url": self.url or None,
            "details": self.details,
            "discovered_at": self.discovered_at.isoformat(),
            "upstream_at": self.upstream_at.isoformat() if self.upstream_at else None,
        }
        if self.source != MonitorTask.Source.GITHUB or self.event_type == self.Type.INITIAL_OBSERVATION:
            payload["source"] = self.source
        if self.incident_id is not None:
            payload.update(source=self.source, incident_id=str(self.incident_id), new_value=None)
        return payload


class ReleaseSummary(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "等待摘要"
        RUNNING = "running", "生成中"
        SUCCEEDED = "succeeded", "已生成"
        SKIPPED = "skipped", "已跳过"
        FAILED = "failed", "生成失败"
        CANCELED = "canceled", "已取消"

    event = models.OneToOneField(UpdateEvent, primary_key=True, on_delete=models.CASCADE, related_name="release_summary")
    provider_id = models.PositiveBigIntegerField(null=True)
    provider_alias = models.SlugField(max_length=100, blank=True)
    model_name = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=12, choices=Status, default=Status.PENDING)
    input_body = models.TextField(null=True, blank=True)
    input_truncated = models.BooleanField(default=False)
    deadline_at = models.DateTimeField()
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    text = models.TextField(blank=True)
    error = models.CharField(max_length=500, blank=True)

    class Meta:
        indexes = [models.Index(fields=("status", "deadline_at"), name="monitor_summary_due")]

    def public_result(self):
        return {
            "status": self.status, "text": self.text, "provider": self.provider_alias or None,
            "provider_id": self.provider_id, "model": self.model_name,
            "generated_at": self.finished_at if self.status == self.Status.SUCCEEDED else None,
            "error": self.error, "input_truncated": self.input_truncated,
        }


class Delivery(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "待投递"
        RETRY = "retry", "等待重试"
        SENT = "sent", "已送达"
        FAILED = "failed", "失败"
        CANCELED = "canceled", "已取消"

    event = models.ForeignKey(
        UpdateEvent, verbose_name="事件", null=True, blank=True, on_delete=models.PROTECT
    )
    channel = models.ForeignKey(WebhookChannel, verbose_name="通道", on_delete=models.PROTECT)
    payload = models.JSONField("消息内容")
    allow_disabled = models.BooleanField("允许已停用通道的测试投递", default=False)
    target_revision = models.PositiveIntegerField(default=0)
    status = models.CharField("投递状态", max_length=12, choices=Status, default=Status.PENDING)
    attempts = models.PositiveIntegerField("总尝试次数", default=0)
    cycle_attempts = models.PositiveIntegerField("本轮尝试次数", default=0)
    manual_retries = models.PositiveIntegerField("人工补发次数", default=0)
    last_manual_retry_at = models.DateTimeField("最近人工补发", null=True, blank=True)
    next_attempt_at = models.DateTimeField("下次投递", default=timezone.now, null=True, blank=True)
    last_error = models.TextField("最后错误", blank=True)
    response_status = models.PositiveSmallIntegerField("HTTP 状态", null=True, blank=True)
    upstream_request_id = models.CharField("上游请求标识", max_length=200, blank=True)
    upstream_code = models.CharField("上游业务码", max_length=120, blank=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "投递记录"
        verbose_name_plural = "投递记录"
        constraints = [
            models.UniqueConstraint(fields=["event", "channel"], name="monitor_unique_event_delivery")
        ]
        indexes = [models.Index(fields=["status", "next_attempt_at"])]
        permissions = [("retry_delivery", "可以人工补发失败投递")]

    def __str__(self):
        return f"{self.channel} · {self.get_status_display()} #{self.pk}"

    def get_status_display(self):
        if self.status == self.Status.SENT and (self.upstream_request_id or self.upstream_code):
            return "接口已接受"
        return dict(self.Status.choices).get(self.status, self.status)


class DeliveryCooldown(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    next_allowed_at = models.DateTimeField()


class QueueRecord(models.Model):
    class Kind(models.TextChoices):
        CHECK = "check", "立即检查"
        CONNECTION_TEST = "connection_test", "连接测试"
        TEST_NOTIFICATION = "test_notification", "测试通知"
        RETRY_DELIVERY = "retry_delivery", "补发通知"

    class Status(models.TextChoices):
        PENDING = "pending", "已排队"
        RUNNING = "running", "执行中"
        RETRY = "retry", "等待重试"
        SUCCEEDED = "succeeded", "成功"
        FAILED = "failed", "失败"
        CANCELED = "canceled", "已取消"

    batch_id = models.UUIDField("批次", default=uuid.uuid4, editable=False, db_index=True)
    kind = models.CharField("操作", max_length=20, choices=Kind)
    status = models.CharField("状态", max_length=12, choices=Status, default=Status.PENDING)
    object_name = models.CharField("目标", max_length=255)
    task = models.ForeignKey(MonitorTask, verbose_name="监控任务", null=True, blank=True, on_delete=models.SET_NULL)
    delivery = models.ForeignKey(Delivery, verbose_name="投递记录", null=True, blank=True, on_delete=models.SET_NULL)
    revision = models.PositiveIntegerField(null=True, blank=True)
    queued_at = models.DateTimeField("排队时间", default=timezone.now)
    available_at = models.DateTimeField("最早执行时间", null=True, blank=True)
    started_at = models.DateTimeField("开始时间", null=True, blank=True)
    finished_at = models.DateTimeField("结束时间", null=True, blank=True)
    result = models.TextField("执行结果", blank=True)
    error = models.TextField("失败原因", blank=True)

    class Meta:
        verbose_name = "队列记录"
        verbose_name_plural = "队列记录"
        default_permissions = ()
        ordering = ["-queued_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["task", "kind", "revision"], condition=models.Q(kind__in=("check", "connection_test")),
                name="queue_record_task_revision",
            ),
            models.UniqueConstraint(fields=["delivery", "kind", "revision"], name="queue_record_delivery_revision"),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} · {self.object_name}"


class WorkerHeartbeat(models.Model):
    last_seen_at = models.DateTimeField("最近心跳")
    last_check_at = models.DateTimeField("最近执行任务", null=True, blank=True)

    class Meta:
        verbose_name = "Worker 心跳"
        verbose_name_plural = "Worker 心跳"

    def __str__(self):
        return "监控执行器"
