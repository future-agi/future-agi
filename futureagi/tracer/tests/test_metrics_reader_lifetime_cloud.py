"""Standalone cloud-only PG16/CH25.8 lifetime qualification, synthetic scope.

Run outside the app pytest configuration (no app services or production data):
  PYTHONPATH=futureagi pytest -c /dev/null --confcutdir=<this-directory> <this-file>
Requires METRICS_READER_CLOUD=1 on the owned disposable test VM. These tests use
real Django transactions and the same lifecycle advisory key, with a tiny
metrics-owned synthetic pin table. They do NOT claim provider/real-model binding.
"""

import hashlib
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

import pytest

from tracer.services.derived_metrics.reader_lifetime import (
    IncapableReadLane,
    PreparedGuardStore,
    ReadBudget,
    ReadCleanupPending,
    ReadReceipt,
    prepare_capture,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("METRICS_READER_CLOUD") != "1", reason="owned cloud VM only"
)

PROJECT = "00000000-0000-0000-0000-000000000151"
LOCK = int.from_bytes(
    hashlib.sha256(f"metric-lifecycle:{PROJECT}".encode()).digest()[:8],
    "big",
    signed=True,
)
PG = {"host": "127.0.0.1", "port": 5432, "user": "postgres", "dbname": "postgres"}
LONG_SQL = "SELECT sleepEachRow(0.1) FROM numbers(30)"


def pg():
    import psycopg

    return psycopg.connect(**PG, autocommit=True)


@dataclass(frozen=True)
class SyntheticCapture:
    receipt_file: str | None = None
    port: int = 5432

    def __call__(self, receipt, budget):
        import django
        from django.conf import settings
        from django.db import connections

        if not settings.configured:
            settings.configure(
                DATABASES={
                    "default": {
                        "ENGINE": "django.db.backends.postgresql",
                        "NAME": "postgres",
                        "USER": "postgres",
                        "HOST": "127.0.0.1",
                        "PORT": self.port,
                        "OPTIONS": {"connect_timeout": 2},
                    }
                },
                INSTALLED_APPS=[],
            )
            django.setup()
        db = connections["default"]

        def capture():
            # Synthetic substitute for capture_pin's model access; the same PG
            # transaction/advisory semantics, never fixture authority for BL01-Q.
            with db.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK])
                cursor.execute(
                    "INSERT INTO metrics_reader_test_pins VALUES (%s)",
                    [receipt.query_id],
                )
            return PROJECT

        try:
            result = prepare_capture(db, receipt, budget, capture)
            if self.receipt_file:
                Path(self.receipt_file).write_text(receipt.query_id)
            return result
        finally:
            db.close()


@pytest.fixture
def budget():
    # Test-only numbers, NOT approved production latency or memory budgets.
    return ReadBudget(3, 5, 12, 3, 2, 128 * 1024**2, 1024**2, 1)


@pytest.fixture
def guards():
    return PreparedGuardStore(PG)


def progress_available():
    # Publication AND erasure both take this same lifecycle lock. A separate
    # connection is the negative control: early release changes False to True.
    with pg() as db:
        with db.transaction():
            acquired = db.execute(
                "SELECT pg_try_advisory_xact_lock(%s)", [LOCK]
            ).fetchone()[0]
            if acquired:
                # Synthetic publication then erasure under the SAME lifecycle
                # lock. This proves follower progress, not full model binding.
                marker = str(uuid4())
                db.execute("INSERT INTO metrics_reader_test_pins VALUES (%s)", [marker])
                db.execute("DELETE FROM metrics_reader_test_pins WHERE id=%s", [marker])
            return acquired


@pytest.mark.parametrize(
    "field,value",
    [
        ("execute_s", 0),
        ("cancel_s", float("inf")),
        ("acquire_s", float("nan")),
        ("release_s", -1),
        ("transport_s", True),
        ("memory_bytes", 0),
        ("result_bytes", 1.5),
        ("threads", False),
    ],
)
def test_budget_refuses_unbounded_values(budget, field, value):
    with pytest.raises(ValueError):
        replace(budget, **{field: value})


def test_capture_backend_must_exit_before_guard_release(guards, budget):
    import psycopg

    receipt = ReadReceipt(str(uuid4()))
    SyntheticCapture()(receipt, budget)
    # Model a late PREPARE acknowledgement: the capture backend is still present.
    # An empty client process list must not let a PG submission land after cleanup.
    with psycopg.connect(**PG, application_name=receipt.gid, autocommit=True):
        with pytest.raises(ReadCleanupPending):
            guards.release(receipt, replace(budget, release_s=0.2))
        assert not progress_available()
    guards.release(receipt, budget)  # fixture knows no CH query was submitted
    assert progress_available()


def test_existing_caller_transaction_is_not_discarded(guards, budget):
    from django.db import connections, transaction

    initial = ReadReceipt(str(uuid4()))
    SyntheticCapture()(initial, budget)
    guards.release(initial, budget)
    db = connections["default"]
    marker = str(uuid4())
    with transaction.atomic():
        with db.cursor() as cursor:
            cursor.execute("INSERT INTO metrics_reader_test_pins VALUES (%s)", [marker])
        with pytest.raises(IncapableReadLane):
            prepare_capture(db, ReadReceipt(str(uuid4())), budget, lambda: None)
        with db.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM metrics_reader_test_pins WHERE id=%s", [marker]
            )
            assert cursor.fetchone()[0] == marker
    with pg() as connection:
        assert (
            connection.execute(
                "DELETE FROM metrics_reader_test_pins WHERE id=%s RETURNING id",
                [marker],
            ).fetchone()[0]
            == marker
        )
    db.close()


def _large_ipc_result():
    return b"synthetic" * 4096


def test_ipc_result_is_byte_bounded_and_worker_reaped():
    from tracer.services.derived_metrics.reader_lifetime import _run_stage

    start = time.monotonic()
    state, value = _run_stage(
        _large_ipc_result,
        (),
        deadline=start + 2,
        reap_deadline=start + 3,
        payload_limit=128,
    )
    assert (state, value) == ("failed", None)
    assert time.monotonic() - start < 3


