# Merge migration joining the 0161 tracer merge and 0164_merge_20261217_1136.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0161_merge_0160_excerpt_unavailable_and_0160_paused_reason"),
        ("tracer", "0164_merge_20261217_1136"),
    ]

    operations = []
