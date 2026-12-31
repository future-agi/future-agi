"""Live ClickHouse 25.3: the attributes that sort a set of traces into groups.

``properties_of_traces`` finds them for the Annotation scores page, which sets
the scores of each group against the rest. A free text, an id and what a span
says are no such attribute, and nothing comes from another project.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse import span_attribute_lookups
from tracer.services.clickhouse.span_attribute_lookups import (
    TraceAttributesUnavailable,
    properties_of_traces,
)
from tracer.tests.test_span_attribute_lookups_project_ch25 import _ScratchClient

pytestmark = pytest.mark.integration

ORG = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
START = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def store():
    with _ch_test_owned_database("test_trace_properties_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            yield client
        finally:
            client.close()


@pytest.fixture
def add_span(store, monkeypatch):
    monkeypatch.setattr(span_attribute_lookups, "is_clickhouse_enabled", lambda: True)
    monkeypatch.setattr(
        span_attribute_lookups,
        "ClickHouseClient",
        lambda: _ScratchClient(store, "spans"),
    )

    def add(project_id, trace_id, attributes, *, at=START, deleted=0):
        row = {
            "project_id": uuid.UUID(project_id),
            "org_id": ORG,
            "observation_type": "agent",
            "service_name": "svc",
            "start_time": at,
            "trace_id": trace_id,
            "id": uuid.uuid4().hex[:16],
            "parent_span_id": "",
            "name": "reply",
            "input": "in",
            "output": "out",
            "attrs_string": attributes,
            "is_deleted": deleted,
            "_version": 1,
        }
        store.insert("spans", [list(row.values())], column_names=list(row))

    return add


def _read(project_id, trace_ids, *, min_traces=3, since=START, days=1):
    found = properties_of_traces(
        project_id,
        trace_ids,
        since=since,
        until=since + timedelta(days=days),
        min_traces=min_traces,
    )
    return {prop.key: prop.values for prop in found}


def test_what_sorts_the_traces_and_what_does_not(add_span):
    project_id, elsewhere = str(uuid.uuid4()), str(uuid.uuid4())
    traces = [str(uuid.uuid4()) for _ in range(8)]
    for index, trace_id in enumerate(traces):
        add_span(
            project_id,
            trace_id,
            {
                # Regardless of capitals, as a filtered list compares them.
                "topic": ("Delivery", "delivery")[index % 2] if index < 4 else "Stock",
                "llm.model_name": "small",
                "user.id": "the same one",
                "customer_id": "the same one",
                "fi.span.kind": "agent",
                "input.value": "Hello",
                "gen_ai.prompt.0.content": "Hello",
                "span.input": "Hello",
                "span.output": "yes",
                "gen_ai.prompt": "Hello",
                "gen_ai.completion": "yes",
                "gen_ai.input.messages": "[]",
                "gen_ai.output.messages": "[]",
                # Mostly another text each time, though three are the same.
                "note": "again" if index < 3 else f"note {index}",
                "summary": "long " * 20,
                "plan": "gold" if index == 0 else "",
            },
        )
        # The same trace in another project says something else.
        add_span(elsewhere, trace_id, {"topic": "Other", "region": "eu"})
    # A second span of a trace, and one that was deleted.
    add_span(project_id, traces[7], {"tool": "search"})
    add_span(project_id, traces[7], {"topic": "Delivery"}, deleted=1)

    found = _read(project_id, traces)
    assert set(found) == {"topic", "llm.model_name"}
    assert {value.lower(): members for value, members in found["topic"].items()} == {
        "delivery": frozenset(traces[:4]),
        "stock": frozenset(traces[4:]),
    }
    assert found["llm.model_name"] == {"small": frozenset(traces)}


def test_a_value_on_any_span_and_only_of_the_asked_traces(add_span):
    project_id = str(uuid.uuid4())
    traces = [str(uuid.uuid4()) for _ in range(6)]
    for trace_id in traces:
        add_span(project_id, trace_id, {"topic": "Delivery"})
        add_span(project_id, trace_id, {"topic": "Refunds"})
    asked = traces[:4]
    # A trace about two topics is in both groups.
    assert _read(project_id, asked)["topic"] == {
        "Delivery": frozenset(asked),
        "Refunds": frozenset(asked),
    }
    assert _read(project_id, asked, min_traces=5) == {}
    assert _read(project_id, asked, since=START + timedelta(days=2)) == {}
    assert _read(project_id, []) == {}


def test_a_failed_read_is_not_no_attribute(add_span, monkeypatch):
    class Broken:
        def execute_read(self, *_, **__):
            raise RuntimeError("no")

    monkeypatch.setattr(span_attribute_lookups, "ClickHouseClient", Broken)
    with pytest.raises(TraceAttributesUnavailable):
        _read(str(uuid.uuid4()), [str(uuid.uuid4())])
    with pytest.raises(ValueError, match="project_id is required"):
        _read("", [str(uuid.uuid4())])
