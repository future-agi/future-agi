# Merge migration joining 0037_merge_20261215_1819 and the 0040 prism merge.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0037_merge_20261215_1819"),
        ("prism", "0040_merge_0039_tool_call_and_0039_request_metric_bucket"),
    ]

    operations = []
