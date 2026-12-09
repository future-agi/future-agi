from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("simulate", "0113_sdk_prompt_chat_send")]

    operations = [
        migrations.AddField(
            model_name="chatmessagemodel",
            name="has_sdk_prompt_receipt",
            field=models.BooleanField(default=False, db_default=False),
        ),
    ]
