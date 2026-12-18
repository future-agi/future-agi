# Merge migration for the round-17 integration: joins the MCP approval/SIEM
# feature leaf with the round-14 integration leaf.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0045_agentcc_mcp_approval_and_siem"),
        ("prism", "0046_merge_r14_prism"),
    ]

    operations = []
