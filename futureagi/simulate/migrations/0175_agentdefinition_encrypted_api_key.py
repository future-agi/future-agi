from django.db import migrations

import simulate.models.fields


class Migration(migrations.Migration):
    """Store AgentDefinition.api_key as ciphertext in a text column.

    Schema only: varchar(255) becomes text in the same column, which
    PostgreSQL changes without rewriting the table, because Fernet ciphertext
    is longer than the key it holds. No existing row is converted here, so
    rows written before the deploy stay readable by a process still on the
    previous build. The new code reads both ciphertext and legacy plaintext;
    the ``encrypt_agent_api_keys`` command converts the existing rows once
    every process runs this build.
    """

    dependencies = [
        ("simulate", "0174_surface_kind_artifact_sources_db_defaults"),
    ]

    operations = [
        migrations.AlterField(
            model_name="agentdefinition",
            name="api_key",
            field=simulate.models.fields.EncryptedTokenField(
                blank=True,
                help_text="API key for the agent",
                max_length=255,
                null=True,
            ),
        ),
    ]
