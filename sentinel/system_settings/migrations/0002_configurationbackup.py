from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("system_settings", "0001_initial")]

    operations = [
        migrations.CreateModel(
            name="ConfigurationBackup",
            fields=[],
            options={
                "proxy": True,
                "verbose_name": "备份与还原",
                "verbose_name_plural": "备份与还原",
                "indexes": [],
                "constraints": [],
            },
            bases=("system_settings.logretentionsettings",),
        ),
    ]
