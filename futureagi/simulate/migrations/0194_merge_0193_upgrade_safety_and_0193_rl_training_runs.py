# Merge migration joining the two 0193 simulate merge leaves.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0193_merge_0189_upgrade_safety_and_0192"),
        ("simulate", "0193_merge_0190_rl_training_runs_and_0192_release_org_publishing"),
    ]

    operations = []
