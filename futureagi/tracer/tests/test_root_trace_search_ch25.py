"""Live proof of ``CHSpanReader.root_trace_ids_matching`` on ClickHouse 25.3.

The feed Traces tab's search prefilter returns the traces whose root span may
show the search as a row's input: its ``input.value`` attribute, a transcript
message's content or its ``input`` column. A private database gets the complete
v2 schema, and the statement is executed against it. A child span, and another
project's copy of a trace id, never match.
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
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.tests.test_span_reader_tenancy import FOREIGN, OWN
from tracer.tests.test_span_reader_tenancy_ch25 import _ScratchClient

pytestmark = pytest.mark.integration

NEEDLE = "QuOkKa"


# spans.trace_name parses trace_id with toUUID, so each id is a dashed UUID.
def _trace_id(role: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"root-search/{role}"))


ATTRIBUTE = _trace_id("attribute")
TRANSCRIPT = _trace_id("transcript")
COLUMN = _trace_id("column")
CHILD_ONLY = _trace_id("child-only")
SHARED = _trace_id("shared")
NO_MATCH = _trace_id("no-match")
ALL_TRACES = [ATTRIBUTE, TRANSCRIPT, COLUMN, CHILD_ONLY, SHARED, NO_MATCH]


@pytest.fixture(scope="module")
def ch_tables():
    with _ch_test_owned_database("test_root_search_") as database:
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
def search(ch_tables):
    """``(reader, insert_span)`` over a fresh scratch table."""
    spans_table = f"search_spans_{uuid.uuid4().hex[:8]}"
    ch_tables.command(f"CREATE TABLE {spans_table} AS spans")
    start = datetime.now(UTC) - timedelta(hours=1)

    def insert_span(trace_id, *, project=OWN, parent="", input_text="", attrs=None):
        row = {
            "project_id": uuid.UUID(project),
            "observation_type": "span",
            "service_name": "svc",
            "start_time": start,
            "created_at": start,
            "trace_id": trace_id,
            "id": f"{trace_id}-{parent or 'root'}-{project[:4]}",
            "parent_span_id": parent,
            "name": "root" if not parent else "child",
            "input": input_text,
            "attrs_string": attrs or {},
            "is_deleted": 0,
            "_version": 1,
        }
        ch_tables.insert(spans_table, [list(row.values())], column_names=list(row))

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = _ScratchClient(ch_tables, spans_table)
    try:
        yield reader, insert_span
    finally:
        ch_tables.command(f"DROP TABLE IF EXISTS {spans_table}")


def test_search_finds_each_input_source_of_a_root(search):
    reader, insert_span = search
    insert_span(ATTRIBUTE, attrs={"input.value": "the Quokka asked"})
    insert_span(
        TRANSCRIPT,
        attrs={
            "conversation.transcript.0.message.role": "user",
            "conversation.transcript.0.message.content": "a quokka call",
        },
    )
    insert_span(COLUMN, input_text="quokka held in the input column")
    # Only a child span holds the needle.
    insert_span(CHILD_ONLY, input_text="nothing")
    insert_span(CHILD_ONLY, parent="root", input_text="quokka in a child")
    # Only another project's copy of the trace id holds it.
    insert_span(SHARED, input_text="nothing")
    insert_span(SHARED, project=FOREIGN, input_text="quokka elsewhere")
    insert_span(NO_MATCH, attrs={"input.value": "billing change"})

    found = reader.root_trace_ids_matching(ALL_TRACES, NEEDLE, project_id=OWN)

    assert sorted(found) == sorted([ATTRIBUTE, TRANSCRIPT, COLUMN])
