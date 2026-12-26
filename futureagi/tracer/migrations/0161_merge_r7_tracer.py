# Merge migration for the round-7 integration: joins the round-7 tracer merge
# leaf (#9905) with the MetricProjectRefresh.paused_reason db default (#11153).

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0160_merge_r7_tracer"),
        ("tracer", "0160_metricprojectrefresh_paused_reason_db_default"),
    ]

    operations = []
