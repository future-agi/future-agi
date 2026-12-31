"""Live ClickHouse tests for the observability side of the Vapi recording backfill.

The real workflow loop and activities run on an owned test database with the
repo's v2 schema. Only recording storage is stubbed, and that stub is where a test
writes to ``spans`` between a batch's read and its rewrite.

They run wherever the test sidecar is named, as in backend-ci
(``FI_CH_TEST_SIDECAR_NATIVE_PORT`` and ``FI_CH_TEST_SIDECAR_HTTP_PORT``), and skip
only when no test ClickHouse is named.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from tfc.temporal.backfill import minimal_backfill as mb
from tracer.services.clickhouse.client import ClickHouseClient

START = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
# A nanosecond stamp well before now, as every historical row carries.
VERSION = 1_767_323_045_000_000_000
MICROSECOND = timedelta(microseconds=1)
# A UUID, because a view on ``spans`` casts the trace id to one.
TRACE_ID = "0b7f6c0e-3a52-4a7e-9d5b-6f1c2d3e4a5b"


class Row(NamedTuple):
    version: int
    url: str
    keep: str
    extra: str
    input: str


class SpansTable:
    """One project's rows in the live ``spans`` table, and the storage stub."""

    def __init__(self, client: ClickHouseClient) -> None:
        self.client = client
        self.project_id = str(uuid.uuid4())
        # Runs once, after a batch read its rows and before it rewrites them.
        self.during_batch: Callable[[], Any] | None = None

    def write(
        self,
        span_id: str,
        *,
        version: int = VERSION,
        kind: str = "conversation",
        start: datetime = START,
        url: str = "https://storage.vapi.ai/a.wav",
        extra: str = "{}",
        deleted: int = 0,
    ) -> None:
        attrs = {"vapi.call_id": "call-1", "keep": "yes"}
        if url:
            attrs["recording_url"] = url
        self.client.insert(
            "spans",
            [
                {
                    "project_id": uuid.UUID(self.project_id),
                    "observation_type": kind,
                    "service_name": "svc",
                    "start_time": start,
                    "trace_id": TRACE_ID,
                    "id": span_id,
                    "name": "call",
                    "attrs_string": attrs,
                    "attributes_extra": extra,
                    "input": f"input of {span_id}",
                    "is_deleted": deleted,
                    "_version": version,
                }
            ],
        )

    def set_json(self, text: str) -> None:
        """Add a version of every row with this ``metadata`` and ``resource_attrs``.

        The native driver cannot send the JSON type, so the server casts the text.
        """
        kept = (
            "project_id, observation_type, service_name, start_time, trace_id, id, "
            "name, attrs_string, attributes_extra, input"
        )
        self.client.execute(
            f"INSERT INTO spans ({kept}, metadata, resource_attrs, _version) "
            f"SELECT {kept}, %(text)s, %(text)s, _version + 1 FROM spans FINAL "
            "WHERE project_id=%(project)s",
            {"text": text, "project": self.project_id},
        )

    def json_text(self) -> dict[str, tuple[str, str]]:
        rows = self.client.execute(
            "SELECT id, toJSONString(metadata), toJSONString(resource_attrs) "
            "FROM spans FINAL WHERE project_id=%(project)s",
            {"project": self.project_id},
        )
        return {span_id: (metadata, resource) for span_id, metadata, resource in rows}

    def live(self) -> dict[tuple[str, str], Row]:
        """``{(observation_type, id): row}`` of the newest rows not deleted."""
        rows = self.client.execute(
            "SELECT observation_type, id, _version, attrs_string['recording_url'], "
            "attrs_string['keep'], attributes_extra, input FROM spans FINAL "
            "WHERE project_id=%(project)s AND is_deleted=0",
            {"project": self.project_id},
        )
        return {(kind, span_id): Row(*values) for kind, span_id, *values in rows}

    def store(self, original: str) -> str:
        if self.during_batch is not None:
            during_batch, self.during_batch = self.during_batch, None
            during_batch()
        return stored(original)

    def input(self, **values: Any) -> mb.VapiBackfillInput:
        return mb.VapiBackfillInput(
            source="observability", project_id=self.project_id, **values
        )


def stored(original: str) -> str:
    return "https://fi-content.s3.amazonaws.com/" + original.rsplit("/", 1)[-1]


@pytest.fixture(scope="module")
def database():
    from conftest import _ch_test_apply_v2_schema, _ch_test_owned_database

    with _ch_test_owned_database("test_vapi_backfill_") as name:
        _ch_test_apply_v2_schema(name)
        yield name


@pytest.fixture
def table(database, monkeypatch):
    from conftest import _ch_test_native_port

    environ = os.environ
    client = ClickHouseClient(
        host=environ.get("CH25_HOST", "127.0.0.1"),
        port=_ch_test_native_port().port,
        user=environ.get("CH25_USER") or environ.get("CH_USERNAME") or "default",
        password=environ.get("CH25_PASSWORD") or environ.get("CH_PASSWORD") or "",
        database=database,
        server_enforced_readonly=False,
    )
    spans = SpansTable(client)
    monkeypatch.setattr(
        "tracer.services.clickhouse.client.get_clickhouse_client", lambda: client
    )
    # A recording that is already in storage needs no download.
    monkeypatch.setattr(
        "simulate.temporal.utils.async_storage._existing_rehosted_audio",
        lambda base: ("stored", 1),
    )

    def stub_stored(project_id, call_id, kind, original, audio, audio_ext=None):
        return spans.store(original)

    monkeypatch.setattr(mb, "_stored", stub_stored)
    monkeypatch.setattr(mb.activity, "heartbeat", lambda *details: None)
    try:
        yield spans
    finally:
        client.close()


@pytest.fixture
def run(monkeypatch):
    """Run the real workflow loop, calling each activity in place."""

    async def execute_activity(activity, *args, **options):
        return activity(*(args or options["args"]))

    async def wait_condition(condition, **options):
        return None

    info = SimpleNamespace(is_continue_as_new_suggested=lambda: False)
    monkeypatch.setattr(mb.workflow, "execute_activity", execute_activity)
    monkeypatch.setattr(mb.workflow, "wait_condition", wait_condition)
    monkeypatch.setattr(mb.workflow, "now", lambda: datetime.now(UTC))
    monkeypatch.setattr(mb.workflow, "info", lambda: info)

    async def start(inp: mb.VapiBackfillInput) -> mb.VapiBackfillResult:
        return await mb.VapiMinimalBackfillWorkflow().run(inp)

    return start


async def test_run_of_several_pages_rewrites_every_row_once(table, run):
    old = "https://storage.vapi.ai/a.wav"
    # The first page ends between rows a microsecond apart.
    for offset in range(3):
        table.write(f"s{offset}", start=START + offset * MICROSECOND)
    table.write("day-before", start=START - timedelta(days=1))
    # Only the raw text holds this one: the day by day scan finds it.
    table.write(
        "text-only",
        url="",
        extra=f'{{"recording":{{"combinedUrl":"{old}"}},"note":"keep"}}',
    )

    result = await run(table.input(batch_size=2))

    assert (result.processed, result.changed) == (5, 5)
    assert (result.skipped, result.fatal, result.errors) == (0, 0, [])
    rows = table.live()
    assert len(rows) == 5
    for (_kind, span_id), row in rows.items():
        assert row.version == VERSION + 1
        assert (row.keep, row.input) == ("yes", f"input of {span_id}")
        if span_id == "text-only":
            assert row.url == ""
            assert row.extra == (
                f'{{"recording":{{"combinedUrl":"{stored(old)}"}},"note":"keep"}}'
            )
        else:
            assert (row.url, row.extra) == (stored(old), "{}")


async def test_dry_run_reads_every_page_and_writes_nothing(table, run):
    for offset in range(3):
        table.write(f"s{offset}", start=START + offset * MICROSECOND)
    before = table.live()

    result = await run(table.input(batch_size=1, dry_run=True))

    assert (result.processed, result.changed, result.fatal) == (3, 3, 0)
    assert table.live() == before


async def test_row_deleted_during_the_batch_stays_deleted(table, run):
    table.write("kept")
    table.write("deleted")
    table.during_batch = lambda: table.write(
        "deleted", version=time.time_ns(), deleted=1
    )

    result = await run(table.input())

    assert (result.processed, result.changed, result.skipped) == (2, 1, 1)
    rows = table.live()
    assert set(rows) == {("conversation", "kept")}
    assert rows["conversation", "kept"].version == VERSION + 1


async def test_row_updated_during_the_batch_keeps_the_update(table, run):
    table.write("s1", extra='{"note":"as read"}')
    updated_at = time.time_ns()
    table.during_batch = lambda: table.write(
        "s1",
        version=updated_at,
        url="https://storage.vapi.ai/newer.wav",
        extra='{"note":"newer"}',
    )

    result = await run(table.input())

    # Left for a later run: it is still pending, and nothing of it was lost.
    assert (result.processed, result.changed, result.skipped) == (1, 0, 1)
    row = table.live()["conversation", "s1"]
    assert (row.version, row.extra) == (updated_at, '{"note":"newer"}')
    assert row.url == "https://storage.vapi.ai/newer.wav"

    again = await run(table.input())
    assert (again.processed, again.changed) == (1, 1)
    row = table.live()["conversation", "s1"]
    assert (row.url, row.extra) == (
        stored("https://storage.vapi.ai/newer.wav"),
        '{"note":"newer"}',
    )


async def test_write_stamped_before_the_rewrite_and_arriving_after_it_wins(table, run):
    table.write("updated")
    table.write("deleted")
    # The Postgres span mirror stamps updated_at and inserts after the commit.
    stamped = time.time_ns()

    result = await run(table.input())
    assert result.changed == 2
    table.write("updated", version=stamped, url="https://example.com/moved.wav")
    table.write("deleted", version=stamped, deleted=1)

    rows = table.live()
    assert set(rows) == {("conversation", "updated")}
    assert rows["conversation", "updated"].url == "https://example.com/moved.wav"


async def test_rows_sharing_a_span_id_each_get_their_own_patch(table, run):
    urls = {
        "conversation": "https://storage.vapi.ai/first.wav",
        "llm": "https://storage.vapi.ai/second.wav",
    }
    for version, (kind, url) in enumerate(urls.items(), start=VERSION):
        table.write(
            "shared",
            kind=kind,
            version=version,
            url=url,
            extra=f'{{"of":"{kind}","recording":{{"combinedUrl":"{url}"}}}}',
        )

    # One row a page, so the cursor also has to tell the two apart.
    result = await run(table.input(batch_size=1))

    assert (result.processed, result.changed) == (2, 2)
    rows = table.live()
    for kind, url in urls.items():
        row = rows[kind, "shared"]
        assert row.url == stored(url)
        assert row.extra == (
            f'{{"of":"{kind}","recording":{{"combinedUrl":"{stored(url)}"}}}}'
        )


def test_repeated_batch_stays_inside_the_limit(table):
    for offset in range(3):
        table.write(f"s{offset}", start=START + offset * MICROSECOND)
    inp = table.input(limit=1)
    page = mb.vapi_observability_backfill_page(inp)

    first = mb.vapi_observability_backfill_batch(inp, page)
    again = mb.vapi_observability_backfill_batch(inp, page)

    assert (first.processed, first.changed) == (1, 1)
    assert (again.processed, again.changed) == (1, 1)
    versions = {span_id: row.version for (_, span_id), row in table.live().items()}
    assert versions == {"s2": VERSION + 1, "s1": VERSION, "s0": VERSION}


async def test_proof_gate_rewrites_exactly_its_rows(table, run):
    for offset in range(3):
        table.write(f"s{offset}", start=START + offset * MICROSECOND)
    # The gate hashes these typed JSON columns with the rest of the row.
    table.set_json('{"user":{"plan":"pro","seats":3},"tags":["a","b"]}')
    json_before = table.json_text()
    assert "pro" in json_before["s2"][0] and "pro" in json_before["s2"][1]

    result = await run(table.input(limit=2, proof_gate=2))

    assert (result.processed, result.changed, result.fatal) == (2, 2, 0)
    versions = {span_id: row.version for (_, span_id), row in table.live().items()}
    assert versions == {"s2": VERSION + 2, "s1": VERSION + 2, "s0": VERSION + 1}
    assert table.json_text() == json_before
