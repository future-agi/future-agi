# Merge migration for the round-2 integration: joins the two prism 0039 leaves.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0039_merge_0037_agentcc_tool_call_0038_merge_20261217_0524"),
        ("prism", "0039_merge_0038_request_metric_bucket_and_0038_email_alert"),
    ]

    operations = []
