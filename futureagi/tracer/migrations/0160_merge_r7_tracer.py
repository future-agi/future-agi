# Merge migration for the round-7 integration: joins the instant eval row
# excerpt_unavailable field (#9905) with dev's 0159 tracer merge leaf.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0158_instantevalrow_excerpt_unavailable"),
        ("tracer", "0159_merge_20261217_0525"),
    ]

    operations = []
