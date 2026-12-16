"""Optimistic vendor state and cascade-safe foreign keys."""

import django.db.models.deletion
from django.db import migrations, models


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null"],
    "tables": ["postgres:prism_agentccmcpvendorbinding", "postgres:prism_agentccmcpvendorconnection"],
    "mitigation": (
        "Adds NOT NULL version, consent_generation and connect_pending columns with "
        "Python defaults to the MCP vendor binding and connection tables, which 0064 "
        "creates earlier in this release, so both are empty when this runs on an upgrade "
        "and no row is rewritten. The two foreign key changes act on the same new tables. "
        "Recovery restores the sealed source snapshot rather than reversing migrations."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [("prism", "0064_mcp_vendor_connections")]

    operations = [
        migrations.AddField(
            model_name="agentccmcpvendorbinding",
            name="version",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="agentccmcpvendorconnection",
            name="consent_generation",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="agentccmcpvendorconnection",
            name="connect_pending",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="agentccmcpvendorbinding",
            name="credential",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.RESTRICT,
                to="prism.agentccmcpcredential",
            ),
        ),
        migrations.AlterField(
            model_name="agentccmcpvendorconnection",
            name="binding",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="connections",
                to="prism.agentccmcpvendorbinding",
            ),
        ),
    ]
