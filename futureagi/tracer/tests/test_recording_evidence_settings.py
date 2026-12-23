"""Tests for recording evidence per-query settings and effective setting checks."""

from __future__ import annotations

import uuid

import pytest

from tracer.services import simulation_recordings
from tracer.services.clickhouse.read_deadline import ReadDeadline
from tracer.services.simulation_recordings import (
    PROBE_OVERFLOW_SETTINGS,
    PROBE_ROW_SETTINGS,
    TraceEvidenceUnavailable,
    candidate_probe_statement,
    capped_candidate_probe_statement,
    evidence_statement,
    evidence_statement_settings,
    probe_statement,
    probe_statement_settings,
    read_counted_trace_evidence,
    read_resource_marked_traces,
    read_trace_evidence,
    resource_mark_statement,
    trace_evidence_key,
)

WALL_MS = 5_000


def _neutral_settings_row() -> dict[str, object]:
    row: dict[str, object] = {name: "throw" for name, _ in PROBE_OVERFLOW_SETTINGS}
    row.update(
        {
            "ev_final": 0,
            "ev_table_filters": "{}",
            "ev_limit": 0,
            "ev_offset": 0,
            "ev_result_filter": "",
        }
    )
    return row


def test_evidence_statement_settings_pins_final_off_and_overflow_modes() -> None:
    settings = evidence_statement_settings(3)
    assert settings["final"] == 0
    assert settings["read_overflow_mode"] == "throw"
    assert settings["read_overflow_mode_leaf"] == "throw"
    assert settings["result_overflow_mode"] == "throw"
    assert settings["timeout_overflow_mode"] == "throw"
    assert settings["timeout_overflow_mode_leaf"] == "throw"

    clause = simulation_recordings._settings_clause(settings)
    assert "final = 0" in clause
    assert "read_overflow_mode_leaf = 'throw'" in clause
    assert "timeout_overflow_mode = 'throw'" in clause
    assert "timeout_overflow_mode_leaf = 'throw'" in clause

    probe_clause = simulation_recordings._settings_clause(probe_statement_settings(2))
    assert "final = 0" in probe_clause
    assert "timeout_overflow_mode_leaf = 'throw'" in probe_clause

    candidate_sql = capped_candidate_probe_statement()
    assert "final = 0" in candidate_sql
    assert "read_overflow_mode_leaf = 'throw'" in candidate_sql
    assert "timeout_overflow_mode = 'throw'" in candidate_sql
    assert "timeout_overflow_mode_leaf = 'throw'" in candidate_sql


def test_every_evidence_statement_reports_effective_settings() -> None:
    statements = [
        probe_statement(),
        resource_mark_statement(),
        evidence_statement(simulation_recordings.EVIDENCE_CAP),
        candidate_probe_statement(),
    ]
    for sql in statements:
        for col, setting in PROBE_OVERFLOW_SETTINGS:
            assert f"any(getSetting('{setting}')) AS {col}" in sql
        for col, expr in PROBE_ROW_SETTINGS:
            assert f"any({expr}) AS {col}" in sql


@pytest.mark.parametrize(
    ("column", "bad_value"),
    [
        ("ev_table_filters", "{'futureagi.spans':'project_id = 0'}"),
        ("ev_table_filters", None),
        ("ev_final", 1),
        ("ev_final", True),
        ("ev_final", "1"),
        ("ev_final", "true"),
        ("ev_final", None),
        ("ev_read_overflow", "break"),
        ("ev_leaf_overflow", "break"),
        ("ev_timeout_overflow", "break"),
        ("ev_timeout_leaf_overflow", "break"),
        ("ev_limit", 10),
        ("ev_offset", 1),
        ("ev_result_filter", "1 = 0"),
    ],
)
def test_read_counted_trace_evidence_unavailable_on_unsafe_settings(
    column: str, bad_value: object
) -> None:
    project, trace = str(uuid.uuid4()), str(uuid.uuid4())
    key = trace_evidence_key(project, trace)

    def execute(_sql, _params, _settings, _timeout_ms):
        row = {
            "ev_project_id": project,
            "ev_trace_id": trace,
            "evidence_rows": 0,
            "evidence": [],
            **_neutral_settings_row(),
        }
        row[column] = bad_value
        return [row]

    with pytest.raises(TraceEvidenceUnavailable):
        read_counted_trace_evidence(
            {key: 1},
            execute=execute,
            deadline=ReadDeadline.start(WALL_MS),
        )


@pytest.mark.parametrize(
    ("column", "bad_value"),
    [
        ("ev_table_filters", "{'futureagi.spans':'1 = 0'}"),
        ("ev_final", 1),
        ("ev_leaf_overflow", "break"),
        ("ev_timeout_overflow", "break"),
    ],
)
def test_read_trace_evidence_size_probe_unavailable_on_unsafe_settings(
    column: str, bad_value: object
) -> None:
    project, trace = str(uuid.uuid4()), str(uuid.uuid4())
    key = trace_evidence_key(project, trace)

    def execute(_sql, _params, _settings, _timeout_ms):
        row = {
            "ev_project_id": project,
            "ev_trace_id": trace,
            "ev_rows": 1,
            **_neutral_settings_row(),
        }
        row[column] = bad_value
        return [row]

    with pytest.raises(TraceEvidenceUnavailable):
        read_trace_evidence(
            [key],
            execute=execute,
            deadline=ReadDeadline.start(WALL_MS),
        )


@pytest.mark.parametrize(
    ("column", "bad_value"),
    [
        ("ev_table_filters", "{'futureagi.spans':'1 = 0'}"),
        ("ev_final", 1),
        ("ev_timeout_leaf_overflow", "break"),
    ],
)
def test_read_resource_marked_traces_unavailable_on_unsafe_settings(
    column: str, bad_value: object
) -> None:
    project, trace = str(uuid.uuid4()), str(uuid.uuid4())
    key = trace_evidence_key(project, trace)

    def execute(_sql, _params, _settings, _timeout_ms):
        row = {
            "ev_project_id": project,
            "ev_trace_id": trace,
            "ev_resource_mark": 0,
            **_neutral_settings_row(),
        }
        row[column] = bad_value
        return [row]

    with pytest.raises(TraceEvidenceUnavailable):
        read_resource_marked_traces(
            [key],
            execute=execute,
            deadline=ReadDeadline.start(WALL_MS),
        )


@pytest.mark.parametrize(
    "missing",
    ["ev_table_filters", "ev_final", "ev_leaf_overflow"],
)
def test_missing_setting_column_on_reporting_row_raises_unavailable(
    missing: str,
) -> None:
    project, trace = str(uuid.uuid4()), str(uuid.uuid4())
    key = trace_evidence_key(project, trace)

    def execute(_sql, _params, _settings, _timeout_ms):
        row = {
            "ev_project_id": project,
            "ev_trace_id": trace,
            "evidence_rows": 0,
            "evidence": [],
            **_neutral_settings_row(),
        }
        del row[missing]
        return [row]

    with pytest.raises(TraceEvidenceUnavailable):
        read_counted_trace_evidence(
            {key: 1},
            execute=execute,
            deadline=ReadDeadline.start(WALL_MS),
        )


def test_neutral_effective_settings_allow_clean_evidence_read() -> None:
    project, trace = str(uuid.uuid4()), str(uuid.uuid4())
    key = trace_evidence_key(project, trace)

    def execute(sql, _params, _settings, _timeout_ms):
        base = {
            "ev_project_id": project,
            "ev_trace_id": trace,
            **_neutral_settings_row(),
        }
        if "AS ev_resource_mark" in sql:
            return [{**base, "ev_resource_mark": 0}]
        if "AS ev_rows" in sql:
            return [{**base, "ev_rows": 1}]
        return [{**base, "evidence_rows": 0, "evidence": []}]

    evidence = read_trace_evidence(
        [key],
        execute=execute,
        deadline=ReadDeadline.start(WALL_MS),
    )
    assert evidence.elements == {key: ()}
    assert (
        read_resource_marked_traces(
            [key],
            execute=execute,
            deadline=ReadDeadline.start(WALL_MS),
        )
        == frozenset()
    )


def test_evidence_execute_fails_closed_when_setting_columns_absent(monkeypatch) -> None:
    project, trace = str(uuid.uuid4()), str(uuid.uuid4())

    class _BareClient:
        server_enforced_readonly = False

        def execute_read(self, sql, params, *, timeout_ms, settings):
            return (
                [(project, trace, 1)],
                [
                    ("ev_project_id", "String"),
                    ("ev_trace_id", "String"),
                    ("ev_rows", "UInt64"),
                ],
                None,
            )

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
        lambda: _BareClient(),
    )
    with pytest.raises(TraceEvidenceUnavailable):
        simulation_recordings.evidence_execute(
            probe_statement(),
            {
                "ev_projects": (project,),
                "ev_traces": (trace,),
                "ev_pairs": ((project, trace),),
            },
            probe_statement_settings(1),
            WALL_MS,
        )


def test_evidence_execute_verifies_settings_on_empty_result(monkeypatch) -> None:
    project, trace = str(uuid.uuid4()), str(uuid.uuid4())
    calls: list[str] = []

    class _EmptyThenFilteredClient:
        server_enforced_readonly = False

        def execute_read(self, sql, params, *, timeout_ms, settings):
            calls.append(sql)
            if len(calls) == 1:
                return [], [("ev_project_id", "String")], None
            neutral = _neutral_settings_row()
            neutral["ev_table_filters"] = "{'futureagi.spans':'1 = 0'}"
            cols = [(name, "String") for name in neutral]
            return [tuple(neutral.values())], cols, None

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
        lambda: _EmptyThenFilteredClient(),
    )
    with pytest.raises(TraceEvidenceUnavailable):
        simulation_recordings.evidence_execute(
            resource_mark_statement(),
            {
                "ev_projects": (project,),
                "ev_traces": (trace,),
                "ev_pairs": ((project, trace),),
            },
            probe_statement_settings(1),
            WALL_MS,
        )
    assert len(calls) == 2
    assert "additional_table_filters" in calls[1]


def test_session_evidence_run_raises_unavailable_on_unsafe_settings() -> None:
    from tracer.services.clickhouse.v2.query_builders.session_trace_evidence import (
        _run,
    )

    def execute(_sql, _params, _settings, _timeout_ms):
        row = {
            "ev_session": "s1",
            "ev_bucket": 0,
            "ev_cell_rows": 1,
            "ev_cell_max_rows": 1,
            "ev_cell_traces": 1,
            **_neutral_settings_row(),
        }
        row["ev_table_filters"] = "{'futureagi.spans':'1 = 0'}"
        return [row]

    with pytest.raises(TraceEvidenceUnavailable):
        _run(
            "SELECT 1",
            {},
            probe_statement_settings(1),
            execute=execute,
            deadline=ReadDeadline.start(WALL_MS),
            kind="session_probe",
        )
