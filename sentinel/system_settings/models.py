import ipaddress
import re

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
