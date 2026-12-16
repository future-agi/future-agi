"""Add an empty binding, never infer consent from a legacy saved method.

Existing receipts remain unbound and cannot authorize a payment. Only a fresh
explicit acknowledgement records the account's current payment method.
"""

from django.db import migrations, models


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null"],
    "tables": ["postgres:agentcc_auto_reload_consent"],
    "mitigation": (
        "Adds a NOT NULL payment_method_id column with an empty-string Python default to "
        "agentcc_auto_reload_consent, which 0052 creates earlier in this release, so it "
        "is empty when this runs on an upgrade and no row is rewritten. "
        "Recovery restores the sealed source snapshot rather than reversing migrations."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [("prism", "0078_merge_w11_webhook_credentials")]

    operations = [
        migrations.AddField(
            model_name="agentccautoreloadconsent",
            name="payment_method_id",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
    ]
