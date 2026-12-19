# Merge migration joining 0042 cap_policy, mcp_credential, and mcp_tool_revision.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0042_agentcc_cap_policy"),
        ("prism", "0042_agentcc_mcp_credential"),
        ("prism", "0042_agentcc_mcp_tool_revision"),
    ]

    operations = []
