"""Live ClickHouse 25.3 proof that the span attribute lookups run on the v2
``spans`` table, read only the caller's projects and judge each span by its
newest version.

A private database gets the full v2 schema and a few spans written as
explicit versions: the simulator-call key in the string map and only in
``attributes_extra``, a JSON null, the same trace id held by another
project, a span whose newest version is deleted and one whose newest
version no longer carries the key.
"""

from __future__ import annotations

import json
import os
from contextlib import ExitStack

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse import span_attribute_lookups

pytestmark = pytest.mark.integration

PROJECT = "5a000000-0000-4000-8000-000000000001"
OTHER = "5a000000-0000-4000-8000-000000000002"
KEY = "fi.simulator.call_execution_id"
START = "2026-11-20 12:00:00.000000"

# One trace per case.
T_STRING = "5a7e0000-0000-4000-8000-000000000001"
T_EXTRA = "5a7e0000-0000-4000-8000-000000000002"
T_NULL = "5a7e0000-0000-4000-8000-000000000003"
T_OTHER = "5a7e0000-0000-4000-8000-000000000004"
T_DELETED = "5a7e0000-0000-4000-8000-000000000005"
T_DROPPED = "5a7e0000-0000-4000-8000-000000000006"
T_PLAIN = "5a7e0000-0000-4000-8000-000000000007"
EVERY_TRACE = [T_STRING, T_EXTRA, T_NULL, T_OTHER, T_DELETED, T_DROPPED, T_PLAIN]


def _span(
    project,
    trace,
    span_id,
    *,
    version=1,
    deleted=0,
    strings=None,
    numbers=None,
    extra=None,
):
    """One version of a span. Every version of a span shares its project,
    type, service, start time, trace and id (the table's sorting key)."""
    return {
        "project_id": project,
        "observation_type": "llm",
        "service_name": "svc",
        "start_time": START,
        "trace_id": trace,
        "id": span_id,
        "name": span_id,
        "attrs_string": strings or {},
        "attrs_number": numbers or {},
        "attributes_extra": json.dumps(extra or {}),
        "is_deleted": deleted,
        "_version": version,
    }


FIRST_VERSIONS = [
    # Three live spans in one trace, one of them marked.
    _span(PROJECT, T_STRING, "string-a", strings={KEY: "call-1"}),
    _span(PROJECT, T_STRING, "string-b", numbers={"retries": 2}),
    _span(PROJECT, T_STRING, "string-c", strings={"region": "eu"}),
    # A value the maps do not hold lives in attributes_extra.
    _span(PROJECT, T_EXTRA, "extra", extra={KEY: {"id": "call-2"}}),
    _span(PROJECT, T_NULL, "null", extra={KEY: None}),
    # The same trace id in two projects: only the other project's copy is marked.
    _span(PROJECT, T_OTHER, "local", strings={"region": "us"}),
    _span(OTHER, T_OTHER, "foreign", strings={KEY: "call-4"}),
    _span(PROJECT, T_DELETED, "del", strings={KEY: "call-5"}),
    _span(PROJECT, T_DROPPED, "drop", strings={KEY: "call-6"}),
    _span(PROJECT, T_PLAIN, "plain", strings={"region": "eu"}),
]
NEWER_VERSIONS = [
    _span(PROJECT, T_DELETED, "del", version=2, deleted=1, strings={KEY: "call-5"}),
    _span(PROJECT, T_DROPPED, "drop", version=2, strings={"region": "eu"}),
]


class _Reads:
    """The read interface the lookups use, on the private database."""

    is_configured = True

    def __init__(self, native):
        self._native = native

    def execute_read(self, query, params=None, timeout_ms=None, settings=None):
        rows, columns = self._native.execute(
            query, params or None, settings=settings, with_column_types=True
        )
        return rows, columns, 0.0


def _insert(http, rows):
    http.raw_insert(
        "spans",
        insert_block="".join(json.dumps(r) + "\n" for r in rows).encode("utf-8"),
        fmt="JSONEachRow",
    )


@pytest.fixture(scope="module")
def ch():
    with ExitStack() as stack:
        try:
            database = stack.enter_context(_ch_test_owned_database("test_attr_lk_"))
            _ch_test_apply_v2_schema(database)
            http = _open_ch_test_http_client(database=database)
            stack.callback(http.close)
            native = stack.enter_context(_ch_test_native_client(database=database))
        except pytest.skip.Exception as exc:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                pytest.fail(
                    f"the attribute lookup tests must run in CI: {exc}", pytrace=False
                )
            raise
        # Each version set is its own insert, so the older versions stay in
        # their own part.
        _insert(http, FIRST_VERSIONS)
        _insert(http, NEWER_VERSIONS)
        assert native.execute("SELECT version()")[0][0].startswith("25.3.")
        yield native


@pytest.fixture
def lookups(ch, monkeypatch):
    reads = _Reads(ch)
    monkeypatch.setattr(span_attribute_lookups, "is_clickhouse_enabled", lambda: True)
    monkeypatch.setattr(span_attribute_lookups, "get_clickhouse_client", lambda: reads)
    monkeypatch.setattr(span_attribute_lookups, "ClickHouseClient", lambda: reads)
    return span_attribute_lookups


def _attributes(lookups, project, trace):
    return {
        a.key: (a.type, sorted(a.values))
        for a in lookups.list_attributes_for_trace(project, trace)
    }


def test_simulator_lookup_reads_the_newest_live_spans_of_the_given_projects(lookups):
    # The lookup is pinned to one project; several projects are read one at
    # a time, as the session transcript path reads each row's own project.
    def marked(project_ids):
        return set().union(
            *(
                lookups.trace_ids_with_simulator_call_execution_id(p, EVERY_TRACE)
                for p in project_ids
            )
        )

    assert marked([PROJECT]) == {T_STRING, T_EXTRA}
    assert marked([OTHER]) == {T_OTHER}
    assert marked([PROJECT, OTHER]) == {T_STRING, T_EXTRA, T_OTHER}


def test_simulator_lookup_result_bound_holds_for_a_trace_of_several_spans(lookups):
    # The result envelope is one row per trace id asked for; the trace has
    # three live spans.
    found = lookups.trace_ids_with_simulator_call_execution_id(PROJECT, [T_STRING])
    assert found == {T_STRING}


def test_trace_attributes_read_the_newest_live_spans_of_the_project(lookups):
    assert _attributes(lookups, PROJECT, T_STRING) == {
        KEY: ("string", ["call-1"]),
        "region": ("string", ["eu"]),
        "retries": ("number", ["2"]),
    }
    # The newest version decides: the key it dropped is gone, and a deleted
    # span contributes nothing.
    assert _attributes(lookups, PROJECT, T_DROPPED) == {"region": ("string", ["eu"])}
    assert _attributes(lookups, PROJECT, T_DELETED) == {}
    # Another project's copy of the same trace id is not read.
    assert _attributes(lookups, PROJECT, T_OTHER) == {"region": ("string", ["us"])}
    assert _attributes(lookups, OTHER, T_OTHER) == {KEY: ("string", ["call-4"])}
