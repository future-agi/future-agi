"""A connect in progress records whose account it signs in: the member's own
(user), or the organization's one shared account an Owner or Admin signs in
(shared). One column with a default; no data moves (every existing row
signs in its member's own account)."""

from django.db import migrations, models


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null"],
    "tables": ["postgres:agentcc_mcp_connect_state"],
    "mitigation": (
        "Adds a NOT NULL mode column with a Python default to agentcc_mcp_connect_state, "
        "which 0058 creates earlier in this release, so the table is empty when this runs "
        "on an upgrade and no row is rewritten. Recovery restores the sealed source "
        "snapshot rather than reversing migrations."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):

    dependencies = [
        ('prism', '0059_mcp_connect_org_client'),
    ]

    operations = [
        migrations.AddField(
            model_name='agentccmcpconnectstate',
            name='mode',
            field=models.CharField(choices=[('user', 'User'), ('shared', 'Shared')], default='user', max_length=8),
        ),
    ]
