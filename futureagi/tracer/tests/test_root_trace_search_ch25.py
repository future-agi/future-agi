"""Live proof of ``CHSpanReader.root_trace_ids_matching`` on ClickHouse 25.3.

The feed Traces tab's search prefilter returns the traces whose root span may
show the search as a row's input: its ``input.value`` attribute, a transcript
message's content or its input text. A private database gets the complete v2
schema, and each statement the prefilter can send is executed against it:
the column search, the logical search over a compacted (``items_v1``) root's
rebuilt input, the kill-switch fallback, and the fallback after a compacted
root's items are missing. A child span, and another project's copy of a trace
id, never match.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.services.clickhouse.v2.trajectory_hydration import (
    ENCODING_ITEMS_V1,
    TrajectoryHydrationUnavailable,
)
from tracer.tests.test_span_reader_tenancy import OWN, _logical_reads
from tracer.tests.test_span_reader_tenancy_ch25 import _ScratchClient
from tracer.tests.trajectory_envelope_fixtures import single_message_envelope

pytestmark = pytest.mark.integration

FOREIGN = "99999999-9999-4999-8999-999999999999"
SCOPE_ID = "22222222-2222-4222-8222-222222222222"
NEEDLE = "QuOkKa"


# spans.trace_name parses trace_id with toUUID, so each id is a dashed UUID.
def _trace_id(role: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"root-search/{role}"))


ATTRIBUTE = _trace_id("attribute")
TRANSCRIPT = _trace_id("transcript")
COLUMN = _trace_id("column")
COMPACTED = _trace_id("compacted")
CHILD_ONLY = _trace_id("child-only")
SHARED = _trace_id("shared")
NO_MATCH = _trace_id("no-match")
MISSING_ITEMS = _trace_id("missing-items")
INLINE_MATCHES = {ATTRIBUTE, TRANSCRIPT, COLUMN}
ALL_TRACES = [
    ATTRIBUTE,
    TRANSCRIPT,
    COLUMN,
    COMPACTED,
    CHILD_ONLY,
    SHARED,
    NO_MATCH,
]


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
    """``(reader, insert_span, insert_item)`` over fresh scratch tables."""
    suffix = uuid.uuid4().hex[:8]
    spans_table, items_table = f"search_spans_{suffix}", f"search_items_{suffix}"
    ch_tables.command(f"CREATE TABLE {spans_table} AS spans")
    ch_tables.command(f"CREATE TABLE {items_table} AS trajectory_items")
    # Older than the replica-lag window, so missing items read as gone.
    start = datetime.now(UTC) - timedelta(hours=1)

    def insert_span(
        trace_id,
        *,
        project=OWN,
        parent="",
        input_text="",
        attrs=None,
        compacted=None,
    ):
        """One span; ``compacted`` is ``(item_hash, message)`` for a root
        whose input is held in ``trajectory_items`` (its stored input then
        only a preview that does not hold the needle)."""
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
        if compacted is not None:
            item_hash, message = compacted
            row.update(
                {
                    "input": "preview...",
                    "input_item_hashes": [item_hash],
                    "item_scope_id": SCOPE_ID,
                    "payload_encoding": ENCODING_ITEMS_V1,
                    "payload_envelope": single_message_envelope(message),
                }
            )
        ch_tables.insert(spans_table, [list(row.values())], column_names=list(row))

    def insert_item(item_hash, content):
        ch_tables.insert(
            items_table,
            [[uuid.UUID(OWN), SCOPE_ID, item_hash, content]],
            column_names=["project_id", "scope_id", "item_hash", "content"],
        )

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = _ScratchClient(ch_tables, spans_table, items_table)
    try:
        yield reader, insert_span, insert_item
    finally:
        ch_tables.command(f"DROP TABLE IF EXISTS {spans_table}")
        ch_tables.command(f"DROP TABLE IF EXISTS {items_table}")


def _population(insert_span, insert_item):
    """One trace per source of a row's input, one compacted root, and the
    traces that must never match."""
    message = json.dumps({"role": "user", "content": "a quokka in the items"})
    insert_span(ATTRIBUTE, attrs={"input.value": "the Quokka asked"})
    insert_span(
        TRANSCRIPT,
        attrs={
            "conversation.transcript.0.message.role": "user",
            "conversation.transcript.0.message.content": "a quokka call",
        },
    )
    insert_span(COLUMN, input_text="quokka held in the input column")
    insert_span(COMPACTED, compacted=("a" * 32, message))
    insert_item("a" * 32, message)
    # Only a child span holds the needle.
    insert_span(CHILD_ONLY, input_text="nothing")
    insert_span(CHILD_ONLY, parent="root", input_text="quokka in a child")
    # Only another project's copy of the trace id holds it.
    insert_span(SHARED, input_text="nothing")
    insert_span(SHARED, project=FOREIGN, input_text="quokka elsewhere")
    insert_span(NO_MATCH, attrs={"input.value": "billing change"})


def _found(reader, trace_ids):
    return set(reader.root_trace_ids_matching(trace_ids, NEEDLE, project_id=OWN))


def test_column_search_finds_each_input_source_of_a_root(search, monkeypatch):
    """A project without compacted rows: the stored column is the content."""
    reader, insert_span, insert_item = search
    _population(insert_span, insert_item)
    _logical_reads(monkeypatch, False)

    # The compacted root's stored input is only its preview.
    assert _found(reader, ALL_TRACES) == INLINE_MATCHES


def test_logical_search_finds_a_compacted_roots_rebuilt_input(search, monkeypatch):
    reader, insert_span, insert_item = search
    _population(insert_span, insert_item)
    _logical_reads(monkeypatch, True)

    assert _found(reader, ALL_TRACES) == INLINE_MATCHES | {COMPACTED}


def test_kill_switch_passes_every_compacted_root(search, monkeypatch):
    reader, insert_span, insert_item = search
    _population(insert_span, insert_item)
    _logical_reads(monkeypatch, TrajectoryHydrationUnavailable("kill_switch"))

    assert _found(reader, ALL_TRACES) == INLINE_MATCHES | {COMPACTED}


def test_missing_items_fall_back_to_passing_compacted_roots(search, monkeypatch):
    """A compacted root whose items are gone fails the logical statement; the
    chunk is read again with every compacted root a candidate."""
    reader, insert_span, insert_item = search
    _population(insert_span, insert_item)
    # Its item is never written.
    insert_span(MISSING_ITEMS, compacted=("b" * 32, "{}"))
    _logical_reads(monkeypatch, True)

    found = _found(reader, [*ALL_TRACES, MISSING_ITEMS])
    assert found == INLINE_MATCHES | {COMPACTED, MISSING_ITEMS}
