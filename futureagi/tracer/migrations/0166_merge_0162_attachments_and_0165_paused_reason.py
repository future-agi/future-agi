# Merge migration joining the 0162 and 0165 tracer merge leaves.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0162_merge_0160_attachments_and_0161_paused_reason"),
        ("tracer", "0165_merge_0161_paused_reason_and_0164_merge_20261217_1136"),
    ]

    operations = []
