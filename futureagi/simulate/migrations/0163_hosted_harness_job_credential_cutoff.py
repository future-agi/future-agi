from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0162_alter_harnessagentversionruntime_source_kind"),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
                ALTER TABLE simulate_hosted_harness_job
                    ADD COLUMN credentials_revoked_through integer NOT NULL DEFAULT 0,
                    ADD CONSTRAINT harness_credential_cutoff_nonnegative
                        CHECK (credentials_revoked_through >= 0) NOT VALID;
            """,
            reverse_sql="""
                ALTER TABLE simulate_hosted_harness_job
                    DROP COLUMN credentials_revoked_through;
            """,
            state_operations=[
                migrations.AddField(
                    model_name="hostedharnessjob",
                    name="credentials_revoked_through",
                    field=models.PositiveIntegerField(
                        default=0, db_default=0, editable=False
                    ),
                ),
            ],
        ),
        migrations.RunSQL(
            sql="""
                CREATE FUNCTION simulate_keep_harness_credential_cutoff()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    NEW.credentials_revoked_through := GREATEST(
                        OLD.credentials_revoked_through, NEW.credentials_revoked_through
                    );
                    RETURN NEW;
                END;
                $$;
                CREATE TRIGGER keep_harness_credential_cutoff
                BEFORE UPDATE OF credentials_revoked_through
                ON simulate_hosted_harness_job
                FOR EACH ROW WHEN (
                    NEW.credentials_revoked_through < OLD.credentials_revoked_through
                ) EXECUTE FUNCTION simulate_keep_harness_credential_cutoff();
            """,
            reverse_sql="""
                DROP TRIGGER keep_harness_credential_cutoff
                ON simulate_hosted_harness_job;
                DROP FUNCTION simulate_keep_harness_credential_cutoff();
            """,
        ),
    ]
