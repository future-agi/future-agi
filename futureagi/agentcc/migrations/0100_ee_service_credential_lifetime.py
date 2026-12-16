from django.db import migrations, models


class Migration(migrations.Migration):
    """CN-3: a service credential's 30-day lifetime and its rotation overlap.

    Both columns are null for existing rows: no expiry by TTL, and a rotated
    row stopped at its rotation (no overlap), exactly as before.
    """

    dependencies = [
        ("prism", "0099_ee_agent_key_adopted_by"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentcceeservicecredential",
            name="expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentcceeservicecredential",
            name="overlap_until",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
