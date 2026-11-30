from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("monitoring", "0006_managed_credentials")]

    operations = [
        migrations.AddField(
            model_name="webhookchannel",
            name="encrypted_webhook_url",
            field=models.TextField(blank=True, editable=False),
        ),
        migrations.AddField(
            model_name="webhookchannel",
            name="encrypted_signing_secret",
            field=models.TextField(blank=True, editable=False),
        ),
    ]
