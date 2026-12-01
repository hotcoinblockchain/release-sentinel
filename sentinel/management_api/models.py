from django.conf import settings
from django.db import models


class APIKey(models.Model):
    name = models.CharField("名称", max_length=120)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name="所属用户", on_delete=models.CASCADE)
    prefix = models.CharField("标识前缀", max_length=19, unique=True, editable=False)
    token_hash = models.CharField(max_length=64, editable=False)
    enabled = models.BooleanField("启用", default=True)
    expires_at = models.DateTimeField("到期时间", null=True, blank=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    last_used_at = models.DateTimeField("最近使用时间", null=True, blank=True)

    class Meta:
        verbose_name = "API Key"
        verbose_name_plural = "API Key"
        default_permissions = ()
        ordering = ("-created_at", "-pk")

    def __str__(self):
        return self.name
