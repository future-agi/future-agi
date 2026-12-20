# Merge migration for the round-14 integration: joins the MCP approvals
# (#12543), SIEM export (#12548), managed-tool price rates (#12555) and MCP
# vendor connections (#12583) leaves with the round-13 merge.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0042_agentcc_mcp_approval"),
        ("prism", "0042_agentcc_siem"),
        ("prism", "0042_managed_tool_price_rate"),
        ("prism", "0043_agentcc_mcp_vendor"),
        ("prism", "0045_merge_r13_prism"),
    ]

    operations = []
