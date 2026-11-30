from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


def initialize_policy(apps, schema_editor):
    settings = apps.get_model("system_settings", "LogRetentionSettings")
    settings.objects.using(schema_editor.connection.alias).create(pk=1)


class Migration(migrations.Migration):
    initial = True
    dependencies = []

    operations = [
        migrations.CreateModel(
            name="LogRetentionSettings",
            fields=[
                ("id", models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ("retention_days", models.PositiveIntegerField(
                    "保留天数", blank=True, null=True, validators=[MinValueValidator(1), MaxValueValidator(36500)],
                )),
                ("last_cleanup_at", models.DateTimeField("最近完成清理", blank=True, editable=False, null=True)),
            ],
            options={
                "verbose_name": "日志清理",
                "verbose_name_plural": "日志清理",
                "constraints": [
                    models.CheckConstraint(condition=models.Q(id=1), name="system_settings_single_log_retention_policy"),
                    models.CheckConstraint(
                        condition=models.Q(retention_days__isnull=True) | models.Q(retention_days__range=(1, 36500)),
                        name="system_settings_log_retention_days_valid",
                    ),
                ],
            },
        ),
        migrations.RunPython(initialize_policy, migrations.RunPython.noop),
    ]
