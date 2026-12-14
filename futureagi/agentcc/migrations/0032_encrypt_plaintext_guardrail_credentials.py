"""
Encrypt guardrail credentials that existing rows hold in plain text.

``token``, ``client_id`` and ``client_secret`` joined the guardrail
SENSITIVE_KEYS. Values saved before that sit in plain text in policy checks
and org config guardrails. Reads now mask them, and a save keeps a masked
value only when an encrypted copy exists, so without this the first save
after the upgrade would drop them.

Policies move each plain-text value into their encrypted blob and keep the
placeholder. Org config checks linked to such a policy then get the
placeholder too, but only where a push restores the same value. Anything
else is left as it was. Running it again changes nothing.
"""

from django.db import migrations

# Update scope: the RunPython reads and rewrites only these two tables.
# Reviewed by QA under the owner's 12-14 delegation (not by a maintainer),
# with a 50k-row rehearsal; the review comment linked below has the evidence.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:agentcc_guardrail_policy",
        "postgres:agentcc_org_config",
    ],
    "mitigation": (
        "Non-atomic RunPython over agentcc_guardrail_policy then agentcc_org_config in "
        "primary-key pages of 500. Each changed row is written by its own single-row "
        "UPDATE, so no table lock and no long transaction. It only moves plain-text "
        "token/client_id/client_secret values into the policy's encrypted blob and puts "
        "the placeholder where a push restores the same value. Rows whose blob cannot "
        "be decrypted, or with no encryption key, are left as they were, and so is a key "
        "whose top-level and config values in one check disagree. A rerun changes "
        "nothing. Reverse is a no-op; recovery restores the source snapshot."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/10200#discussion_r4910241128",
    "large_volume_rehearsal": True,
}


def encrypt_plaintext_guardrail_credentials(apps, schema_editor):
    from agentcc.services.org_config_secrets import encrypt_stored_guardrail_secrets

    encrypt_stored_guardrail_secrets(
        apps.get_model("prism", "AgentccGuardrailPolicy"),
        apps.get_model("prism", "AgentccOrgConfig"),
    )


class Migration(migrations.Migration):
    # Each row is written on its own, so a large table is not held in one
    # long transaction.
    atomic = False

    dependencies = [
        ("prism", "0031_agentcc_api_key_live_partial_index"),
    ]

    operations = [
        migrations.RunPython(
            encrypt_plaintext_guardrail_credentials,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
