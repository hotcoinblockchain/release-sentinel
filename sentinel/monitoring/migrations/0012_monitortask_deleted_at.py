from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitoring", "0011_queuerecord"),
    ]

    operations = [
        migrations.AddField(
            model_name="monitortask",
            name="deleted_at",
            field=models.DateTimeField(blank=True, db_index=True, editable=False, null=True, verbose_name="删除时间"),
        ),
    ]
