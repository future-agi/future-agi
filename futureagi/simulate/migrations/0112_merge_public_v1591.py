# Merge migration joining the release line with public v1.59.1
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0104_agent_fix_variations"),
        ("simulate", "0111_harness_versioning_backfill_state"),
    ]

    operations = []
