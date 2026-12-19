# Merge migration joining the 0160 tracer merge and paused_reason_db_default.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0160_merge_0158_instantevalrow_excerpt_unavailable_and_0159"),
        ("tracer", "0160_metricprojectrefresh_paused_reason_db_default"),
    ]

    operations = []
