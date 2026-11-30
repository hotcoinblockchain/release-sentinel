from django.core.validators import RegexValidator
from django.db import migrations, models

from sentinel.monitoring.models import credential_alias


def populate_credential_names(apps, schema_editor):
    credential = apps.get_model("monitoring", "CredentialReference")
    credential.objects.using(schema_editor.connection.alias).update(name=models.F("alias"))


class Migration(migrations.Migration):
    dependencies = [("monitoring", "0005_default_notification_channel")]

    operations = [
        migrations.AddField(
            model_name="credentialreference",
            name="name",
            field=models.CharField("名称", blank=True, max_length=150),
        ),
        migrations.AddField(
            model_name="credentialreference",
            name="encrypted_data",
            field=models.TextField(blank=True, editable=False),
        ),
        migrations.RunPython(populate_credential_names, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="credentialreference",
            name="alias",
            field=models.SlugField("别名", default=credential_alias, editable=False, max_length=80, unique=True),
        ),
        migrations.AlterField(
            model_name="credentialreference",
            name="env_name",
            field=models.CharField(
                "环境变量名", blank=True, editable=False, max_length=128,
                validators=[RegexValidator(r"\A[A-Za-z_][A-Za-z0-9_]*\Z", "请输入环境变量名，例如 GITHUB_TOKEN。")],
            ),
        ),
        migrations.AlterField(
            model_name="credentialreference",
            name="kind",
            field=models.CharField(
                "类型", max_length=20,
                choices=[
                    ("token", "API Token"), ("ssh_key", "SSH密钥"), ("account", "通用账号密码"),
                    ("username", "Git 用户名（旧版）"), ("webhook", "Webhook 地址"),
                    ("signing_secret", "飞书／Lark 签名密钥"), ("bot_token", "Telegram Bot Token"),
                ],
            ),
        ),
        migrations.AlterModelOptions(
            name="credentialreference", options={"ordering": ["alias"], "verbose_name": "凭据", "verbose_name_plural": "凭据"},
        ),
    ]
