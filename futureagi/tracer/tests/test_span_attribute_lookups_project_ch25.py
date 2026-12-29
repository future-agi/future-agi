"""Live ClickHouse 25.3: a trace's attributes come from the caller's project only.

Two projects hold spans under the same trace id, each with its own span
attributes. ``list_attributes_for_trace`` pinned to one project returns that
project's attributes and none of the other's, on every typed Map (string,
number, bool), skips soft-deleted spans, and refuses to run without a project.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse import span_attribute_lookups
from tracer.services.clickhouse.span_attribute_lookups import (
    list_attributes_for_trace,
    spans_by_eval_attribute_call_execution_ids,
)

pytestmark = pytest.mark.integration

OWN_ORG = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER_ORG = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
START = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


class _ScratchClient:
    """Stands in for ``ClickHouseClient``: runs the lookup's statement against
    this test's scratch copy of ``spans``."""

    is_configured = True

    def __init__(self, client, spans_table):
        self._client = client
        self._spans = spans_table

    def execute_read(self, query, params=None, timeout_ms=None, settings=None):
        sql = re.sub(r"\bFROM spans\b", f"FROM {self._spans}", query)
        bound = None
        if params:
            bound = {}
            for k, v in params.items():
                bound[k] = tuple(v) if isinstance(v, list) else v
        result = self._client.query(sql, parameters=bound)
        return result.result_rows, [], 0.0


@pytest.fixture(scope="module")
def ch_tables():
    with _ch_test_owned_database("test_span_attr_project_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            assert (
                client.query("SELECT version()").result_rows[0][0].startswith("25.3.")
            )
            yield client
        finally:
            client.close()


@pytest.fixture
def shared_trace(ch_tables, monkeypatch):
    """``(own_project, other_project, trace_id)``: both projects hold spans
    under ``trace_id``, each with its own attributes."""
    spans_table = f"attr_project_spans_{uuid.uuid4().hex[:8]}"
    ch_tables.command(f"CREATE TABLE {spans_table} AS spans")
    own, other, trace_id = (str(uuid.uuid4()) for _ in range(3))

    def insert_span(project_id, org_id, span_id, strings, numbers, bools, deleted=0):
        row = {
            "project_id": uuid.UUID(project_id),
            "org_id": uuid.UUID(org_id),
            "observation_type": "llm",
            "service_name": "svc",
            "start_time": START,
            "trace_id": trace_id,
            "id": span_id,
            "parent_span_id": "",
            "name": "call",
            "input": "in",
            "output": "out",
            "attrs_string": strings,
            "attrs_number": numbers,
            "attrs_bool": bools,
            "is_deleted": deleted,
            "_version": 1,
        }
        ch_tables.insert(spans_table, [list(row.values())], column_names=list(row))

    insert_span(
        own,
        OWN_ORG,
        "own-span",
        {"region": "own-region"},
        {"retries": 1.0},
        {"cached": 0},
    )
    # A soft-deleted span of the same project and trace contributes nothing.
    insert_span(
        own,
        OWN_ORG,
        "own-deleted-span",
        {"region": "deleted-region"},
        {"deleted.count": 3.0},
        {},
        deleted=1,
    )
    insert_span(
        other,
        OTHER_ORG,
        "other-span",
        {"region": "other-region", "customer.plan": "other-plan"},
        {"retries": 7.0, "other.score": 9.0},
        {"cached": 1, "other.flag": 1},
    )

    monkeypatch.setattr(span_attribute_lookups, "is_clickhouse_enabled", lambda: True)
    monkeypatch.setattr(
        span_attribute_lookups,
        "ClickHouseClient",
        lambda: _ScratchClient(ch_tables, spans_table),
    )
    try:
        yield own, other, trace_id
    finally:
        ch_tables.command(f"DROP TABLE IF EXISTS {spans_table}")


def _as_dict(attrs):
    return {a.key: (a.type, sorted(a.values)) for a in attrs}


def test_each_project_reads_only_its_own_attributes_of_a_shared_trace(shared_trace):
    own, other, trace_id = shared_trace

    assert _as_dict(list_attributes_for_trace(own, trace_id)) == {
        "cached": ("boolean", ["0"]),
        "region": ("string", ["own-region"]),
        "retries": ("number", ["1"]),
    }
    assert _as_dict(list_attributes_for_trace(other, trace_id)) == {
        "cached": ("boolean", ["1"]),
        "customer.plan": ("string", ["other-plan"]),
        "other.flag": ("boolean", ["1"]),
        "other.score": ("number", ["9"]),
        "region": ("string", ["other-region"]),
        "retries": ("number", ["7"]),
    }


def test_a_project_without_spans_on_the_trace_reads_nothing(shared_trace):
    _, _, trace_id = shared_trace

    assert list_attributes_for_trace(str(uuid.uuid4()), trace_id) == []


@pytest.mark.parametrize("missing", [None, ""])
def test_a_read_without_a_project_raises(shared_trace, missing):
    _, _, trace_id = shared_trace

    with pytest.raises(ValueError, match="project_id is required"):
        list_attributes_for_trace(missing, trace_id)


@pytest.fixture
def shared_call_execution(ch_tables, monkeypatch):
    """``(own_project, other_project, call_execution_id, own_trace, other_trace)``:
    both projects hold spans carrying the same ``fi.simulator.call_execution_id``
    in ``eval_attributes``."""
    spans_table = f"call_exec_project_spans_{uuid.uuid4().hex[:8]}"
    ch_tables.command(f"CREATE TABLE {spans_table} AS spans")
    own, other = str(uuid.uuid4()), str(uuid.uuid4())
    own_trace, own_deleted_trace, other_trace = (str(uuid.uuid4()) for _ in range(3))
    call_exec_id = f"exec-{uuid.uuid4().hex[:8]}"

    def insert_span(project_id, org_id, span_id, trace_id, owner_tag, deleted=0):
        extra = {
            "eval_attributes": {
                "fi.simulator.call_execution_id": call_exec_id,
                "owner": owner_tag,
            }
        }
        row = {
            "project_id": uuid.UUID(project_id),
            "org_id": uuid.UUID(org_id),
            "observation_type": "llm",
            "service_name": "svc",
            "start_time": START,
            "trace_id": trace_id,
            "id": span_id,
            "parent_span_id": "",
            "name": "call",
            "input": "in",
            "output": "out",
            "attributes_extra": json.dumps(extra),
            "is_deleted": deleted,
            "_version": 1,
        }
        ch_tables.insert(spans_table, [list(row.values())], column_names=list(row))

    insert_span(own, OWN_ORG, "own-span", own_trace, "own")
    insert_span(
        own,
        OWN_ORG,
        "own-deleted-span",
        own_deleted_trace,
        "deleted",
        deleted=1,
    )
    insert_span(other, OTHER_ORG, "other-span", other_trace, "other")

    scratch = _ScratchClient(ch_tables, spans_table)
    monkeypatch.setattr(span_attribute_lookups, "is_clickhouse_enabled", lambda: True)
    monkeypatch.setattr(
        span_attribute_lookups,
        "get_clickhouse_client",
        lambda: scratch,
    )
    try:
        yield own, other, call_exec_id, own_trace, other_trace
    finally:
        ch_tables.command(f"DROP TABLE IF EXISTS {spans_table}")


def test_each_project_reads_only_its_own_spans_for_a_shared_call_execution_id(
    shared_call_execution,
):
    own, other, call_exec_id, own_trace, other_trace = shared_call_execution

    own_rows = spans_by_eval_attribute_call_execution_ids(own, [call_exec_id])
    assert list(own_rows) == [call_exec_id]
    assert [row["id"] for row in own_rows[call_exec_id]] == ["own-span"]
    assert own_rows[call_exec_id][0]["trace_id"] == own_trace
    assert json.loads(own_rows[call_exec_id][0]["eval_attributes"]) == {
        "fi.simulator.call_execution_id": call_exec_id,
        "owner": "own",
    }

    other_rows = spans_by_eval_attribute_call_execution_ids(other, [call_exec_id])
    assert list(other_rows) == [call_exec_id]
    assert [row["id"] for row in other_rows[call_exec_id]] == ["other-span"]
    assert other_rows[call_exec_id][0]["trace_id"] == other_trace
    assert json.loads(other_rows[call_exec_id][0]["eval_attributes"]) == {
        "fi.simulator.call_execution_id": call_exec_id,
        "owner": "other",
    }


def test_unmatched_project_reads_no_call_execution_spans(shared_call_execution):
    _, _, call_exec_id, _, _ = shared_call_execution
    empty_pid = str(uuid.uuid4())
    rows = spans_by_eval_attribute_call_execution_ids(empty_pid, [call_exec_id])
    assert rows == {}


@pytest.mark.parametrize("missing", [None, "", "  "])
def test_call_execution_lookup_requires_a_project(shared_call_execution, missing):
    _, _, call_exec_id, _, _ = shared_call_execution

    with pytest.raises(ValueError, match="project_id is required"):
        spans_by_eval_attribute_call_execution_ids(missing, [call_exec_id])
