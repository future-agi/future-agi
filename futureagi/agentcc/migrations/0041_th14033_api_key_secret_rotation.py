# Secret rotation for gateway API keys (TH-14033): the hash and display prefix of
# the secret a rotation replaced, when that previous secret stops working, and
# when the key was last rotated. The text columns carry a database default and
# the timestamps are nullable, so adding them is metadata-only.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0040_merge_round2_prism_leaves"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccapikey",
            name="previous_key_hash",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
        migrations.AddField(
            model_name="agentccapikey",
            name="previous_key_prefix",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=20
            ),
        ),
        migrations.AddField(
            model_name="agentccapikey",
            name="previous_key_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccapikey",
            name="secret_rotated_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
