# Merge migration for the round-9 integration on round 8: joins the round-8
# tracer merge leaf with the round-9 attachments merge leaf (#8370).

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0162_merge_r9_tracer"),
        ("tracer", "0165_merge_r8_tracer"),
    ]

    operations = []
