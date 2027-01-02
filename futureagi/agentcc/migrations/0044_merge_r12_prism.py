# Merge migration for the round-12 integration: joins the per-tool MCP
# credential (#12547) and MCP tool revision (#12550) leaves with the
# cap-policy leaf carried by round 11.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0042_agentcc_cap_policy"),
        ("prism", "0042_agentcc_mcp_credential"),
        ("prism", "0042_agentcc_mcp_tool_revision"),
    ]

    operations = []
