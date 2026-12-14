from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("prism", "0033_account_pool_model_stores")]
    operations = [
        migrations.AddField(
            model_name="agentccapikey",
            name="metadata_enforcement",
            field=models.CharField(
                choices=[
                    ("off", "Off"),
                    ("log_only", "Log only"),
                    ("reject", "Reject"),
                ],
                db_default="off",
                default="off",
                max_length=10,
            ),
        )
    ]
