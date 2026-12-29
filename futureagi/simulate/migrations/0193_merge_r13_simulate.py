# Merge migration for the round-13 integration: joins the RL training run
# db_default migration (#12626) with the release org publishing leaf.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0190_rl_training_runs_and_attempt_db_defaults"),
        ("simulate", "0192_release_org_publishing"),
    ]

    operations = []
