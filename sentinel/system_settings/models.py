import ipaddress
import re

import httpx
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q


MAX_RETENTION_DAYS = 36500


class LogRetentionSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    retention_days = models.PositiveIntegerField(
        "保留天数", null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(MAX_RETENTION_DAYS)],
    )
    last_cleanup_at = models.DateTimeField("最近完成清理", null=True, blank=True, editable=False)

    class Meta:
        verbose_name = "日志清理"
        verbose_name_plural = "日志清理"
        constraints = [
            models.CheckConstraint(condition=Q(id=1), name="system_settings_single_log_retention_policy"),
            models.CheckConstraint(
                condition=Q(retention_days__isnull=True) | Q(retention_days__range=(1, MAX_RETENTION_DAYS)),
                name="system_settings_log_retention_days_valid",
            ),
        ]

    def __str__(self):
        return "日志清理"


class ConfigurationBackup(LogRetentionSettings):
    # A proxy gives the backup page its own entry in the System Settings admin menu.
    class Meta:
        proxy = True
        verbose_name = "备份与还原"
        verbose_name_plural = "备份与还原"


def validate_proxy_host(value):
    try:
        if "%" not in value:
            ipaddress.ip_address(value)
            return
    except ValueError:
        pass
    try:
        hostname = value.encode("idna").decode("ascii").removesuffix(".")
    except UnicodeError:
        hostname = ""
    label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    if not hostname or len(hostname) > 253 or not all(re.fullmatch(label, part) for part in hostname.split(".")):
        raise ValidationError("请输入 IP 地址或域名。")


def validate_proxy_credentials(scheme, username, password):
    if not username or not password:
        raise ValidationError("请输入代理用户名和密码。")
    if scheme == "socks5":
        if any(len(value.encode("utf-8")) > 255 for value in (username, password)):
            raise ValidationError("SOCKS5 的用户名和密码分别最多为 255 字节。")
    elif ":" in username:
        raise ValidationError("HTTP 和 HTTPS 代理的用户名不能含有冒号。")


class ProxyServer(models.Model):
    class Scheme(models.TextChoices):
        HTTP = "http", "HTTP"
        HTTPS = "https", "HTTPS"
        SOCKS5 = "socks5", "SOCKS5"

    class Auth(models.TextChoices):
        NONE = "none", "无认证"
        PASSWORD = "password", "用户名密码"

    name = models.CharField("名称", max_length=150)
    alias = models.SlugField("唯一别名", max_length=100, unique=True, help_text="用于任务配置导入和导出。")
    scheme = models.CharField(
        "协议", max_length=6, choices=Scheme, default=Scheme.HTTP,
        help_text="HTTP 通过 HTTP 连接代理，可访问 HTTP 或 HTTPS 目标。"
        "HTTPS 通过 TLS 连接代理服务器，再访问目标。SOCKS5 默认由代理解析目标域名。",
    )
    host = models.CharField(
        "服务器地址", max_length=253, validators=[validate_proxy_host],
        help_text="填写 worker 可访问的 IP 或域名。127.0.0.1 指 worker 所在主机或容器，不是打开后台页面的电脑。",
    )
    port = models.PositiveIntegerField("端口", validators=[MinValueValidator(1), MaxValueValidator(65535)])
    auth = models.CharField("认证方式", max_length=8, choices=Auth, default=Auth.NONE)
    username = models.CharField("用户名", max_length=255, blank=True)
    encrypted_password = models.TextField(blank=True, editable=False)
    enabled = models.BooleanField("启用", default=True)
    notes = models.TextField("备注", blank=True)

    class Meta:
        verbose_name = "代理管理"
        verbose_name_plural = "代理管理"
        ordering = ("name", "pk")
        constraints = [
            models.CheckConstraint(condition=Q(port__range=(1, 65535)), name="proxy_server_port_valid"),
        ]

    def __str__(self):
        status = "" if self.enabled else "（已停用）"
        return f"{self.name} · {self.get_scheme_display()}{status}"


def validate_llm_base_url(value):
    try:
        url = httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        raise ValidationError("请输入有效的 HTTP 或 HTTPS API Base URL。") from None
    if url.scheme not in ("http", "https") or not url.host:
        raise ValidationError("请输入有效的 HTTP 或 HTTPS API Base URL。")
    if url.userinfo or "?" in value or "#" in value:
        raise ValidationError("API Base URL 不可包含认证信息、查询参数或片段。")


class LLMProvider(models.Model):
    class OutputTokenParameter(models.TextChoices):
        MAX_TOKENS = "max_tokens", "max_tokens"
        MAX_COMPLETION_TOKENS = "max_completion_tokens", "max_completion_tokens"

    name = models.CharField("名称", max_length=150)
    alias = models.SlugField("唯一别名", max_length=100, unique=True, help_text="用于监控任务引用。")
    enabled = models.BooleanField("启用", default=True)
    base_url = models.CharField(
        "API Base URL", max_length=500, validators=[validate_llm_base_url],
        help_text="OpenAI-compatible 接口地址，通常以 /v1 结尾。",
    )
    encrypted_api_key = models.TextField(blank=True, editable=False)
    model = models.CharField("模型名称", max_length=200)
    fallback_model = models.CharField(
        "备用摘要模型", max_length=200, blank=True, default="",
        help_text="可选择同一接入提供的 free 模型或输入其他模型 ID。仅在主模型暂时失败时切换一次，留空关闭。费用以接入方为准。",
    )
    proxy = models.ForeignKey(
        ProxyServer, verbose_name="代理", on_delete=models.PROTECT, related_name="llm_providers", null=True, blank=True,
    )
    timeout_seconds = models.PositiveSmallIntegerField(
        "请求超时（秒）", default=45, validators=[MinValueValidator(1), MaxValueValidator(120)],
    )
    wait_seconds = models.PositiveSmallIntegerField(
        "通知等待摘要上限（秒）", default=75, validators=[MinValueValidator(1), MaxValueValidator(300)],
    )
    max_input_chars = models.PositiveIntegerField(
        "正文输入上限（字符）", default=20000, validators=[MinValueValidator(256), MaxValueValidator(200000)],
    )
    max_output_tokens = models.PositiveSmallIntegerField(
        "生成上限（tokens）", default=800, validators=[MinValueValidator(1), MaxValueValidator(8192)],
    )
    output_token_parameter = models.CharField(
        "输出上限参数", max_length=21, choices=OutputTokenParameter, default=OutputTokenParameter.MAX_TOKENS,
    )

    class Meta:
        verbose_name = "LLM 接入"
        verbose_name_plural = "LLM 接入"
        ordering = ("name", "pk")

    def clean(self):
        super().clean()
        if self.fallback_model:
            if self.fallback_model == self.model:
                raise ValidationError({"fallback_model": "备用模型需要与主模型不同。"})
            if not self.fallback_model.isprintable() or self.fallback_model.strip() != self.fallback_model:
                raise ValidationError({"fallback_model": "备用模型 ID 不能包含控制字符或首尾空白。"})

    @property
    def is_available(self):
        return self.enabled and (self.proxy_id is None or self.proxy.enabled)

    def __str__(self):
        return self.name
