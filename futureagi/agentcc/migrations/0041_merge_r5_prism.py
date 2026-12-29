# Merge migration for the round-5 integration: joins the guardrail
# credential encryption branch (#10200) with the round-2 prism leaf.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0037_merge_20261215_1819"),
        ("prism", "0040_merge_round2_prism_leaves"),
    ]

    operations = []
