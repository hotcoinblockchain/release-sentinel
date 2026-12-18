from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitoring", "0016_github_rate_limits"),
    ]

    operations = [
        migrations.AddField(
            model_name="releasesummary",
            name="model_attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="releasesummary",
            name="next_attempt_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]