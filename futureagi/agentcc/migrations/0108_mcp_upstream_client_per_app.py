import django.db.models.deletion
from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["constraint", "data_migration"],
    "tables": [
        "postgres:accounts_organization",
        "postgres:agentcc_mcp_upstream_client",
    ],
    "mitigation": (
        "The RunSQL after AddField(app_organization) replaces the foreign key on "
        "agentcc_mcp_upstream_client.app_organization_id under its own name: a DO block "
        "finds it in pg_constraint and pg_attribute, drops it and adds it again as "
        "FOREIGN KEY (app_organization_id) REFERENCES accounts_organization(id) ON DELETE "
        "CASCADE DEFERRABLE INITIALLY DEFERRED, and raises unless it found exactly one "
        "such key. Django's state is unchanged (the model already says CASCADE). It "
        "writes no row. Lock and duration: the migration is one transaction (atomic, the "
        "default). The drop takes ACCESS EXCLUSIVE on both agentcc_mcp_upstream_client "
        "and accounts_organization (PostgreSQL locks the referenced table to drop the "
        "key's triggers), held until commit, so every read and write of both tables waits "
        "for the rest of the migration: the new key's validation scan, the "
        "metadata_digest column and the two unique-index builds. The scan reads every "
        "agentcc_mcp_upstream_client row (app_organization_id was added NULL earlier in "
        "this migration) and the index builds read them again, so time grows with that "
        "table: one row per registered upstream OAuth client. Reverse runs the same block with ON DELETE NO ACTION; reversing "
        "0108 fails while two clients share (issuer, redirect_uri), and a reverse that "
        "succeeds drops app ownership and metadata digests "
        "(docs/release/UPDATE-SAFETY-0108.md). A database that applied the first 0108 "
        "body, which had no RunSQL, keeps the NO ACTION key, because migrate does not run "
        "0108 again: docs/release/sql/0108_app_organization_fk_cascade.sql repairs it; "
        "on Docker Compose bin/update apply runs it after migrations "
        "(deploy/update/remedy_0108.py), and Helm and custom installs run it by hand."
    ),
    "reviewer": "fi-security (AI review session)",
    "review": "release/security/reviews/FA-H-PR14-3-MIGRATION-SAFETY-REVIEW-r1-FISEC.json#sha256=e2d30b0a8ef64bbff72730826cbf26b9991d2896bbc32482e2ebf3a971e49452",
    "large_volume_rehearsal": False,
    "rehearsal_reference": "pending OME-533 staging rehearsal",
}

# Django creates app_organization's foreign key with no ON DELETE in the
# database (NO ACTION, DEFERRABLE INITIALLY DEFERRED); its collector cascades.
# After a rollback, the previous image's Organization hard erase does not know
# this field, so its deferred check would refuse the commit for any organization
# that owns per-app clients. The database cascades instead, still deferred.
# The constraint keeps Django's own (hashed) name, looked up here, and Django's
# migration state is unchanged: the model already says CASCADE.
_REPLACE_APP_ORGANIZATION_FK = """
DO $$
DECLARE
    fk_name text;
    fk_count integer := 0;
BEGIN
    FOR fk_name IN
        SELECT c.conname
          FROM pg_constraint c
          JOIN pg_attribute a
            ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.conrelid = 'agentcc_mcp_upstream_client'::regclass
           AND c.contype = 'f'
           AND a.attname = 'app_organization_id'
    LOOP
        fk_count := fk_count + 1;
        EXECUTE format(
            'ALTER TABLE agentcc_mcp_upstream_client DROP CONSTRAINT %%I', fk_name
        );
        EXECUTE format(
            'ALTER TABLE agentcc_mcp_upstream_client ADD CONSTRAINT %%I '
            'FOREIGN KEY (app_organization_id) REFERENCES accounts_organization(id) '
            '%s DEFERRABLE INITIALLY DEFERRED',
            fk_name
        );
    END LOOP;
    IF fk_count <> 1 THEN
        RAISE EXCEPTION
            'expected one foreign key on agentcc_mcp_upstream_client.app_organization_id, found %%', fk_count;
    END IF;
END
$$;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0025_gcpmarketplaceprocessedevent_gcpmarketplaceaccount_and_more"),
        ("prism", "0107_mcp_registration_host"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="agentccmcpupstreamclient",
            name="agentcc_mcp_upstream_client_one_per_issuer",
        ),
        migrations.AddField(
            model_name="agentccmcpupstreamclient",
            name="app_organization",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="accounts.organization",
            ),
        ),
        migrations.RunSQL(
            sql=_REPLACE_APP_ORGANIZATION_FK % "ON DELETE CASCADE",
            reverse_sql=_REPLACE_APP_ORGANIZATION_FK % "ON DELETE NO ACTION",
        ),
        migrations.AddField(
            model_name="agentccmcpupstreamclient",
            name="metadata_digest",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
        migrations.AddConstraint(
            model_name="agentccmcpupstreamclient",
            constraint=models.UniqueConstraint(
                condition=models.Q(("app_organization__isnull", True)),
                fields=("issuer", "redirect_uri"),
                name="agentcc_mcp_upstream_client_one_per_issuer",
            ),
        ),
        migrations.AddConstraint(
            model_name="agentccmcpupstreamclient",
            constraint=models.UniqueConstraint(
                condition=models.Q(("app_organization__isnull", False)),
                fields=("issuer", "redirect_uri", "app_organization"),
                name="agentcc_mcp_upstream_client_one_per_app",
            ),
        ),
    ]
