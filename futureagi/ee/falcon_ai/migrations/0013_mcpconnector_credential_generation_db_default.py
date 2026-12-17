"""Forward migration ensuring MCPConnector.credential_generation has its PostgreSQL
DEFAULT 0 on databases that applied 0011 before db_default was added."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("falcon_ai", "0012_mcpconnector_oauth_initiated_by"),
    ]

    operations = [
        migrations.RunSQL(
            sql='ALTER TABLE "falcon_ai_mcpconnector" ALTER COLUMN "credential_generation" SET DEFAULT 0;',
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
