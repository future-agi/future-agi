# Merge migration for the round-8 integration: joins the round-7 tracer merge
# leaf with the topics and Why leaf (#10230).

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0161_merge_r7_tracer"),
        ("tracer", "0164_merge_20261217_1136"),
    ]

    operations = []
