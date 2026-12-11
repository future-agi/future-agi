# TEMPORARY diagnostic, removed before review.
"""What the smart filter's evidence statement costs on the test ClickHouse.

Sends one real grounding request, set up as in the smart filter's recording
tests, then reads the server's own record of the evidence statement
(``system.query_log``, rows whose text holds ``groupUniqArrayIf``) and the
client's record of each evidence statement it sent (timeout handed, time taken,
failure). Both are recorded as junit properties (``record_property``), not
asserted: this test never fails on a number, and skips where the server keeps
no query log.
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from conftest import _ch_test_native_client
from tracer.services import simulation_recordings
from tracer.services.clickhouse.v2 import get_v2_config
from tracer.tests.test_recording_smart_filter import (
    RECORDINGS_KEY,
    grounding,  # noqa: F401 - a fixture, used by name
    seed_kept_and_withheld,
    seeded,  # noqa: F401 - a fixture, used by name
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

# The profile events recorded for each statement; one the server does not
# count reads as 0.
PROFILE_EVENTS = (
    "RealTimeMicroseconds",
    "UserTimeMicroseconds",
    "SystemTimeMicroseconds",
    "OSCPUWaitMicroseconds",
    "OSIOWaitMicroseconds",
    "NetworkSendElapsedMicroseconds",
    "NetworkReceiveElapsedMicroseconds",
    "SelectedParts",
    "SelectedRows",
    "SelectedBytes",
    "QueryProfilerRuns",
)

_QUERY_LOG_COLUMNS = ", ".join(
    [
        "toString(type) AS type",
        "toString(event_time_microseconds) AS event_time",
        "current_database",
        "query_duration_ms",
        "read_rows",
        "read_bytes",
        "memory_usage",
        "exception_code",
        *(f"ProfileEvents['{name}'] AS {name}" for name in PROFILE_EVENTS),
    ]
)
_QUERY_LOG_WHERE = " AND ".join(
    [
        "event_time_microseconds >= fromUnixTimestamp64Micro(%(since)s)",
        "current_database = %(database)s",
        "type IN ('QueryFinish', 'ExceptionWhileProcessing')",
        "position(query, 'groupUniqArrayIf') > 0",
        "position(query, 'system.query_log') = 0",
    ]
)
QUERY_LOG_SQL = (
    f"SELECT {_QUERY_LOG_COLUMNS} FROM system.query_log "
    f"WHERE {_QUERY_LOG_WHERE} ORDER BY event_time_microseconds"
)


class EvidenceClientLog:
    """Stands in for ``simulation_recordings.evidence_execute``, passing every
    statement on, and records for each its kind, the timeout handed, the time
    it took on the client and how it ended."""

    def __init__(self) -> None:
        self.base = simulation_recordings.evidence_execute
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        sql: str,
        params: dict[str, Any],
        settings: dict[str, Any],
        timeout_ms: int,
    ) -> list[dict[str, Any]]:
        call: dict[str, Any] = {
            "kind": "evidence" if "groupUniqArrayIf" in sql else "probe",
            "timeout_ms": timeout_ms,
        }
        started = time.perf_counter()
        try:
            rows = self.base(sql, params, settings, timeout_ms)
        except BaseException as exc:
            call["error"] = type(exc).__name__
            raise
        else:
            call["rows"] = len(rows)
            return rows
        finally:
            call["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
            self.calls.append(call)


def test_tmp_evidence_statement_query_log(
    auth_client,
    seeded,  # noqa: F811
    organization,
    workspace,
    grounding,  # noqa: F811
    monkeypatch,
    record_property,
):
    seed_kept_and_withheld(seeded, organization, workspace)
    client_log = EvidenceClientLog()
    monkeypatch.setattr(simulation_recordings, "evidence_execute", client_log)
    database = get_v2_config()["database"]

    with _ch_test_native_client(database=database) as admin:
        try:
            since = admin.execute("SELECT toUnixTimestamp64Micro(now64(6))")[0][0]
        except Exception as exc:  # noqa: BLE001 - a diagnostic never fails
            pytest.skip(f"server clock unavailable ({type(exc).__name__})")

        response = grounding.ask(auth_client, seeded, RECORDINGS_KEY)

        record_property("evidence_response_status", str(response.status_code))
        record_property("evidence_client_calls", json.dumps(client_log.calls))
        try:
            admin.execute("SYSTEM FLUSH LOGS")
            rows, columns = admin.execute(
                QUERY_LOG_SQL,
                {"since": since, "database": database},
                with_column_types=True,
            )
        except Exception as exc:  # noqa: BLE001 - a diagnostic never fails
            record_property("evidence_query_log_error", type(exc).__name__)
            pytest.skip(f"query log unavailable ({type(exc).__name__})")

    names = [column[0] for column in columns]
    logged = [dict(zip(names, row, strict=True)) for row in rows]
    record_property("evidence_query_log", json.dumps(logged, default=str))
