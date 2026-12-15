# Database defaults for the account pool record's model stores, so rows written
# by code that does not know these columns (an older release during a rolling
# deploy, or after a rollback) still get their defaults.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0035_merge_20261214_0350"),
    ]

    operations = [
        migrations.AlterField(
            model_name="agentccaccountpoolrecord",
            name="user_models",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
        migrations.AlterField(
            model_name="agentccaccountpoolrecord",
            name="discovered_models",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
        migrations.AlterField(
            model_name="agentccaccountpoolrecord",
            name="models_verified",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
