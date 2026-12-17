from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('system_settings', '0006_llm_timeout_defaults'),
    ]

    operations = [
        migrations.AddField(
            model_name='llmprovider',
            name='fallback_model',
            field=models.CharField(blank=True, default='', help_text='可选择同一接入提供的 free 模型或输入其他模型 ID。仅在主模型暂时失败时切换一次，留空关闭。费用以接入方为准。', max_length=200, verbose_name='备用摘要模型'),
        ),
    ]
