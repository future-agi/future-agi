# Merge migration for the round-9 integration: joins the round-7 tracer merge
# leaf with the attachments merge leaf (#8370).

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0160_merge_attachments_and_dev"),
        ("tracer", "0161_merge_r7_tracer"),
    ]

    operations = []
