"""Add RlEvaluation.harnesses column with catalog-only db_default=[].

Update safety:
- Brief metadata-only lock on PostgreSQL 11+ (constant db_default).
- Old code inserting rows without `harnesses` receives `[]` from db_default.
- No backfill required (`[]` represents the environment's own agent).
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0203_rl_session_weighted_reward"),
    ]

    operations = [
        migrations.AddField(
            model_name="rlevaluation",
            name="harnesses",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
    ]
