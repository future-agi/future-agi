"""Forward migration widening ScopedCreditGrant and ScopedCreditLedgerEntry USD
columns to numeric(16, 6) with an explicit range preflight.

Migration 0039 changed ScopedCreditGrant.remaining_balance_usd from
numeric(12, 2) (10 integer digits) to numeric(14, 6) (8 integer digits),
narrowing integer range, alongside ScopedCreditLedgerEntry.amount_usd and
balance_after_usd. Widening all three columns to numeric(16, 6) restores full
10 integer digits with 6 fractional digits. In PostgreSQL, widening from
numeric(14, 6) to numeric(16, 6) is a metadata-only catalog change with no
table rewrite.
"""

from decimal import Decimal

import django.core.validators
from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:usage_scopedcreditgrant",
        "postgres:usage_scopedcreditledgerentry",
    ],
    "mitigation": (
        "Checks ABS(col) < 10^10 preflight before widening remaining_balance_usd, "
        "amount_usd, and balance_after_usd from numeric(14,6) to numeric(16,6) "
        "only when precision or scale differ. Widening numeric(14,6) to "
        "numeric(16,6) in PostgreSQL is a binary-coercible metadata-only catalog "
        "update with no table rewrite; neither table is high-volume, re-runs are "
        "idempotent no-ops, and reverse_sql is RunSQL.noop."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12626#discussion_r4968661272",
    "large_volume_rehearsal": True,
}

WIDEN_SCOPED_CREDIT_NUMERIC_SQL = """
DO $$
DECLARE
    overflow_count bigint;
BEGIN
    SELECT COUNT(*) INTO overflow_count
    FROM "usage_scopedcreditgrant"
    WHERE "remaining_balance_usd" IS NOT NULL
      AND ABS("remaining_balance_usd") >= 10000000000;
    IF overflow_count > 0 THEN
        RAISE EXCEPTION 'usage_scopedcreditgrant.remaining_balance_usd has % row(s) outside numeric(16,6) range', overflow_count;
    END IF;

    SELECT COUNT(*) INTO overflow_count
    FROM "usage_scopedcreditledgerentry"
    WHERE ("amount_usd" IS NOT NULL AND ABS("amount_usd") >= 10000000000)
       OR ("balance_after_usd" IS NOT NULL AND ABS("balance_after_usd") >= 10000000000);
    IF overflow_count > 0 THEN
        RAISE EXCEPTION 'usage_scopedcreditledgerentry has % row(s) outside numeric(16,6) range', overflow_count;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'usage_scopedcreditgrant'
          AND column_name = 'remaining_balance_usd'
          AND (numeric_precision IS DISTINCT FROM 16 OR numeric_scale IS DISTINCT FROM 6)
    ) THEN
        ALTER TABLE "usage_scopedcreditgrant"
            ALTER COLUMN "remaining_balance_usd" TYPE numeric(16, 6);
    END IF;

    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'usage_scopedcreditledgerentry'
          AND column_name IN ('amount_usd', 'balance_after_usd')
          AND (numeric_precision IS DISTINCT FROM 16 OR numeric_scale IS DISTINCT FROM 6)
    ) THEN
        ALTER TABLE "usage_scopedcreditledgerentry"
            ALTER COLUMN "amount_usd" TYPE numeric(16, 6),
            ALTER COLUMN "balance_after_usd" TYPE numeric(16, 6);
    END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0045_epoch_monthly_spend_to_usd_credits"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=WIDEN_SCOPED_CREDIT_NUMERIC_SQL,
                    reverse_sql=migrations.RunSQL.noop,
                ),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name="scopedcreditgrant",
                    name="remaining_balance_usd",
                    field=models.DecimalField(
                        decimal_places=6,
                        default=Decimal("0.00"),
                        max_digits=16,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal("0.00"))
                        ],
                    ),
                ),
                migrations.AlterField(
                    model_name="scopedcreditledgerentry",
                    name="amount_usd",
                    field=models.DecimalField(decimal_places=6, max_digits=16),
                ),
                migrations.AlterField(
                    model_name="scopedcreditledgerentry",
                    name="balance_after_usd",
                    field=models.DecimalField(decimal_places=6, max_digits=16),
                ),
            ],
        ),
    ]
