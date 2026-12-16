from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0105_hosted_connect_browser_proof"),
    ]

    operations = [
        migrations.AlterField(
            model_name="agentccenduserconnectlink",
            name="proof_hash",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
        migrations.AlterField(
            model_name="agentccenduserconnectlink",
            name="return_url",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=2048
            ),
        ),
        migrations.AlterField(
            model_name="agentcchostedconnectsettings",
            name="return_origins",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
    ]
