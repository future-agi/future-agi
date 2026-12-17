"""Forward migration ensuring AgentccAPIKey.metadata_enforcement has its PostgreSQL
DEFAULT 'off' on databases that applied 0031 before db_default was added."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0041_merge_r5_prism"),
    ]

    operations = [
        migrations.RunSQL(
            sql='ALTER TABLE "agentcc_api_key" ALTER COLUMN "metadata_enforcement" SET DEFAULT \'off\';',
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
