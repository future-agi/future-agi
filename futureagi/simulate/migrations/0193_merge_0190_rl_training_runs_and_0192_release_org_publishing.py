# Merge migration joining RL training run db_defaults and release org publishing.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0190_rl_training_runs_and_attempt_db_defaults"),
        ("simulate", "0192_release_org_publishing"),
    ]

    operations = []
