# Merge migration joining 0160_merge_attachments_and_dev and the 0161 tracer merge.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0160_merge_attachments_and_dev"),
        ("tracer", "0161_merge_0160_excerpt_unavailable_and_0160_paused_reason"),
    ]

    operations = []
