"""Live PostgreSQL tests for forward db_default restoration (prism 0042,
falcon_ai 0013, simulate 0190) and usage 0046 numeric(16,6) precision widening."""

from __future__ import annotations

import importlib
import uuid
from decimal import Decimal

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from accounts.models.organization import Organization
from agentcc.models.api_key import AgentccAPIKey
from ee.falcon_ai.models import MCPConnector
from ee.usage.models.custom_billing import ScopedCreditGrant, ScopedCreditLedgerEntry
from simulate.models.rl_evaluation import RlEvaluation
from simulate.models.rl_session import RlSession

FORWARD_DB_DEFAULT_COLUMNS = [
    (AgentccAPIKey._meta.db_table, "metadata_enforcement", "'off'"),
    (MCPConnector._meta.db_table, "credential_generation", "0"),
    (RlEvaluation._meta.db_table, "auto_started", "false"),
    (RlSession._meta.db_table, "checkpoint", "''"),
    (RlSession._meta.db_table, "first_message", "''"),
    (RlSession._meta.db_table, "log_error_count", "0"),
    (RlSession._meta.db_table, "log_key", "''"),
    (RlSession._meta.db_table, "log_truncated", "false"),
    (RlSession._meta.db_table, "moves_truncated", "false"),
    (RlSession._meta.db_table, "speech_tool", "''"),
]

SCOPED_CREDIT_NUMERIC_COLUMNS = [
    (ScopedCreditGrant, "remaining_balance_usd"),
    (ScopedCreditLedgerEntry, "amount_usd"),
    (ScopedCreditLedgerEntry, "balance_after_usd"),
]


def _column_default(table: str, column: str) -> tuple[str | None, str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "AND column_name = %s",
            [table, column],
        )
        row = cursor.fetchone()
        assert row is not None, f"Missing column {table}.{column}"
        return row[0], row[1]


def _numeric_precision_scale(table: str, column: str) -> tuple[int | None, int | None]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT numeric_precision, numeric_scale FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "AND column_name = %s",
            [table, column],
        )
        row = cursor.fetchone()
        assert row is not None, f"Missing column {table}.{column}"
        return row[0], row[1]


def _run_migration_sql(module_path: str) -> None:
    mod = importlib.import_module(module_path)
    with connection.cursor() as cursor:
        for op in mod.Migration.operations:
            sql = getattr(op, "sql", None)
            if sql is None and hasattr(op, "database_operations"):
                for db_op in op.database_operations:
                    cursor.execute(db_op.sql)
            elif sql is not None:
                cursor.execute(sql)


@pytest.mark.django_db
def test_forward_db_default_migrations_restore_dropped_defaults_and_are_idempotent():
    """Simulate a pre-backfill DB where historical migrations ran without
    db_default, then run forward migrations 0042/0013/0190 twice."""
    with connection.cursor() as cursor:
        for table, column, _expected in FORWARD_DB_DEFAULT_COLUMNS:
            q_table = connection.ops.quote_name(table)
            q_col = connection.ops.quote_name(column)
            cursor.execute(f"ALTER TABLE {q_table} ALTER COLUMN {q_col} DROP DEFAULT")

    for table, column, _expected in FORWARD_DB_DEFAULT_COLUMNS:
        col_default, is_nullable = _column_default(table, column)
        assert col_default is None, (
            f"{table}.{column} should have no default before replay"
        )
        assert is_nullable == "NO"

    forward_modules = (
        "agentcc.migrations.0042_api_key_metadata_enforcement_db_default",
        "ee.falcon_ai.migrations.0013_mcpconnector_credential_generation_db_default",
        "simulate.migrations.0190_rl_training_runs_and_attempt_db_defaults",
    )
    for mod_path in forward_modules:
        _run_migration_sql(mod_path)

    for table, column, expected in FORWARD_DB_DEFAULT_COLUMNS:
        col_default, is_nullable = _column_default(table, column)
        assert is_nullable == "NO"
        assert col_default is not None
        assert col_default.split("::")[0] == expected

    # Re-running the forward SQL must be a safe, idempotent no-op.
    for mod_path in forward_modules:
        _run_migration_sql(mod_path)

    for table, column, expected in FORWARD_DB_DEFAULT_COLUMNS:
        col_default, _ = _column_default(table, column)
        assert col_default is not None
        assert col_default.split("::")[0] == expected

    # Raw INSERT omitting metadata_enforcement succeeds using restored DB default.
    org = Organization.objects.create(
        name=f"Forward Default Org {uuid.uuid4().hex[:8]}"
    )
    row_id = uuid.uuid4()
    now = timezone.now()
    table = connection.ops.quote_name(AgentccAPIKey._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} "
            "(id, created_at, updated_at, deleted, gateway_key_id, key_prefix, "
            "key_hash, name, owner, status, allowed_models, allowed_providers, "
            "metadata, organization_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                row_id,
                now,
                now,
                False,
                f"gw_{uuid.uuid4().hex[:12]}",
                "sk-fwd",
                f"hash_{uuid.uuid4().hex}",
                "forward-default-insert",
                "owner",
                "active",
                "[]",
                "[]",
                "{}",
                org.pk,
            ],
        )
    assert AgentccAPIKey.objects.get(pk=row_id).metadata_enforcement == "off"


@pytest.mark.django_db
def test_usage_0046_widens_scoped_credit_columns_to_numeric_16_6_idempotently():
    """Verify ScopedCreditGrant & ScopedCreditLedgerEntry columns are numeric(16,6),
    widen cleanly from numeric(14,6), and accept 10-integer-digit USD balances."""
    for model, field_name in SCOPED_CREDIT_NUMERIC_COLUMNS:
        field = model._meta.get_field(field_name)
        assert field.max_digits == 16
        assert field.decimal_places == 6
        assert _numeric_precision_scale(model._meta.db_table, field.column) == (16, 6)

    # Simulate a pre-0046 database still on numeric(14, 6), then run 0046 SQL twice.
    with connection.cursor() as cursor:
        cursor.execute(
            'ALTER TABLE "usage_scopedcreditgrant" '
            'ALTER COLUMN "remaining_balance_usd" TYPE numeric(14, 6);'
        )
        cursor.execute(
            'ALTER TABLE "usage_scopedcreditledgerentry" '
            'ALTER COLUMN "amount_usd" TYPE numeric(14, 6), '
            'ALTER COLUMN "balance_after_usd" TYPE numeric(14, 6);'
        )
    assert _numeric_precision_scale(
        "usage_scopedcreditgrant", "remaining_balance_usd"
    ) == (14, 6)

    mod_path = "ee.usage.migrations.0046_scoped_credit_numeric_16_6"
    _run_migration_sql(mod_path)
    _run_migration_sql(mod_path)

    for model, field_name in SCOPED_CREDIT_NUMERIC_COLUMNS:
        field = model._meta.get_field(field_name)
        assert _numeric_precision_scale(model._meta.db_table, field.column) == (16, 6)

    # Values with 10 integer digits + 6 fractional digits (overflowing numeric(14,6))
    # persist and round-trip cleanly on numeric(16,6).
    org = Organization.objects.create(name=f"Precision Org {uuid.uuid4().hex[:8]}")
    large_balance = Decimal("1234567890.123456")
    grant = ScopedCreditGrant.objects.create(
        organization=org,
        name="Enterprise Grant",
        eligible_categories=["observe"],
        monthly_amount_usd=Decimal("9999999999.99"),
        remaining_balance_usd=large_balance,
    )
    entry = ScopedCreditLedgerEntry.objects.create(
        grant=grant,
        organization=org,
        entry_type="grant",
        category="observe",
        amount_usd=large_balance,
        balance_after_usd=large_balance,
        idempotency_key=f"precision-test-{uuid.uuid4().hex}",
    )
    grant.refresh_from_db()
    entry.refresh_from_db()
    assert grant.remaining_balance_usd == large_balance
    assert entry.amount_usd == large_balance
    assert entry.balance_after_usd == large_balance


@pytest.mark.django_db
def test_usage_0046_preflight_blocks_out_of_range_values():
    """Range preflight in usage 0046 fails with an explicit message before ALTER
    if any row holds a value >= 10^10."""
    org = Organization.objects.create(name=f"Overflow Org {uuid.uuid4().hex[:8]}")
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                'ALTER TABLE "usage_scopedcreditgrant" '
                'ALTER COLUMN "remaining_balance_usd" TYPE numeric(20, 6);'
            )
            now = timezone.now()
            cursor.execute(
                'INSERT INTO "usage_scopedcreditgrant" '
                "(created_at, updated_at, deleted, organization_id, name, "
                "eligible_categories, monthly_amount_usd, remaining_balance_usd, "
                "rollover_unused, months_granted, active) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    now,
                    now,
                    False,
                    org.pk,
                    "Overflow Grant",
                    '["observe"]',
                    Decimal("100.00"),
                    Decimal("10000000000.000000"),
                    False,
                    0,
                    True,
                ],
            )
        with pytest.raises(DatabaseError, match="outside numeric\(16,6\) range"):
            with transaction.atomic():
                _run_migration_sql(
                    "ee.usage.migrations.0046_scoped_credit_numeric_16_6"
                )
        transaction.set_rollback(True)
