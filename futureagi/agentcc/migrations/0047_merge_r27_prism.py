# Merge migration for the round-27 integration: joins the platform-key column
# on agentcc API keys (#12856) with the round-14 merge leaf.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0045_agentcc_api_key_platform_key"),
        ("prism", "0046_merge_r14_prism"),
    ]

    operations = []
