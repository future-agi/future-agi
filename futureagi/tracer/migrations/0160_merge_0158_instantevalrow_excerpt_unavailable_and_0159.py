# Merge migration joining instantevalrow_excerpt_unavailable and 0159_merge_20261217_0525.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0158_instantevalrow_excerpt_unavailable"),
        ("tracer", "0159_merge_20261217_0525"),
    ]

    operations = []
