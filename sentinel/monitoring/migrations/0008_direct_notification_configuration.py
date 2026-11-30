from django.db import migrations, models


def mark_direct_webhooks(apps, schema_editor):
    channels = apps.get_model("monitoring", "WebhookChannel").objects.using(schema_editor.connection.alias)
    channels.exclude(encrypted_webhook_url="").filter(
        signing_credential_id__isnull=True, signing_secret_env="",
    ).update(direct_webhook_config=True)


class Migration(migrations.Migration):
    dependencies = [("monitoring", "0007_channel_webhook_secrets")]

    operations = [
        migrations.AddField(
            model_name="webhookchannel", name="encrypted_bot_token",
            field=models.TextField(blank=True, editable=False),
        ),
        migrations.AddField(
            model_name="webhookchannel", name="direct_webhook_config",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.RunPython(mark_direct_webhooks, migrations.RunPython.noop),
    ]
