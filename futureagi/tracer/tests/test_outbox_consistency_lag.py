"""Outbox health against disposable PostgreSQL and ClickHouse, without a worker.

Use tfc.settings.test and a pytest-owned PG_TEST_DB without a CDC installation.
Use the test compose ClickHouse with FI_CH_TEST_SIDECAR_NATIVE_PORT=19000 (or
CH25_NATIVE_PORT for an isolated, non-forwarded native port). Tests create a
unique CH database and use shipped CDC DDL; only the replication engine is
replaced. PostgreSQL rolls the outbox DDL and rows back after each test.
"""

import subprocess
import sys
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import pytest
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext

from tracer.services.clickhouse import oss_outbox_cdc as cdc
from tracer.tests import test_clickhouse_health_lag_sample as mirrors

pytestmark = [pytest.mark.integration, pytest.mark.django_db]
configure = mirrors.configure
TABLES = mirrors.CDC_TABLES


def test_consistency_import_ignores_outbox_batch_setting(monkeypatch):
    monkeypatch.setenv("FI_CDC_DRAIN_BATCH", "not-an-integer")
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import django; django.setup(); import tracer.services.clickhouse.consistency",
        ],
        check=True,
    )


@pytest.fixture
def checker(configure, monkeypatch):
    from conftest import _ch_test_native_client, _ch_test_owned_database

    monkeypatch.setenv("FI_CDC_MODE", "outbox")
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.fi_cdc_outbox')")
        assert cursor.fetchone() == (None,), "expected a test DB without CDC installed"

    with ExitStack() as stack:
        try:
            database = stack.enter_context(_ch_test_owned_database("test_outbox_lag_"))
            admin = stack.enter_context(_ch_test_native_client(database=database))
        except pytest.skip.Exception as exc:
            pytest.fail(f"a disposable ClickHouse is required: {exc}")
        mirrors._create_mirrors(admin)
        source = mirrors._probe_client(admin, database)
        stack.callback(source.close)
        yield configure(source), admin


@pytest.fixture
def outbox(checker):
    with connection.cursor() as cursor:
        cursor.execute(cdc.TABLES_DDL[0])


@pytest.fixture
def capture(outbox):
    """Arm the shipped capture triggers on every mirrored source table."""
    with connection.cursor() as cursor:
        for name, body in cdc.FUNCTIONS.items():
            cursor.execute(
                f"CREATE OR REPLACE FUNCTION public.{name}() RETURNS trigger "
                f"LANGUAGE plpgsql AS $fi_cdc${body}$fi_cdc$"
            )
        for table in TABLES:
            for name in cdc.TRIGGERS:
                cursor.execute(cdc.create_trigger_sql(table, name))


def _seed_mirrors(admin, ages):
    now = datetime.now(UTC).replace(microsecond=0)
    for table, age in zip(TABLES, ages, strict=True):
        admin.execute(
            f"INSERT INTO {table} (id, created_at, updated_at, _peerdb_synced_at) "
            "SELECT generateUUIDv4(), now64(3), now64(3), "
            "toDateTime64(%(epoch)s, 6, 'UTC')",
            {"epoch": int(now.timestamp()) - age},
        )
    return now


def _assert_age(value, expected, start):
    # Allow only the actual wall time spent seeding and probing, not a large
    # fixed tolerance that could hide selection of the wrong pending row.
    assert expected <= value <= expected + (datetime.now(UTC) - start).total_seconds()


def test_idle_caught_up_is_healthy(checker, capture):
    health, admin = checker
    _seed_mirrors(admin, (600, 600, 600))
    result = health.get_health_status()
    assert result.status == "healthy"
    assert result.details["checks"] == {f"legacy.{t}": "ready" for t in TABLES}
    assert result.cdc_lag == dict.fromkeys(TABLES, 0.0)
    assert result.cdc_lag_verified == dict.fromkeys(TABLES, True)


@pytest.mark.parametrize(
    "ddl",
    [
        "DROP TRIGGER fi_cdc_upd ON public.trace_session",
        "ALTER TABLE public.trace_session DISABLE TRIGGER fi_cdc_upd",
    ],
    ids=["dropped", "disabled"],
)
def test_empty_outbox_without_armed_capture_is_not_caught_up(checker, capture, ddl):
    health, admin = checker
    _seed_mirrors(admin, (600, 600, 600))
    with connection.cursor() as cursor:
        cursor.execute(ddl)
    result = health.get_health_status()
    assert result.status == "unhealthy"
    assert result.details["checks"] == {
        "legacy.tracer_trace": "ready",
        "legacy.trace_session": "unavailable",
        "legacy.tracer_eval_logger": "ready",
    }
    assert result.cdc_lag == {
        "tracer_trace": 0.0,
        "trace_session": -1.0,
        "tracer_eval_logger": 0.0,
    }
    assert result.cdc_lag_verified == {
        "tracer_trace": True,
        "trace_session": False,
        "tracer_eval_logger": True,
    }


def test_trigger_read_error_is_not_caught_up(checker, capture, monkeypatch):
    health, admin = checker
    _seed_mirrors(admin, (600, 600, 600))

    def refuse(pg, tables):
        raise DatabaseError("catalog read refused")

    monkeypatch.setattr(cdc, "capture_state", refuse)
    result = health.get_health_status()
    assert result.status == "unhealthy"
    assert result.details["checks"] == {f"legacy.{t}": "unavailable" for t in TABLES}
    assert result.cdc_lag == dict.fromkeys(TABLES, -1.0)
    assert result.cdc_lag_verified == dict.fromkeys(TABLES, False)


def test_pending_head_bounds_each_mirrors_lag(checker, outbox):
    health, admin = checker
    start = _seed_mirrors(admin, (600, 600, 5))
    with connection.cursor() as cursor:
        for age in (120, 10):
            cursor.execute(
                "INSERT INTO fi_cdc_outbox (table_name, pk, op, captured_at) "
                "VALUES (%s, %s, 'U', %s)",
                [TABLES[0], str(age), start - timedelta(seconds=age)],
            )

    with CaptureQueriesContext(connection) as queries:
        result = health.get_health_status()
    assert result.status == "degraded"
    for table, expected, state in zip(
        TABLES, (120, 120, 5), ("lagging", "lagging", "ready"), strict=True
    ):
        assert result.details["checks"][f"legacy.{table}"] == state
        _assert_age(result.cdc_lag[table], expected, start)
    assert result.cdc_lag_verified == dict.fromkeys(TABLES, True)
    assert len([q for q in queries if cdc.OUTBOX in q["sql"].lower()]) == 1


def test_outbox_read_error_is_not_caught_up(checker):
    health, admin = checker
    _seed_mirrors(admin, (5, 5, 5))
    # The fixture verified the relation is absent: PG itself rejects the read.
    result = health.get_health_status()
    assert result.clickhouse_connected
    assert result.status != "healthy"
    assert result.details["checks"] == {f"legacy.{t}": "unavailable" for t in TABLES}
    assert result.cdc_lag == dict.fromkeys(TABLES, -1.0)
    assert result.cdc_lag_verified == dict.fromkeys(TABLES, False)


def test_peerdb_uses_last_sync_even_with_empty_outbox(checker, outbox, monkeypatch):
    monkeypatch.setenv("FI_CDC_MODE", "peerdb")
    health, admin = checker
    start = _seed_mirrors(admin, (600, 600, 600))
    with CaptureQueriesContext(connection) as queries:
        result = health.get_health_status()
    assert result.status == "degraded"
    assert result.details["checks"] == {f"legacy.{t}": "lagging" for t in TABLES}
    for table in TABLES:
        _assert_age(result.cdc_lag[table], 600, start)
    assert result.cdc_lag_verified == dict.fromkeys(TABLES, True)
    assert not any(cdc.OUTBOX in q["sql"].lower() for q in queries)
