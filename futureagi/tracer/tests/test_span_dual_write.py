"""Postgres span writes mirrored to ClickHouse ``spans`` (span_writer).

Where the legacy PG span CDC chain is dropped, every product path that creates,
edits or deletes a span in Postgres also writes it to ClickHouse ``spans`` after
commit, versioned by the stored ``updated_at``. ClickHouse is faked: the tests
read the rows each path hands the insert, and check that nothing is read back,
copied or sent while the span flag is off.
"""

from __future__ import annotations

import base64
import calendar
import concurrent.futures
import copy
import json
import re
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest
from structlog.testing import capture_logs

from model_hub.models.ai_model import AIModel
from model_hub.models.choices import StatusType
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import (
    collector_tombstones,
    span_writer,
    trace_writer,
)
from tracer.services.clickhouse.v2.adapter import (
    CH_INSERT_COLUMNS,
    EXPECTED_PG_COLUMNS,
    adapt,
    row_to_tuple,
    split_by_partition_day,
)
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)
from tracer.views import observation_span as span_views

SINGLE_SPAN_INGEST = "/tracer/observation-span/create_otel_span/"
BULK_INGEST = "/tracer/observation-span/bulk_create/"
SPAN_TAGS_URL = "/tracer/observation-span/update-tags/"
PROJECT = "11111111-1111-4111-8111-111111111111"
TRACE = "33333333-3333-4333-8333-333333333333"
START = datetime(2026, 5, 1, 12, 30, tzinfo=UTC)


class _FakeCHClient:
    """Records inserts; raises on insert while ``fail`` is set.

    ``kwargs`` holds each insert's other keyword arguments (``{}`` for an
    insert sent as before, ``{"settings": ...}`` with insert settings), in
    the order of ``inserts``.
    """

    def __init__(self):
        self.fail = False
        self.inserts: list[tuple] = []
        self.kwargs: list[dict] = []

    def insert(self, table, rows, column_names=None, **kwargs):
        if self.fail:
            raise RuntimeError("forced CH outage")
        self.inserts.append((table, list(rows), list(column_names or ())))
        self.kwargs.append(kwargs)

    def close(self):
        pass


@pytest.fixture
def span_ch(monkeypatch):
    """Span and trace mirrors on, with every ClickHouse client faked."""
    import tracer.services.clickhouse.v2.curated_writer as cw

    monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "true")
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "true")
    monkeypatch.delenv("CH25_DROP_LEGACY_CDC_CHAIN", raising=False)
    fake = _FakeCHClient()
    monkeypatch.setattr(cw, "_get_client", lambda: fake)
    monkeypatch.setattr(trace_writer, "_get_client", lambda: fake)
    return fake


@pytest.fixture
def span_ch_off(span_ch, monkeypatch):
    """An explicit span flag off wins over the dropped CDC chain."""
    monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "false")
    monkeypatch.setenv("CH25_DROP_LEGACY_CDC_CHAIN", "true")
    return span_ch


@pytest.fixture
def tombstones(monkeypatch):
    """Record the tombstone tasks a delete queues (``queued``) and any
    ``collector_tombstones`` read made outside a task (``pages``): a commit
    callback queues the task and reads nothing from ClickHouse itself.
    Session tombstone tasks (collector traces of a deleted session) are
    recorded apart, in ``session_queued``."""
    from tracer.tasks import span_tombstones

    record = SimpleNamespace(pages=[], queued=[], session_queued=[])

    def page(project_id, trace_ids, *, limit):
        record.pages.append((project_id, list(trace_ids), limit))
        return 0

    def queue(args, **kwargs):
        record.queued.append((args[0], list(args[1])))

    def queue_session(args, **kwargs):
        record.session_queued.append((args[0], list(args[1])))

    monkeypatch.setattr(collector_tombstones, "tombstone_spans", page)
    monkeypatch.setattr(
        span_tombstones.tombstone_trace_spans_task, "apply_async", queue
    )
    monkeypatch.setattr(
        span_tombstones.tombstone_session_spans_task, "apply_async", queue_session
    )
    return record


def _refuse(*args, **kwargs):
    raise AssertionError("ran with the span flag off")


def _span_inserts(fake):
    """Each ``spans`` insert the fake received, its rows as column dicts."""
    return [
        [dict(zip(columns, row, strict=True)) for row in rows]
        for table, rows, columns in fake.inserts
        if table == "spans"
    ]


def _span_rows(fake):
    """Every ``spans`` row the fake received, as column dicts."""
    return [row for insert in _span_inserts(fake) for row in insert]


def _ns(moment):
    """``moment`` as integer nanoseconds since the epoch."""
    seconds = calendar.timegm(moment.utctimetuple())
    return seconds * 1_000_000_000 + moment.microsecond * 1000


def _pg_row(**overrides):
    """A stored span row, as ``stored_span_rows`` returns it."""
    row: dict = dict.fromkeys(EXPECTED_PG_COLUMNS)
    row.update(
        id="span-a",
        project_id=uuid.UUID(PROJECT),
        trace_id=uuid.UUID(TRACE),
        name="chat",
        observation_type="llm",
        start_time=START,
        end_time=START + timedelta(seconds=1),
        created_at=START,
        updated_at=START + timedelta(microseconds=123_457),
        deleted=False,
    )
    row.update(overrides)
    return row


def _pg_span(project, trace=None, **fields):
    """A Postgres span written directly, so no mirror runs for it."""
    if trace is None:
        trace = Trace.objects.create(project=project, name="trace")
    return ObservationSpan.objects.create(
        **{
            "id": f"span-{uuid.uuid4().hex}",
            "project": project,
            "trace": trace,
            "name": "chat",
            "observation_type": "llm",
            "start_time": START,
            "end_time": START + timedelta(seconds=1),
            "tags": [],
            **fields,
        }
    )


def _otel_span(project, *, trace_id, span_id, parent_id=None, session_name=None):
    """A span as the OTel conversion takes it."""
    attributes = {"fi.span.kind": "LLM", "input.value": "hi", "output.value": "yo"}
    if session_name is not None:
        attributes["session.id"] = session_name
    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_id": parent_id,
        "name": "chat",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": attributes,
        "resource": {"attributes": {"service.name": "svc"}},
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }


def _root_span(project):
    """The root span of a new trace."""
    return _otel_span(project, trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex)


def _create_single(data, organization, workspace):
    from tracer.utils.create_otel_span import create_single_otel_span

    return create_single_otel_span(
        data, str(organization.id), None, workspace_id=str(workspace.id)
    )


class _InlinePool(concurrent.futures.Executor):
    """Runs each task when it is submitted, on this thread, so the endpoint's
    spans are stored in the test's transaction and in the order sent."""

    def __init__(self, *_args, **_kwargs):
        pass

    def submit(self, fn, /, *args, **kwargs):
        future: concurrent.futures.Future = concurrent.futures.Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - handed to the caller
            future.set_exception(exc)
        return future


def _bulk_row(project, trace):
    return {
        "id": f"bulk-{uuid.uuid4().hex}",
        "project": str(project.pk),
        "trace": str(trace.pk),
        "name": "chat",
        "observation_type": "llm",
    }


def _no_recording_gate(self, request, span_obj, span_payload, **kwargs):
    """The recording gate for a trace with no recording: the payload as is."""
    return span_payload, None, False


def _b64(hex_id):
    return base64.b64encode(bytes.fromhex(hex_id)).decode()


def _kv(key, value):
    return {"key": key, "value": {"stringValue": value}}


def _otlp_span(trace_id, span_id, *, parent_id=None, session_name=None, text="hi"):
    now = time.time()
    attributes = [
        _kv("fi.span.kind", "LLM"),
        _kv("input.value", text),
        _kv("output.value", "yo"),
    ]
    if session_name is not None:
        attributes.append(_kv("session.id", session_name))
    span = {
        "trace_id": _b64(trace_id),
        "span_id": _b64(span_id),
        "name": "chat",
        "start_time_unix_nano": str(int((now - 1.0) * 1e9)),
        "end_time_unix_nano": str(int(now * 1e9)),
        "attributes": attributes,
        "status": {"code": "STATUS_CODE_OK"},
        "events": [],
    }
    if parent_id is not None:
        span["parent_span_id"] = _b64(parent_id)
    return span


def _otlp_payload(project_name, spans):
    resource = [_kv("project_name", project_name), _kv("project_type", "observe")]
    payload = {
        "resource_spans": [
            {
                "resource": {"attributes": resource},
                "scope_spans": [
                    {"scope": {"name": "t", "version": "1"}, "spans": spans}
                ],
            }
        ]
    }
    return json.dumps(payload).encode("utf-8")


def _run_task(payload, organization, user, workspace):
    """Run the OTLP batch task body; return the exception it raised, or None."""
    from tracer.utils import trace_ingestion

    task = trace_ingestion.bulk_create_observation_span_task._original_func
    with (
        mock.patch.object(
            trace_ingestion.payload_storage, "retrieve", return_value=payload
        ),
        mock.patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True),
    ):
        try:
            task(
                "payload-key",
                str(organization.id),
                str(user.id),
                str(workspace.id),
                payload_format="json",
            )
        except Exception as exc:  # noqa: BLE001 - asserted on by the caller
            return exc
    return None


def _langfuse_trace(external_id, observations):
    return {
        "id": external_id,
        "name": "lf-trace",
        "observations": observations,
        "scores": [],
    }


def _observation(obs_id, hour):
    return {
        "id": obs_id,
        "type": "GENERATION",
        "name": "gen",
        "startTime": f"2026-05-01T{hour:02d}:30:00.000Z",
        "endTime": f"2026-05-01T{hour:02d}:30:01.000Z",
        "input": "hi",
        "output": "yo",
    }


def _upsert(project, organization, workspace, assembled):
    from integrations.transformers.langfuse_transformer import LangfuseTransformer
    from tracer.utils.langfuse_upsert import upsert_langfuse_trace

    return upsert_langfuse_trace(
        assembled_trace=copy.deepcopy(assembled),
        transformer=LangfuseTransformer(),
        project_id=str(project.id),
        org=organization,
        workspace=workspace,
        org_id=str(organization.id),
    )


# ── span_writer ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "span_flag, drop_flag, expected",
    [
        (None, "true", True),
        (None, "false", False),
        (None, None, False),
        ("false", "true", False),
        ("true", "false", True),
    ],
)
def test_span_flag_follows_the_dropped_chain_unless_set(
    monkeypatch, span_flag, drop_flag, expected
):
    for name, value in (
        ("CH25_SPAN_DUAL_WRITE", span_flag),
        ("CH25_DROP_LEGACY_CDC_CHAIN", drop_flag),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert span_writer.span_dual_write_enabled() is expected


def test_the_mirror_sends_nothing_with_the_span_flag_off(span_ch_off):
    assert span_writer.mirror_spans_to_clickhouse([_pg_row()]) is True
    assert span_ch_off.inserts == []


def test_the_version_is_the_stored_updated_at_in_nanoseconds(span_ch):
    row = _pg_row()
    assert span_writer.mirror_spans_to_clickhouse([row]) is True
    ((table, _rows, columns),) = span_ch.inserts
    assert table == "spans" and columns[-1] == "_version"
    (sent,) = _span_rows(span_ch)
    assert sent["id"] == "span-a" and sent["is_deleted"] == 0
    assert sent["_version"] == _ns(row["updated_at"])


def test_a_move_to_another_hour_retires_the_old_key(span_ch):
    stored = _pg_row()
    moved = _pg_row(
        start_time=START - timedelta(hours=2),
        updated_at=START + timedelta(seconds=5),
    )
    span_writer.mirror_spans_to_clickhouse([moved], previous_spans=[stored])
    tombstone, live = _span_rows(span_ch)
    assert (tombstone["is_deleted"], tombstone["start_time"]) == (1, START)
    assert (live["is_deleted"], live["start_time"]) == (0, moved["start_time"])
    # The live row stays the span's newest version, so a later delete, which
    # finds a span by its id, tombstones the new key; the retired row still
    # replaces the old one.
    assert live["_version"] == _ns(moved["updated_at"])
    assert _ns(stored["updated_at"]) < tombstone["_version"] < live["_version"]
    # Another sort key: the insert is sent as before, with no settings.
    assert span_ch.kwargs == [{}]

    # With the identity unchanged one row replaces the old one.
    span_ch.inserts.clear()
    span_ch.kwargs.clear()
    renamed = _pg_row(name="renamed", updated_at=START + timedelta(seconds=6))
    span_writer.mirror_spans_to_clickhouse([renamed], previous_spans=[stored])
    (only,) = _span_rows(span_ch)
    assert (only["is_deleted"], only["name"]) == (0, "renamed")
    assert span_ch.kwargs == [{}]


def test_a_move_within_the_hour_retires_the_old_start_time(span_ch):
    # Trace readers group by the exact start_time, so the old identity would
    # stay live beside the new one until a merge (ambiguous_span_identity).
    # Fails before the fix: the hour-only key saw no change and sent one row.
    stored = _pg_row()
    moved = _pg_row(
        start_time=START + timedelta(seconds=7),
        updated_at=START + timedelta(seconds=8),
    )
    assert span_writer.mirror_spans_to_clickhouse([moved], previous_spans=[stored])
    # Same sort key: one insert holds both rows, with insert-time dedup off,
    # which would otherwise keep only the live row of the block.
    ((tombstone, live),) = _span_inserts(span_ch)
    assert span_ch.kwargs == [{"settings": {"optimize_on_insert": 0}}]
    assert (live["is_deleted"], live["start_time"]) == (0, moved["start_time"])
    assert (tombstone["is_deleted"], tombstone["start_time"]) == (1, START)
    assert live["_version"] == _ns(moved["updated_at"])
    assert tombstone["_version"] == live["_version"] - 1
    assert _ns(stored["updated_at"]) < tombstone["_version"]


def test_only_a_batch_with_a_move_inside_the_hour_turns_the_dedup_off(span_ch):
    # One span moved inside its hour and one plain new span: the setting is
    # per insert, so the whole batch goes in one block with the dedup off.
    stored = _pg_row()
    moved = _pg_row(
        start_time=START + timedelta(seconds=7),
        updated_at=START + timedelta(seconds=8),
    )
    other = _pg_row(id="span-b")
    span_writer.mirror_spans_to_clickhouse([moved, other], previous_spans=[stored])
    (sent,) = _span_inserts(span_ch)
    assert [(row["id"], row["is_deleted"]) for row in sent] == [
        ("span-a", 1),
        ("span-a", 0),
        ("span-b", 0),
    ]
    assert span_ch.kwargs == [{"settings": {"optimize_on_insert": 0}}]
    # The shared settings are copied per insert, never changed in place.
    assert trace_writer.NO_INSERT_DEDUP == {"optimize_on_insert": 0}


def test_a_mirror_batch_over_many_days_is_cut_into_blocks_of_100_days(span_ch):
    # A historical import: one batch of spans that started on 150 days. One
    # insert over more than 100 daily partitions is refused, losing them all.
    batch = [_pg_row(**_day_fields(n)) for n in range(150)]
    assert span_writer.mirror_spans_to_clickhouse(batch) is True
    first, second = _span_inserts(span_ch)
    assert [row["id"] for row in first + second] == [row["id"] for row in batch]
    assert (len(_days(first)), len(_days(second))) == (100, 50)
    assert span_ch.kwargs == [{}, {}]


@pytest.mark.parametrize(
    "change",
    [
        {"trace_id": uuid.UUID("44444444-4444-4444-8444-444444444444")},
        {"observation_type": "chain"},
        {"resource_attributes": {"service.name": "other-service"}},
    ],
    ids=["trace", "type", "service"],
)
def test_any_identity_change_retires_the_old_row(span_ch, change):
    # A guard for dev's behaviour, not a test of the within-hour fix: the old
    # hour-bucket key already held trace, type and service.
    stored = _pg_row()
    changed = _pg_row(updated_at=START + timedelta(seconds=5), **change)
    span_writer.mirror_spans_to_clickhouse([changed], previous_spans=[stored])
    # Another sort key: the tombstone cannot fold into the live row, so both
    # go in one insert, sent as before.
    ((tombstone, live),) = _span_inserts(span_ch)
    assert span_ch.kwargs == [{}]
    assert (tombstone["is_deleted"], live["is_deleted"]) == (1, 0)
    assert str(tombstone["trace_id"]) == TRACE
    assert (tombstone["observation_type"], tombstone["service_name"]) == ("llm", "")
    assert tombstone["_version"] == live["_version"] - 1


def test_a_failed_move_insert_is_one_block_and_reports_both_rows(span_ch, monkeypatch):
    # The tombstone and its live row are one insert, so a failure leaves
    # neither half written and the log counts both.
    reset = mock.Mock()
    monkeypatch.setattr(trace_writer, "_reset_client", reset)
    span_ch.fail = True
    stored = _pg_row()
    moved = _pg_row(
        start_time=START + timedelta(seconds=7),
        updated_at=START + timedelta(seconds=8),
        input="private span text",
    )
    with capture_logs() as logs:
        assert (
            span_writer.mirror_spans_to_clickhouse([moved], previous_spans=[stored])
            is False
        )
    assert span_ch.inserts == []
    reset.assert_called_once_with()
    (event,) = [e for e in logs if e["event"] == "span_dual_write_failed"]
    assert (event["n_rows"], event["error_type"]) == (2, "RuntimeError")
    assert "private span text" not in json.dumps(logs, default=str)


def test_insert_rows_sends_settings_only_when_given(span_ch):
    trace_writer.insert_rows("spans", [("a",)], ("id",))
    trace_writer.insert_rows(
        "spans", [("b",)], ["id"], settings=trace_writer.NO_INSERT_DEDUP
    )
    assert span_ch.kwargs == [{}, {"settings": {"optimize_on_insert": 0}}]
    assert span_ch.kwargs[1]["settings"] is not trace_writer.NO_INSERT_DEDUP


def test_a_row_the_adapter_refuses_is_skipped_and_counted(span_ch):
    refused = _pg_row(id="span-bad", prompt_label_id="not-a-uuid-private-text")
    with capture_logs() as logs:
        assert span_writer.mirror_spans_to_clickhouse([refused, _pg_row()]) is True
    assert [row["id"] for row in _span_rows(span_ch)] == ["span-a"]
    (event,) = [e for e in logs if e["event"] == "span_dual_write_rows_skipped"]
    assert event["n_rows"] == 1
    assert "not-a-uuid-private-text" not in json.dumps(logs, default=str)


def test_a_pre_image_the_adapter_refuses_still_sends_the_row(span_ch):
    refused = _pg_row(prompt_label_id="not-a-uuid-private-text")
    fixed = _pg_row(
        start_time=START - timedelta(hours=2),
        updated_at=START + timedelta(seconds=5),
    )
    other = _pg_row(id="span-b")
    with capture_logs() as logs:
        assert (
            span_writer.mirror_spans_to_clickhouse(
                [fixed, other], previous_spans=[refused]
            )
            is True
        )
    sent = _span_rows(span_ch)
    assert [(row["id"], row["is_deleted"]) for row in sent] == [
        ("span-a", 0),
        ("span-b", 0),
    ]
    (event,) = [
        e for e in logs if e["event"] == "span_dual_write_previous_rows_skipped"
    ]
    assert event["n_rows"] == 1
    assert "not-a-uuid-private-text" not in json.dumps(logs, default=str)


def test_a_clickhouse_failure_is_logged_without_content_and_not_raised(
    span_ch, monkeypatch
):
    reset = mock.Mock()
    monkeypatch.setattr(trace_writer, "_reset_client", reset)
    span_ch.fail = True
    row = _pg_row(input="private prompt text")
    with capture_logs() as logs:
        assert span_writer.mirror_spans_to_clickhouse([row]) is False
    reset.assert_called_once_with()
    (event,) = [e for e in logs if e["event"] == "span_dual_write_failed"]
    assert (event["log_level"], event["error_type"]) == ("warning", "RuntimeError")
    assert event["n_rows"] == 1
    assert "private prompt text" not in json.dumps(logs, default=str)


@pytest.mark.parametrize(
    "module", ["trace_writer", "curated_writer", "saved_tags_writer"]
)
def test_the_shared_writer_client_has_no_session(monkeypatch, module):
    import importlib

    import clickhouse_connect

    writer = importlib.import_module(f"tracer.services.clickhouse.v2.{module}")
    client = object()
    calls: list[dict] = []

    def get_client(**kwargs):
        calls.append(kwargs)
        return client

    config = {
        "host": "clickhouse",
        "http_port": 8123,
        "user": "default",
        "password": "",
        "database": "default",
    }
    # The saved-tags writer keeps its client in a dict, the others in a global.
    if module == "saved_tags_writer":
        monkeypatch.setattr(writer, "_client_cache", {})
    else:
        monkeypatch.setattr(writer, "_client", None)
    monkeypatch.setattr(writer, "get_v2_config", lambda: config)
    monkeypatch.setattr(clickhouse_connect, "get_client", get_client)
    assert writer._get_client() is client
    (kwargs,) = calls
    assert kwargs["autogenerate_session_id"] is False


def test_changed_rows_leave_out_updated_at_and_keep_new_ids():
    stored = _pg_row()
    replay = {**stored, "updated_at": stored["updated_at"] + timedelta(seconds=1)}
    edited = _pg_row(id="span-b", name="edited")
    new = _pg_row(id="span-c")
    previous = [stored, _pg_row(id="span-b")]
    changed = span_writer.changed_span_rows([replay, edited, new], previous)
    assert changed == [edited, new]


def test_deleted_rows_are_marked_and_versioned_after_the_stored_row():
    stored = _pg_row()
    (gone,) = span_writer.deleted_span_rows([stored])
    assert gone["deleted"] is True
    assert gone["updated_at"] > stored["updated_at"]
    assert {**gone, "deleted": False, "updated_at": stored["updated_at"]} == stored
    assert stored["deleted"] is False


@pytest.mark.django_db
def test_stored_rows_take_the_trace_session_and_honour_the_project(
    observe_project, organization, workspace
):
    other = Project.objects.create(
        name=f"other-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    session_id = deterministic_trace_session_id(observe_project.id, "session")
    span = _pg_span(observe_project)
    Trace.objects.filter(id=span.trace_id).update(session_id=session_id)
    foreign = _pg_span(other)
    ids = [span.id, foreign.id, "span-unknown"]

    (row,) = span_writer.stored_span_rows(ids, project_id=observe_project.id)
    assert set(row) == set(EXPECTED_PG_COLUMNS)
    assert row["id"] == span.id and row["deleted"] is False
    assert str(row["trace_session_id"]) == str(session_id)
    both = span_writer.stored_span_rows(ids)
    assert {stored["id"] for stored in both} == {span.id, foreign.id}


@pytest.mark.django_db
def test_a_failed_read_back_returns_none_and_keeps_the_transaction(observe_project):
    from django.db import connection, transaction

    span = _pg_span(observe_project)

    def broken(execute, sql, params, many, context):
        # The span read fails in the database, which aborts its transaction.
        if sql.lstrip().upper().startswith("SELECT") and "observation_span" in sql:
            return execute("SELECT 1 / 0", None, many, context)
        return execute(sql, params, many, context)

    with transaction.atomic():
        with capture_logs() as logs, connection.execute_wrapper(broken):
            assert span_writer.stored_span_rows([span.id]) is None
        # The read rolled back to its own savepoint: the caller goes on.
        assert ObservationSpan.objects.filter(id=span.id).exists()
    (event,) = [e for e in logs if e["event"] == "span_dual_write_read_failed"]
    assert (event["n_spans"], event["error_type"]) == (1, "DataError")


# ── OTel create (REST single span) ──────────────────────────────────────────


@pytest.mark.django_db
def test_otel_create_mirrors_each_span_with_its_trace_session(
    observe_project,
    organization,
    workspace,
    span_ch,
    django_capture_on_commit_callbacks,
):
    trace_id = uuid.uuid4().hex
    session_name = f"sess-{uuid.uuid4().hex[:8]}"
    session_id = deterministic_trace_session_id(observe_project.id, session_name)
    root_data = _otel_span(
        observe_project,
        trace_id=trace_id,
        span_id=uuid.uuid4().hex,
        session_name=session_name,
    )
    with django_capture_on_commit_callbacks(execute=True):
        root = _create_single(root_data, organization, workspace)
    tables = [table for table, _rows, _columns in span_ch.inserts]
    assert tables.index("traces") < tables.index("spans"), tables
    (row,) = _span_rows(span_ch)
    root.refresh_from_db()
    assert row["id"] == root.id and row["parent_span_id"] == ""
    assert row["trace_session_id"] == str(session_id)
    assert row["is_deleted"] == 0
    assert row["_version"] == _ns(root.updated_at)

    # A child span schedules no trace mirror; its row takes the trace's session.
    span_ch.inserts.clear()
    child_data = _otel_span(
        observe_project,
        trace_id=trace_id,
        span_id=uuid.uuid4().hex,
        parent_id=root_data["span_id"],
    )
    with django_capture_on_commit_callbacks(execute=True):
        child = _create_single(child_data, organization, workspace)
    assert [table for table, _rows, _columns in span_ch.inserts] == ["spans"]
    (row,) = _span_rows(span_ch)
    child.refresh_from_db()
    assert row["id"] == child.id
    assert row["parent_span_id"] == child.parent_span_id
    assert row["trace_session_id"] == str(session_id)
    assert row["_version"] == _ns(child.updated_at)


@pytest.mark.django_db
def test_otel_create_copies_nothing_with_the_span_flag_off(
    observe_project,
    organization,
    workspace,
    span_ch_off,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    monkeypatch.setattr(span_writer, "span_to_pg_row", _refuse)
    with django_capture_on_commit_callbacks(execute=True):
        span = _create_single(_root_span(observe_project), organization, workspace)
    assert ObservationSpan.objects.filter(id=span.id).exists()
    tables = [table for table, _rows, _columns in span_ch_off.inserts]
    assert "traces" in tables and "spans" not in tables, tables


@pytest.mark.django_db
def test_otel_create_keeps_the_span_when_clickhouse_is_down(
    observe_project,
    organization,
    workspace,
    span_ch,
    django_capture_on_commit_callbacks,
):
    span_ch.fail = True
    with django_capture_on_commit_callbacks(execute=True):
        span = _create_single(_root_span(observe_project), organization, workspace)
    assert ObservationSpan.objects.filter(id=span.id).exists()
    assert span_ch.inserts == []


@pytest.mark.django_db
def test_otel_endpoint_mirrors_every_stored_span(
    trace_write_client,
    observe_project,
    span_ch,
    django_capture_on_commit_callbacks,
):
    spans = [_root_span(observe_project) for _ in range(3)]
    with (
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = trace_write_client.post(SINGLE_SPAN_INGEST, spans, format="json")
    assert response.status_code == 201, response.content
    spans_of_project = ObservationSpan.objects.filter(project=observe_project)
    stored = set(spans_of_project.values_list("id", flat=True))
    assert len(stored) == 3
    (sent,) = _span_inserts(span_ch)
    assert {row["id"] for row in sent} == stored


@pytest.mark.django_db
def test_otel_endpoint_mirrors_the_stored_spans_when_a_sibling_fails(
    trace_write_client,
    observe_project,
    span_ch,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from tracer.utils import create_otel_span as otel_module

    store = otel_module._store_otel_span
    calls: list[int] = []

    def store_then_fail(parsed_data, organization_id, span_rows=None):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("store failed")
        return store(parsed_data, organization_id, span_rows)

    monkeypatch.setattr(otel_module, "_store_otel_span", store_then_fail)
    spans = [_root_span(observe_project) for _ in range(3)]
    with (
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = trace_write_client.post(SINGLE_SPAN_INGEST, spans, format="json")
    assert response.status_code == 500, response.content
    spans_of_project = ObservationSpan.objects.filter(project=observe_project)
    stored = set(spans_of_project.values_list("id", flat=True))
    assert len(stored) == 2
    (sent,) = _span_inserts(span_ch)
    assert {row["id"] for row in sent} == stored


@pytest.mark.django_db
def test_the_request_batch_leaves_out_a_store_that_rolls_back(
    span_ch, django_capture_on_commit_callbacks
):
    from functools import partial

    from django.db import transaction

    from tracer.utils.create_otel_span import mirrored_otel_spans

    kept, rolled_back = _pg_row(id="span-kept"), _pg_row(id="span-gone")
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError), mirrored_otel_spans() as span_rows:
            transaction.on_commit(partial(span_rows.append, kept))
            with transaction.atomic():
                transaction.on_commit(partial(span_rows.append, rolled_back))
                raise RuntimeError("store failed")
    (sent,) = _span_inserts(span_ch)
    assert [row["id"] for row in sent] == ["span-kept"]


# ── REST bulk create, edit and delete ───────────────────────────────────────


@pytest.mark.django_db
def test_bulk_create_mirrors_the_stored_spans_in_one_insert(
    trace_write_client,
    observe_project,
    span_ch,
    django_capture_on_commit_callbacks,
):
    trace = Trace.objects.create(project=observe_project, name="bulk")
    rows = [_bulk_row(observe_project, trace) for _ in range(2)]
    with django_capture_on_commit_callbacks(execute=True):
        response = trace_write_client.post(
            BULK_INGEST, {"observation_spans": rows}, format="json"
        )
    assert response.status_code == 200, response.content
    (sent,) = _span_inserts(span_ch)
    assert sorted(row["id"] for row in sent) == sorted(row["id"] for row in rows)


@pytest.mark.django_db
def test_bulk_create_reads_nothing_back_with_the_span_flag_off(
    trace_write_client,
    observe_project,
    span_ch_off,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    monkeypatch.setattr(span_writer, "stored_span_rows", _refuse)
    trace = Trace.objects.create(project=observe_project, name="bulk")
    rows = [_bulk_row(observe_project, trace) for _ in range(2)]
    with django_capture_on_commit_callbacks(execute=True):
        response = trace_write_client.post(
            BULK_INGEST, {"observation_spans": rows}, format="json"
        )
    assert response.status_code == 200, response.content
    assert ObservationSpan.objects.filter(trace=trace).count() == 2
    assert _span_inserts(span_ch_off) == []


@pytest.mark.django_db
def test_patch_to_another_hour_retires_the_old_key(
    auth_client,
    observe_project,
    span_ch,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    monkeypatch.setattr(
        span_views.ObservationSpanView,
        "_gate_postgres_single_span",
        _no_recording_gate,
    )
    span = _pg_span(observe_project)
    before = span.updated_at
    moved = START - timedelta(hours=2)
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.patch(
            f"/tracer/observation-span/{span.id}/",
            {"start_time": moved.isoformat()},
            format="json",
        )
    assert response.status_code == 200, response.content
    span.refresh_from_db()
    assert span.start_time == moved and span.updated_at > before
    tombstone, live = _span_rows(span_ch)
    assert (tombstone["is_deleted"], tombstone["start_time"]) == (1, START)
    assert (live["is_deleted"], live["start_time"]) == (0, moved)
    assert _ns(before) < tombstone["_version"] < live["_version"]
    assert live["_version"] == _ns(span.updated_at)


@pytest.mark.django_db
def test_tags_edit_mirrors_the_row_at_its_new_version(
    auth_client,
    observe_project,
    span_ch,
    django_capture_on_commit_callbacks,
    settings,
):
    settings.FI_SAVED_TAGS_ENABLED = False
    span = _pg_span(observe_project)
    before = span.updated_at
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            SPAN_TAGS_URL, {"span_id": span.id, "tags": ["reviewed"]}, format="json"
        )
    assert response.status_code == 200, response.content
    span.refresh_from_db()
    assert span.tags == ["reviewed"] and span.updated_at > before
    (row,) = _span_rows(span_ch)
    assert json.loads(row["tags"]) == ["reviewed"]
    assert row["_version"] == _ns(span.updated_at)


@pytest.mark.django_db
def test_tags_edit_with_saved_tags_on_sends_no_span_row(
    auth_client,
    observe_project,
    span_ch,
    django_capture_on_commit_callbacks,
    settings,
    monkeypatch,
):
    settings.FI_SAVED_TAGS_ENABLED = True
    monkeypatch.setattr(span_views, "write_saved_tags", lambda **kwargs: None)
    span = _pg_span(observe_project)
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            SPAN_TAGS_URL, {"span_id": span.id, "tags": ["reviewed"]}, format="json"
        )
    assert response.status_code == 200, response.content
    assert _span_inserts(span_ch) == []


@pytest.mark.django_db
def test_delete_mirrors_the_soft_deleted_row(
    auth_client,
    observe_project,
    span_ch,
    django_capture_on_commit_callbacks,
):
    span = _pg_span(observe_project)
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.delete(f"/tracer/observation-span/{span.id}/")
    assert response.status_code == 204, response.content
    stored = ObservationSpan.all_objects.get(id=span.id)
    assert stored.deleted and stored.updated_at > span.updated_at
    (row,) = _span_rows(span_ch)
    assert row["id"] == span.id and row["is_deleted"] == 1
    assert row["_version"] == _ns(stored.updated_at)


# ── OTLP batch task ─────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_otlp_batch_mirrors_its_spans_in_one_insert(
    observe_project,
    organization,
    user,
    workspace,
    span_ch,
    django_capture_on_commit_callbacks,
):
    trace_id = uuid.uuid4().hex
    root_id, child_id = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
    session_name = f"sess-{uuid.uuid4().hex[:8]}"
    spans = [
        _otlp_span(trace_id, root_id, session_name=session_name),
        _otlp_span(trace_id, child_id, parent_id=root_id, session_name=session_name),
    ]
    payload = _otlp_payload(observe_project.name, spans)
    with django_capture_on_commit_callbacks(execute=True):
        error = _run_task(payload, organization, user, workspace)
    assert error is None, error
    trace = Trace.objects.get(id=uuid.UUID(trace_id))
    stored = set(trace.observation_spans.values_list("id", flat=True))
    assert len(stored) == 2
    (sent,) = _span_inserts(span_ch)
    assert {row["id"] for row in sent} == stored
    session_id = deterministic_trace_session_id(observe_project.id, session_name)
    assert {row["trace_session_id"] for row in sent} == {str(session_id)}


@pytest.mark.django_db
def test_otlp_batch_reads_nothing_back_with_the_span_flag_off(
    observe_project,
    organization,
    user,
    workspace,
    span_ch_off,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    monkeypatch.setattr(span_writer, "stored_span_rows", _refuse)
    trace_id = uuid.uuid4().hex
    spans = [_otlp_span(trace_id, uuid.uuid4().hex[:16])]
    payload = _otlp_payload(observe_project.name, spans)
    with django_capture_on_commit_callbacks(execute=True):
        error = _run_task(payload, organization, user, workspace)
    assert error is None, error
    assert Trace.objects.get(id=uuid.UUID(trace_id)).observation_spans.count() == 1
    assert _span_inserts(span_ch_off) == []


@pytest.mark.django_db
def test_otlp_resend_of_a_stored_span_is_not_mirrored_again(
    observe_project,
    organization,
    user,
    workspace,
    span_ch,
    django_capture_on_commit_callbacks,
):
    trace_id, span_id = uuid.uuid4().hex, uuid.uuid4().hex[:16]

    def send(text):
        span_ch.inserts.clear()
        payload = _otlp_payload(
            observe_project.name, [_otlp_span(trace_id, span_id, text=text)]
        )
        with django_capture_on_commit_callbacks(execute=True):
            assert _run_task(payload, organization, user, workspace) is None
        return _span_rows(span_ch)

    assert len(send("first")) == 1
    # The insert skips the stored id, which keeps its first created_at.
    assert send("second") == []
    assert Trace.objects.get(id=uuid.UUID(trace_id)).observation_spans.count() == 1


# ── Langfuse upsert ─────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_langfuse_upsert_mirrors_changed_spans_only(
    observe_project,
    organization,
    workspace,
    span_ch,
    django_capture_on_commit_callbacks,
):
    external_id = uuid.uuid4().hex
    root_id = f"root-{external_id}"
    first_id, early_id = uuid.uuid4().hex, uuid.uuid4().hex
    first = _langfuse_trace(external_id, [_observation(first_id, 12)])
    with django_capture_on_commit_callbacks(execute=True):
        _upsert(observe_project, organization, workspace, first)
    assert {row["id"] for row in _span_rows(span_ch)} == {first_id, root_id}

    # An earlier observation moves the synthetic root to another hour: its old
    # key is retired, and the unchanged observation is not sent again.
    span_ch.inserts.clear()
    observations = [_observation(first_id, 12), _observation(early_id, 9)]
    second = _langfuse_trace(external_id, observations)
    with django_capture_on_commit_callbacks(execute=True):
        _upsert(observe_project, organization, workspace, second)
    sent = _span_rows(span_ch)
    assert {row["id"] for row in sent} == {early_id, root_id}
    root_rows = [row for row in sent if row["id"] == root_id]
    keys = sorted((row["is_deleted"], row["start_time"]) for row in root_rows)
    assert keys == [
        (0, datetime(2026, 5, 1, 9, 30, tzinfo=UTC)),
        (1, datetime(2026, 5, 1, 12, 30, tzinfo=UTC)),
    ]
    versions = {row["is_deleted"]: row["_version"] for row in root_rows}
    assert versions[1] == versions[0] - 1

    # A replay that changes nothing sends no span.
    span_ch.inserts.clear()
    with django_capture_on_commit_callbacks(execute=True):
        _upsert(observe_project, organization, workspace, second)
    assert _span_inserts(span_ch) == []


@pytest.mark.django_db
def test_langfuse_replay_that_adds_a_session_sends_its_spans_again(
    observe_project,
    organization,
    workspace,
    span_ch,
    django_capture_on_commit_callbacks,
):
    external_id = uuid.uuid4().hex
    obs_id = uuid.uuid4().hex
    first = _langfuse_trace(external_id, [_observation(obs_id, 12)])
    with django_capture_on_commit_callbacks(execute=True):
        _upsert(observe_project, organization, workspace, first)

    span_ch.inserts.clear()
    session_name = f"sess-{uuid.uuid4().hex[:8]}"
    second = {**first, "sessionId": session_name}
    with django_capture_on_commit_callbacks(execute=True):
        _upsert(observe_project, organization, workspace, second)
    sent = _span_rows(span_ch)
    assert {row["id"] for row in sent} == {obs_id, f"root-{external_id}"}
    session_id = deterministic_trace_session_id(observe_project.id, session_name)
    assert {row["trace_session_id"] for row in sent} == {str(session_id)}

    # The same session again changes nothing.
    span_ch.inserts.clear()
    with django_capture_on_commit_callbacks(execute=True):
        _upsert(observe_project, organization, workspace, second)
    assert _span_inserts(span_ch) == []


def _legacy_span_tree(project, monkeypatch, settings):
    """A Langfuse trace stored before id redaction: its root, an observation
    whose id redaction now changes, and a child of that observation."""
    from tracer.utils import langfuse_upsert

    settings.ID_TOKEN_SECRET = "synthetic-id-token-test-secret"
    legacy_id, new_id = f"raw-{uuid.uuid4().hex}", f"keyed-{uuid.uuid4().hex}"
    monkeypatch.setattr(
        langfuse_upsert,
        "redact_span_id",
        lambda value, _project_pk: new_id if value == legacy_id else value,
    )
    external_id = uuid.uuid4().hex
    trace = Trace.objects.create(project=project, name="lf", external_id=external_id)
    _pg_span(project, trace, id=f"root-{external_id}", observation_type="chain")
    _pg_span(project, trace, id=legacy_id)
    child = _pg_span(project, trace, parent_span_id=legacy_id)
    return legacy_id, new_id, child.id


@pytest.mark.django_db
def test_the_id_backfill_mirrors_the_moved_rows_beside_the_retired_one(
    observe_project,
    span_ch,
    django_capture_on_commit_callbacks,
    monkeypatch,
    settings,
):
    from tracer.utils.langfuse_upsert import backfill_legacy_observation_ids

    legacy_id, new_id, child_id = _legacy_span_tree(
        observe_project, monkeypatch, settings
    )
    with django_capture_on_commit_callbacks(execute=True):
        counts = backfill_legacy_observation_ids(observe_project)
    assert counts["spans_migrated"] == 1

    (sent,) = _span_inserts(span_ch)
    by_key = {(row["id"], row["is_deleted"]): row for row in sent}
    assert set(by_key) == {(legacy_id, 1), (new_id, 0), (child_id, 0)}
    moved = ObservationSpan.objects.get(id=new_id)
    child = ObservationSpan.objects.get(id=child_id)
    assert child.parent_span_id == new_id
    assert by_key[(child_id, 0)]["parent_span_id"] == new_id
    assert by_key[(new_id, 0)]["_version"] == _ns(moved.updated_at)
    assert by_key[(child_id, 0)]["_version"] == _ns(child.updated_at)
    assert by_key[(legacy_id, 1)]["_version"] > by_key[(child_id, 0)]["_version"]


@pytest.mark.django_db
def test_the_id_backfill_reads_nothing_back_with_the_span_flag_off(
    observe_project,
    span_ch_off,
    django_capture_on_commit_callbacks,
    monkeypatch,
    settings,
):
    from tracer.utils.langfuse_upsert import backfill_legacy_observation_ids

    legacy_id, new_id, _child_id = _legacy_span_tree(
        observe_project, monkeypatch, settings
    )
    monkeypatch.setattr(span_writer, "stored_span_rows", _refuse)
    with django_capture_on_commit_callbacks(execute=True):
        counts = backfill_legacy_observation_ids(observe_project)
    assert counts["spans_migrated"] == 1
    assert not ObservationSpan.all_objects.filter(id=legacy_id).exists()
    assert ObservationSpan.objects.filter(id=new_id).exists()
    assert _span_inserts(span_ch_off) == []


@pytest.mark.django_db
def test_langfuse_upsert_reads_nothing_back_with_the_span_flag_off(
    observe_project,
    organization,
    workspace,
    span_ch_off,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    monkeypatch.setattr(span_writer, "stored_span_rows", _refuse)
    obs_id = uuid.uuid4().hex
    assembled = _langfuse_trace(uuid.uuid4().hex, [_observation(obs_id, 12)])
    with django_capture_on_commit_callbacks(execute=True):
        _upsert(observe_project, organization, workspace, assembled)
    assert ObservationSpan.no_workspace_objects.filter(id=obs_id).exists()
    assert _span_inserts(span_ch_off) == []


# ── Trace and session deletes ───────────────────────────────────────────────


@pytest.mark.django_db
def test_trace_delete_queues_its_span_tombstones_after_commit(
    observe_project,
    span_ch,
    tombstones,
    django_capture_on_commit_callbacks,
):
    from tracer.views.trace import _soft_delete_trace_tree

    trace = _pg_span(observe_project).trace
    with django_capture_on_commit_callbacks(execute=True):
        _soft_delete_trace_tree([trace])
        assert tombstones.queued == []
    # The commit callback only queues the task: nothing is read from ClickHouse.
    assert tombstones.queued == [(str(observe_project.id), [str(trace.id)])]
    assert tombstones.pages == []


@pytest.mark.django_db
def test_trace_delete_asks_for_no_tombstone_with_the_span_flag_off(
    observe_project,
    span_ch_off,
    tombstones,
    django_capture_on_commit_callbacks,
):
    from tracer.views.trace import _soft_delete_trace_tree

    trace = _pg_span(observe_project).trace
    with django_capture_on_commit_callbacks(execute=True):
        _soft_delete_trace_tree([trace])
    assert Trace.all_objects.get(id=trace.id).deleted
    assert tombstones.pages == tombstones.queued == []


@pytest.mark.django_db
def test_a_tombstone_task_that_cannot_be_queued_leaves_the_delete_standing(
    observe_project,
    span_ch,
    tombstones,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from tracer.tasks import span_tombstones
    from tracer.views.trace import _soft_delete_trace_tree

    def refuse(*args, **kwargs):
        raise RuntimeError("temporal unavailable")

    monkeypatch.setattr(
        span_tombstones.tombstone_trace_spans_task, "apply_async", refuse
    )
    trace = _pg_span(observe_project).trace
    with capture_logs() as logs, django_capture_on_commit_callbacks(execute=True):
        _soft_delete_trace_tree([trace])
    assert Trace.all_objects.get(id=trace.id).deleted
    failed = "span_dual_write_tombstone_not_queued"
    (event,) = [e for e in logs if e["event"] == failed]
    assert (event["n_traces"], event["error_type"]) == (1, "RuntimeError")
    assert tombstones.pages == []


@pytest.mark.django_db
def test_a_tombstone_task_that_cannot_be_queued_is_logged(
    span_ch, tombstones, django_capture_on_commit_callbacks, monkeypatch
):
    from tracer.tasks import span_tombstones

    def refuse_t1(args, **kwargs):
        if args[1] == ["t1"]:
            raise RuntimeError("temporal unavailable")
        tombstones.queued.append((args[0], list(args[1])))

    monkeypatch.setattr(span_writer, "_TOMBSTONE_TASK_TRACES", 1)
    monkeypatch.setattr(
        span_tombstones.tombstone_trace_spans_task, "apply_async", refuse_t1
    )
    with capture_logs() as logs, django_capture_on_commit_callbacks(execute=True):
        span_writer.retire_trace_spans_on_commit(PROJECT, ["t1", "t2"])
    failed = "span_dual_write_tombstone_not_queued"
    (event,) = [e for e in logs if e["event"] == failed]
    assert (event["n_traces"], event["error_type"]) == (1, "RuntimeError")
    # The failure is swallowed: the next chunk is still queued.
    assert tombstones.queued == [(PROJECT, ["t2"])]
    assert tombstones.pages == []


@pytest.mark.django_db
def test_session_delete_queues_its_span_tombstones_after_commit(
    observe_project,
    trace_session,
    session_trace,
    span_ch,
    tombstones,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from tracer.services.attachments import session_deletion
    from tracer.views.trace_session import _soft_delete_trace_session_tree

    monkeypatch.setattr(session_deletion, "sweep_deleted_sessions", lambda **kw: 0)
    _pg_span(observe_project, trace=session_trace)
    with django_capture_on_commit_callbacks(execute=True):
        _soft_delete_trace_session_tree([trace_session])
        assert tombstones.queued == []
    expected = (str(observe_project.id), [str(session_trace.id)])
    assert tombstones.queued == [expected]
    assert tombstones.pages == []


@pytest.mark.django_db
def test_session_delete_asks_for_no_tombstone_with_the_span_flag_off(
    observe_project,
    trace_session,
    session_trace,
    span_ch_off,
    tombstones,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from tracer.services.attachments import session_deletion
    from tracer.views.trace_session import _soft_delete_trace_session_tree

    monkeypatch.setattr(session_deletion, "sweep_deleted_sessions", lambda **kw: 0)
    # ClickHouse is configured: even so the PG session delete writes no
    # ClickHouse tombstone of any kind while the span flag is off.
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    _pg_span(observe_project, trace=session_trace)
    with django_capture_on_commit_callbacks(execute=True):
        _soft_delete_trace_session_tree([trace_session])
    assert Trace.all_objects.get(id=session_trace.id).deleted
    assert tombstones.pages == tombstones.queued == []
    assert tombstones.session_queued == []


@pytest.mark.django_db
def test_pg_session_delete_queues_no_session_tombstone_task_with_the_span_flag_on(
    observe_project,
    trace_session,
    session_trace,
    span_ch,
    tombstones,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    # The PG session path keeps dev's per-trace task only; the session task
    # would re-read and re-tombstone the same mirrored traces.
    from tracer.services.attachments import session_deletion
    from tracer.views.trace_session import _soft_delete_trace_session_tree

    monkeypatch.setattr(session_deletion, "sweep_deleted_sessions", lambda **kw: 0)
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    _pg_span(observe_project, trace=session_trace)
    with django_capture_on_commit_callbacks(execute=True):
        _soft_delete_trace_session_tree([trace_session])
    assert tombstones.queued == [(str(observe_project.id), [str(session_trace.id)])]
    assert tombstones.session_queued == []


@pytest.mark.django_db
def test_ch_only_session_delete_queues_its_collector_traces_after_commit(
    observe_project,
    span_ch_off,
    tombstones,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from tracer.services.attachments import session_deletion
    from tracer.views import trace_session as view

    survivor = str(uuid.uuid4())
    monkeypatch.setattr(session_deletion, "sweep_deleted_sessions", lambda **kw: 0)
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(
        view,
        "_resolve_ch_session_fields",
        lambda *args: {
            "project_id": str(observe_project.id),
            "canonical_session_id": survivor,
            "external_session_id": "customer-session",
        },
    )
    target = view.TraceSessionView()
    target.kwargs = {"pk": str(uuid.uuid4())}
    with django_capture_on_commit_callbacks(execute=True):
        assert target._destroy_ch_only_session(SimpleNamespace()).status_code == 204
    # Keyed by the survivor id; the task widens it to the remap group.
    assert tombstones.session_queued == [(str(observe_project.id), [survivor])]
    assert tombstones.pages == tombstones.queued == []


@pytest.mark.django_db
def test_no_session_tombstone_is_queued_without_clickhouse(
    tombstones, django_capture_on_commit_callbacks, monkeypatch
):
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: False)
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        span_writer.retire_session_spans_on_commit(PROJECT, ["s1"])
    assert callbacks == []
    assert tombstones.session_queued == []


@pytest.mark.django_db
def test_a_session_tombstone_task_that_cannot_be_queued_is_logged(
    tombstones, django_capture_on_commit_callbacks, monkeypatch
):
    from tracer.tasks import span_tombstones

    def refuse(*args, **kwargs):
        raise RuntimeError("temporal unavailable")

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(
        span_tombstones.tombstone_session_spans_task, "apply_async", refuse
    )
    with capture_logs() as logs, django_capture_on_commit_callbacks(execute=True):
        span_writer.retire_session_spans_on_commit(PROJECT, ["s1", "", "s1"])
    (event,) = [e for e in logs if e["event"] == "session_span_tombstone_not_queued"]
    assert (event["n_sessions"], event["error_type"]) == (1, "RuntimeError")


def _session_pages(monkeypatch, groups, pages, closed=None):
    """Fake the remap read and the membership pages of the session task.
    Each reader the task closes is appended to ``closed`` when it is given.
    The job the task queues for the eval results is not run: see
    test_topics_collector_delete."""
    import tracer.services.clickhouse.v2 as v2
    from tracer.services.public_query import session_traces
    from tracer.tasks.trace_delete_cascade import retire_session_results_task

    reads: list[tuple] = []
    tombstoned: list[list[str]] = []

    class _Reader:
        # ``with`` looks ``__enter__``/``__exit__`` up on the type.
        def remap_groups(self, table, ids):
            return dict(groups)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            if closed is not None:
                closed.append(self)

    monkeypatch.setattr(v2, "get_reader", _Reader)

    def read(project_id, session_id, limit):
        reads.append((project_id, session_id, limit))
        queue = pages.get(session_id) or [[]]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def tombstone(project_id, trace_ids):
        tombstoned.append(list(trace_ids))
        return len(trace_ids)

    monkeypatch.setattr(session_traces, "clickhouse_session_trace_ids", read)
    monkeypatch.setattr(span_writer, "tombstone_trace_spans", tombstone)
    monkeypatch.setattr(retire_session_results_task, "delay", lambda *args: None)
    return reads, tombstoned


def test_the_session_tombstone_task_pages_through_the_whole_remap_group(
    monkeypatch,
):
    from tracer.tasks.span_tombstones import tombstone_session_spans_task

    monkeypatch.setattr(span_writer, "_TOMBSTONE_TASK_TRACES", 2)
    closed: list = []
    reads, tombstoned = _session_pages(
        monkeypatch,
        # "s-new" is an alias of the deleted survivor "s-old"; "s-other"
        # belongs to another group and is never read.
        {"s-new": "s-old", "s-old": "s-old", "s-other": "s-x"},
        {"s-new": [["t2", "t1"], ["t3"]], "s-old": [[]]},
        closed=closed,
    )
    assert tombstone_session_spans_task._original_func(PROJECT, ["s-old"]) == 3
    assert tombstoned == [["t1", "t2"], ["t3"]]
    assert [session for _, session, _ in reads] == ["s-new", "s-new", "s-old"]
    assert {limit for _, _, limit in reads} == {2}
    # The remap reader's client is closed, not left open on the worker.
    assert len(closed) == 1


def test_a_session_page_that_does_not_shrink_is_retried(monkeypatch):
    from tracer.tasks.span_tombstones import tombstone_session_spans_task

    monkeypatch.setattr(span_writer, "_TOMBSTONE_TASK_TRACES", 2)
    _, tombstoned = _session_pages(
        monkeypatch, {}, {"s1": [["t1", "t2"], ["t1", "t2"]]}
    )
    with capture_logs() as logs, pytest.raises(RuntimeError) as raised:
        tombstone_session_spans_task._original_func(PROJECT, ["s1"])
    # The tombstones may lag; the worker retries instead of looping on them.
    assert tombstoned == [["t1", "t2"]]
    assert raised.value.__cause__ is None
    (event,) = [e for e in logs if e["event"] == "session_span_tombstone_failed"]
    assert (event["n_sessions"], event["n_spans"]) == (1, 2)


def test_a_session_still_full_after_its_page_budget_is_retried(monkeypatch):
    from tracer.tasks.span_tombstones import tombstone_session_spans_task

    monkeypatch.setattr(span_writer, "_TOMBSTONE_TASK_TRACES", 1)
    monkeypatch.setattr(span_writer, "_SESSION_TOMBSTONE_PAGES", 2)
    _, tombstoned = _session_pages(monkeypatch, {}, {"s1": [["t1"], ["t2"], ["t3"]]})
    with pytest.raises(RuntimeError):
        tombstone_session_spans_task._original_func(PROJECT, ["s1"])
    # What was done stays done; the retry reads only what is still live.
    assert tombstoned == [["t1"], ["t2"]]


def test_a_failed_session_tombstone_task_raises_without_the_error_text(
    monkeypatch,
):
    from tracer.services.public_query import session_traces
    from tracer.tasks.span_tombstones import tombstone_session_spans_task

    _session_pages(monkeypatch, {}, {})

    def refuse(*args, **kwargs):
        raise RuntimeError("private span text")

    monkeypatch.setattr(session_traces, "clickhouse_session_trace_ids", refuse)
    with pytest.raises(RuntimeError) as raised:
        tombstone_session_spans_task._original_func(PROJECT, ["s1"])
    assert "private span text" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_the_session_tombstone_task_is_registered_with_the_worker():
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
    from tracer.tasks.span_tombstones import tombstone_session_spans_task

    assert _ACTIVITY_REGISTRY[tombstone_session_spans_task.name]["queue"] == "tasks_s"


def test_the_tombstone_tasks_are_retried_for_over_two_hours():
    # Nothing on a schedule queues them again, so the attempts have to outlast
    # a ClickHouse outage or a slow rolling upgrade.
    from tfc.temporal.drop_in.workflow import TaskRunnerInput, _resolve_retry_policy
    from tracer.tasks import span_tombstones

    for task in (
        span_tombstones.tombstone_trace_spans_task,
        span_tombstones.tombstone_session_spans_task,
    ):
        policy = _resolve_retry_policy(
            TaskRunnerInput(
                activity_name=task.name,
                args=[],
                kwargs={},
                max_retries=task._metadata["max_retries"],
                retry_delay=task._metadata["retry_delay"],
            )
        )
        waits = [
            min(policy.initial_interval * 2**attempt, policy.maximum_interval)
            for attempt in range(policy.maximum_attempts - 1)
        ]
        assert sum(waits, timedelta()) > timedelta(hours=2)


@pytest.mark.django_db
def test_a_delete_is_queued_once_per_chunk_of_distinct_trace_ids(
    span_ch, tombstones, django_capture_on_commit_callbacks, monkeypatch
):
    monkeypatch.setattr(span_writer, "_TOMBSTONE_TASK_TRACES", 2)
    with django_capture_on_commit_callbacks(execute=True):
        span_writer.retire_trace_spans_on_commit(PROJECT, ["t1", "t2", "", "t3", "t1"])
    assert tombstones.queued == [(PROJECT, ["t1", "t2"]), (PROJECT, ["t3"])]
    assert tombstones.pages == []


def test_the_tombstone_task_pages_through_every_span_of_its_traces(monkeypatch):
    from tracer.tasks.span_tombstones import tombstone_trace_spans_task

    calls: list[tuple] = []

    def record(project_id, trace_ids, *, limit):
        calls.append((list(trace_ids), limit))
        return 3

    checked: list[list[str]] = []

    def recount(project_id, trace_ids):
        checked.append(list(trace_ids))
        return {}

    monkeypatch.setattr(collector_tombstones, "tombstone_spans", record)
    monkeypatch.setattr(collector_tombstones, "live_span_counts", recount)
    monkeypatch.setattr(span_writer, "_TOMBSTONE_TRACE_CHUNK", 2)
    tombstone_trace_spans_task._original_func(PROJECT, ["t1", "t2", "t3"])
    assert calls == [(["t1", "t2"], sys.maxsize), (["t3"], sys.maxsize)]
    # Each chunk is counted again after its tombstones, with the same ids.
    assert checked == [["t1", "t2"], ["t3"]]


def test_a_tombstone_task_that_leaves_spans_live_raises_for_a_retry(monkeypatch):
    # The reads missed a row (a replica without it yet, or a mirror insert
    # that landed after them): the task must not report success, or the
    # deleted trace stays live with nothing left to retry it.
    from tracer.tasks.span_tombstones import tombstone_trace_spans_task

    monkeypatch.setattr(collector_tombstones, "tombstone_spans", lambda *a, **k: 1)
    monkeypatch.setattr(
        collector_tombstones, "live_span_counts", lambda *a, **k: {"t1": 1}
    )
    with capture_logs() as logs, pytest.raises(RuntimeError) as raised:
        tombstone_trace_spans_task._original_func(PROJECT, ["t1"])
    assert raised.value.__cause__ is None
    (event,) = [e for e in logs if e["event"] == "span_dual_write_tombstone_failed"]
    assert (event["n_traces"], event["n_spans"], event["error_type"]) == (
        1,
        1,
        "SpansStillLive",
    )


def test_a_tombstone_task_whose_recount_fails_raises_without_the_error_text(
    monkeypatch,
):
    from tracer.tasks.span_tombstones import tombstone_trace_spans_task

    def refuse(*args, **kwargs):
        raise RuntimeError("private span text")

    monkeypatch.setattr(collector_tombstones, "tombstone_spans", lambda *a, **k: 1)
    monkeypatch.setattr(collector_tombstones, "live_span_counts", refuse)
    with pytest.raises(RuntimeError) as raised:
        tombstone_trace_spans_task._original_func(PROJECT, ["t1"])
    assert "private span text" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_a_failed_tombstone_task_raises_without_the_error_text(monkeypatch):
    from tracer.tasks.span_tombstones import tombstone_trace_spans_task

    def refuse(*args, **kwargs):
        raise RuntimeError("private span text")

    monkeypatch.setattr(collector_tombstones, "tombstone_spans", refuse)
    with capture_logs() as logs, pytest.raises(RuntimeError) as raised:
        tombstone_trace_spans_task._original_func(PROJECT, ["t1"])
    assert "private span text" not in str(raised.value)
    assert raised.value.__cause__ is None
    (event,) = [e for e in logs if e["event"] == "span_dual_write_tombstone_failed"]
    assert (event["n_traces"], event["error_type"]) == (1, "RuntimeError")


def test_the_tombstone_task_marks_trace_rows_before_their_spans(monkeypatch):
    from tracer.tasks.span_tombstones import tombstone_trace_spans_task

    done: list[tuple] = []

    def mark_rows(project_id, trace_ids):
        if "t2" in trace_ids:
            raise RuntimeError("private trace text")
        done.append(("rows", project_id, list(trace_ids)))

    def mark_spans(project_id, trace_ids, *, limit):
        done.append(("spans", project_id, list(trace_ids)))
        return 1

    monkeypatch.setattr(span_writer, "_TOMBSTONE_TRACE_CHUNK", 1)
    monkeypatch.setattr(collector_tombstones, "tombstone_trace_rows", mark_rows)
    monkeypatch.setattr(collector_tombstones, "tombstone_spans", mark_spans)
    monkeypatch.setattr(collector_tombstones, "live_span_counts", lambda *a: {})
    with pytest.raises(RuntimeError) as raised:
        tombstone_trace_spans_task._original_func(PROJECT, ["t1", "t2"])
    assert "private trace text" not in str(raised.value)
    # t2's row was refused, so its spans stay live: the retry of a session
    # delete finds its traces by them and marks the row then.
    assert done == [("rows", PROJECT, ["t1"]), ("spans", PROJECT, ["t1"])]


class _TraceRowReads:
    """Stands in for ``collector_tombstones.V2AnalyticsQueryService`` over the
    live ``traces`` rows of a project, given as column dicts."""

    def __init__(self, *rows):
        self.rows = rows
        self.calls: list[tuple] = []

    def __call__(self):
        return self

    def execute_ch_query(self, query, params, **kwargs):
        self.calls.append((query, params))
        # The columns the statement itself asks for, in its order.
        columns = re.search(r"tuple\((.+?)\)", query).group(1).split(", ")
        return SimpleNamespace(
            data=[
                {"trace_row": tuple(row[column] for column in columns)}
                for row in self.rows
                if row["id"] in params["trace_ids"]
            ]
        )


def _trace_row(version):
    """A stored ``traces`` row of ``TRACE``, as a column dict."""
    row = dict.fromkeys(trace_writer._TRACE_COLUMNS)
    row.update(
        id=TRACE,
        project_id=PROJECT,
        name="checkout",
        external_id="order-1",
        metadata='{"plan": "pro"}',
        created_at=START,
        updated_at=START,
        is_deleted=0,
        _version=version,
    )
    return row


def test_a_trace_row_tombstone_repeats_the_row_and_outranks_it(span_ch, monkeypatch):
    # A stored version ahead of this clock (another writer's) is still beaten.
    ahead = time.time_ns() + 3_600_000_000_000
    stored = _trace_row(ahead)
    reads = _TraceRowReads(stored)
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    # An id that is not a UUID has no ``traces`` row and is not asked for.
    assert collector_tombstones.tombstone_trace_rows(PROJECT, [TRACE, "t1"]) == 1
    ((table, rows, columns),) = span_ch.inserts
    assert table == "traces"
    (sent,) = [dict(zip(columns, row, strict=True)) for row in rows]
    assert sent["updated_at"] > START
    # Everything but the content, which a deleted trace has no use for.
    content = {"metadata", "input", "output", "error"}
    kept = {name: value for name, value in stored.items() if name not in content}
    assert sent == {
        **kept,
        "is_deleted": 1,
        "updated_at": sent["updated_at"],
        "_version": ahead + 1,
    }
    ((query, params),) = reads.calls
    assert params == {"project_id": PROJECT, "trace_ids": (TRACE,)}
    assert "written_before" not in query


def test_a_trace_row_written_after_the_deletion_is_left_to_the_read(
    span_ch, monkeypatch
):
    reads = _TraceRowReads()
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    assert (
        collector_tombstones.tombstone_trace_rows(
            PROJECT, [TRACE], written_before=START
        )
        == 0
    )
    assert span_ch.inserts == []
    ((query, params),) = reads.calls
    assert "max(_version) <= %(written_before)s" in query
    assert params["written_before"] == calendar.timegm(START.timetuple()) * 10**9


@pytest.mark.django_db
def test_a_trace_delete_that_cannot_mark_its_trace_rows_queues_the_retry(
    observe_project, django_capture_on_commit_callbacks, monkeypatch
):
    from tracer.services import trace_delete
    from tracer.tasks.trace_delete_cascade import (
        retire_ch_only_dependents_task,
        retire_ch_only_session_copies_task,
    )

    asked: list[tuple] = []
    queued: list[tuple] = []

    def refuse(project_id, trace_ids, *, written_before):
        asked.append((project_id, trace_ids, written_before))
        raise RuntimeError("clickhouse unavailable")

    def queue(task):
        return lambda *args, **kwargs: queued.append((task, args, kwargs))

    monkeypatch.setattr(collector_tombstones, "tombstone_trace_rows", refuse)
    monkeypatch.setattr(collector_tombstones, "session_ids_of_traces", lambda *a: [])
    for task in (retire_ch_only_dependents_task, retire_ch_only_session_copies_task):
        monkeypatch.setattr(task, "delay", queue(task))
    with django_capture_on_commit_callbacks(execute=True):
        trace_delete._retire_ch_only_dependents_logged(
            observe_project, [TRACE], cutoff=START
        )
    assert asked == [(observe_project.id, [TRACE], START)]
    # Only what ClickHouse did not answer for is run again. The retry keeps
    # the deletion time, so it cannot touch a re-sent trace.
    ((task, args, kwargs),) = queued
    assert task is retire_ch_only_session_copies_task
    assert args[:3] == (str(observe_project.id), [TRACE], START.isoformat())
    assert len(args) == 4
    assert kwargs == {}


def _ch_span(**overrides):
    """A ``spans`` row as ClickHouse stores it, in insert column order."""
    return row_to_tuple(adapt(_pg_row(**overrides)))


def _stored(version, *, deleted=False, **overrides):
    """A physical ``spans`` row and its ``_version``, as ClickHouse keeps it."""
    row = list(_ch_span(**overrides))
    row[CH_INSERT_COLUMNS.index("is_deleted")] = int(deleted)
    return tuple(row), version


# How the trace-detail read groups a span (trace_detail_reads.py,
# ``build_identity_query``): one live group per identity it serves.
_READER_IDENTITY = ("project_id", "trace_id", "id", "start_time")


class _GroupingReads:
    """Stands in for ``collector_tombstones.V2AnalyticsQueryService`` over a
    set of physical ``spans`` rows: ``stored`` ``(row, _version)`` pairs plus
    every ``spans`` row the fake client has received since.

    Each read takes the column list of its own inner
    ``GROUP BY ... HAVING argMax(is_deleted, _version) = 0`` from the SQL and
    keeps the groups whose newest row is live, as ClickHouse would, so the
    test sees what the module's grouping really selects. The count read
    counts distinct span ids for ``uniqExact(id)`` and groups for
    ``count()``."""

    _AT = {name: at for at, name in enumerate(CH_INSERT_COLUMNS)}
    _GROUP_BY = re.compile(
        r"GROUP BY ([\w,\s]+?)\s+HAVING argMax\(is_deleted, _version\) = 0"
    )

    def __init__(self, stored, client):
        self.stored = list(stored)
        self.client = client
        self.queries: list[tuple] = []

    def __call__(self):
        return self

    def _rows(self):
        sent = [
            (tuple(row[:-1]), row[-1])
            for table, rows, _columns in self.client.inserts
            if table == "spans"
            for row in rows
        ]
        return self.stored + sent

    def _value(self, row, name):
        return str(row[self._AT[name]])

    def _key(self, row, version):
        return self._value(row, "trace_id"), self._value(row, "id"), version

    def live_groups(self, columns, trace_ids):
        """Groups of ``(row, _version)`` by ``columns`` whose newest is live."""
        groups: dict[tuple, list] = {}
        for row, version in self._rows():
            if self._value(row, "trace_id") in trace_ids:
                key = tuple(self._value(row, name) for name in columns)
                groups.setdefault(key, []).append((row, version))
        deleted_at = self._AT["is_deleted"]
        return [
            members
            for members in groups.values()
            if not max(members, key=lambda member: member[1])[0][deleted_at]
        ]

    def reader_live(self, trace_ids):
        """``(span id, start_time)`` of each identity trace detail serves."""
        live = self.live_groups(_READER_IDENTITY, trace_ids)
        return sorted(
            (self._value(m[0][0], "id"), self._value(m[0][0], "start_time"))
            for m in live
        )

    def execute_ch_query(self, query, params, **kwargs):
        self.queries.append((query, params))
        trace_ids = {str(t) for t in params["trace_ids"]}
        if "HAVING" not in query:
            wanted = set(params["keys"])
            return SimpleNamespace(
                data=[
                    {"span_row": row, "span_version": version}
                    for row, version in self._rows()
                    if self._key(row, version) in wanted
                ]
            )
        match = self._GROUP_BY.search(query)
        columns = [name.strip() for name in match.group(1).split(",")]
        groups = self.live_groups(columns, trace_ids)
        if "n_spans" in query:
            per_trace: dict[str, list] = {}
            for members in groups:
                row = members[0][0]
                trace, span = self._value(row, "trace_id"), self._value(row, "id")
                per_trace.setdefault(trace, []).append(span)
            distinct = "uniqExact(id)" in query
            counts = {
                trace: len(set(ids)) if distinct else len(ids)
                for trace, ids in per_trace.items()
            }
            return SimpleNamespace(
                data=[{"trace_id": t, "n_spans": n} for t, n in counts.items()]
            )
        cursor = (params["after_trace"], params["after_id"])
        per_span: dict[tuple, list] = {}
        for members in groups:
            row = members[0][0]
            key = (self._value(row, "trace_id"), self._value(row, "id"))
            if key > cursor:
                per_span.setdefault(key, []).append(max(v for _, v in members))
        page = sorted(per_span.items())[: params["limit"]]
        return SimpleNamespace(
            data=[
                {"trace_id": t, "id": s, "span_versions": versions}
                for (t, s), versions in page
            ]
        )


def test_a_trace_delete_tombstones_every_live_identity_of_a_span(span_ch, monkeypatch):
    # A collector row and a mirror of one span id under different sort keys:
    # a tombstone at the newest only would leave the other key live.
    reads = _GroupingReads(
        [
            _stored(10, resource_attributes={"service.name": "collector"}),
            _stored(20),
        ],
        span_ch,
    )
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    collect: dict = {}
    # ``limit`` and the count are spans, not identities: both rows still go.
    assert (
        collector_tombstones.tombstone_spans(PROJECT, [TRACE], limit=1, collect=collect)
        == 1
    )
    assert collect == {TRACE: {"span-a"}}
    (sent,) = _span_inserts(span_ch)
    assert sorted(row["service_name"] for row in sent) == ["", "collector"]
    assert {row["is_deleted"] for row in sent} == {1}
    assert min(row["_version"] for row in sent) > 20
    # Two rows of one span id in one insert: sent with the dedup off.
    assert span_ch.kwargs == [{"settings": {"optimize_on_insert": 0}}]
    assert collector_tombstones.live_span_counts(PROJECT, [TRACE]) == {}


def test_identities_inside_one_hour_are_both_tombstoned_in_one_insert(
    span_ch, monkeypatch
):
    # Same sort key, different exact start_time: trace detail serves both, so
    # a tombstone at the newest only would leave the older one on screen.
    moved = START + timedelta(seconds=7)
    reads = _GroupingReads([_stored(10), _stored(20, start_time=moved)], span_ch)
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    assert len(reads.reader_live([TRACE])) == 2
    assert collector_tombstones.tombstone_spans(PROJECT, [TRACE], limit=10) == 1
    (sent,) = _span_inserts(span_ch)
    assert sorted(row["start_time"] for row in sent) == [START, moved]
    assert {row["is_deleted"] for row in sent} == {1}
    # One block keeps both only with the dedup off (they share a sort key).
    assert span_ch.kwargs == [{"settings": {"optimize_on_insert": 0}}]
    assert reads.reader_live([TRACE]) == []


def test_tombstone_pages_advance_per_span_id(span_ch, monkeypatch):
    monkeypatch.setattr(collector_tombstones, "_READ_CHUNK", 1)
    reads = _GroupingReads(
        [_stored(10, id="span-a"), _stored(10, id="span-b")], span_ch
    )
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    assert collector_tombstones.tombstone_spans(PROJECT, [TRACE], limit=10) == 2
    # The keys are read once, however many pages of rows follow: that read goes
    # over the whole project each time.
    assert _key_reads(reads) == [("", "", 10)]
    assert [
        [span for _trace, span, _version in params["keys"]]
        for query, params in reads.queries
        if "span_row" in query
    ] == [["span-a"], ["span-b"]]
    assert [row["id"] for row in _span_rows(span_ch)] == ["span-a", "span-b"]
    # One row per span id per insert: sent as before, with no settings.
    assert span_ch.kwargs == [{}, {}]


def _key_reads(reads):
    """``(after_trace, after_id, limit)`` of each read of live span keys."""
    return [
        (params["after_trace"], params["after_id"], params["limit"])
        for query, params in reads.queries
        if "groupArray" in query
    ]


def test_a_delete_at_the_cap_reads_its_span_keys_once(span_ch, monkeypatch):
    # 1,200 spans are three pages of rows; the keys took one read per page.
    from tracer.services.trace_delete import DEFAULT_MAX_DELETE_SPANS

    reads = _GroupingReads(
        [_stored(10, id=f"span-{n:04d}") for n in range(1200)], span_ch
    )
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    collect: dict = {}
    assert (
        collector_tombstones.tombstone_spans(
            PROJECT, [TRACE], limit=DEFAULT_MAX_DELETE_SPANS, collect=collect
        )
        == 1200
    )
    assert _key_reads(reads) == [("", "", DEFAULT_MAX_DELETE_SPANS)]
    assert [len(rows) for rows in _span_inserts(span_ch)] == [500, 500, 200]
    assert len(collect[TRACE]) == 1200
    assert collector_tombstones.live_span_counts(PROJECT, [TRACE]) == {}


def test_a_delete_with_no_cap_reads_its_keys_in_bounded_pages(span_ch, monkeypatch):
    # The queued tombstone task passes no cap: its key reads stay bounded.
    monkeypatch.setattr(collector_tombstones, "_KEY_READ_CHUNK", 2)
    reads = _GroupingReads([_stored(10, id=f"span-{n}") for n in range(5)], span_ch)
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    written = collector_tombstones.tombstone_spans(PROJECT, [TRACE], limit=sys.maxsize)
    assert written == 5
    assert _key_reads(reads) == [
        ("", "", 2),
        (TRACE, "span-1", 2),
        (TRACE, "span-3", 2),
    ]
    assert collector_tombstones.live_span_counts(PROJECT, [TRACE]) == {}


def test_a_delete_never_writes_more_spans_than_its_limit(span_ch, monkeypatch):
    monkeypatch.setattr(collector_tombstones, "_READ_CHUNK", 2)
    reads = _GroupingReads([_stored(10, id=f"span-{n}") for n in range(5)], span_ch)
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    assert collector_tombstones.tombstone_spans(PROJECT, [TRACE], limit=3) == 3
    assert [row["id"] for row in _span_rows(span_ch)] == ["span-0", "span-1", "span-2"]
    assert collector_tombstones.live_span_counts(PROJECT, [TRACE]) == {TRACE: 2}


def test_a_delete_at_the_span_cap_also_counts_a_span_live_under_an_old_identity(
    span_ch, monkeypatch
):
    # span-a moved inside its hour without a retired old row, then its new
    # identity was tombstoned: trace detail still serves the old one. It sorts
    # first, so a count that missed it would let the capped delete spend its
    # budget on it and leave span-c live while reporting the trace gone.
    from tracer.services import trace_delete

    moved = START + timedelta(seconds=7)
    reads = _GroupingReads(
        [
            _stored(10, id="span-a"),
            _stored(20, id="span-a", start_time=moved, deleted=True),
            _stored(10, id="span-b"),
            _stored(10, id="span-c"),
        ],
        span_ch,
    )
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    assert [span for span, _start in reads.reader_live([TRACE])] == [
        "span-a",
        "span-b",
        "span-c",
    ]
    counts = collector_tombstones.live_span_counts(PROJECT, [TRACE])
    assert counts == {TRACE: 3}
    expected = sum(counts.values())
    project = SimpleNamespace(id=PROJECT)
    spans_of: dict = {}
    # The cap equals the live count, as when a delete is exactly at the cap.
    assert trace_delete._tombstone_ch_traces(
        project, [TRACE], expected, expected, spans_of
    )
    assert spans_of == {TRACE: {"span-a", "span-b", "span-c"}}
    assert reads.reader_live([TRACE]) == []
    assert collector_tombstones.live_span_counts(PROJECT, [TRACE]) == {}
    assert trace_delete._still_live(project, [TRACE]) == set()


def test_a_trace_left_live_only_under_an_old_identity_is_still_live(
    span_ch, monkeypatch
):
    # After a give-up, the recount decides deleted vs failed: a trace whose
    # only live copy is an old identity is still served, so it is not gone.
    from tracer.services import trace_delete

    moved = START + timedelta(seconds=7)
    reads = _GroupingReads(
        [_stored(10), _stored(20, start_time=moved, deleted=True)], span_ch
    )
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    project = SimpleNamespace(id=PROJECT)
    assert trace_delete._still_live(project, [TRACE]) == {TRACE}


def _day_fields(days_back, **overrides):
    """Row fields of a span that started ``days_back`` days before ``START``."""
    start = START - timedelta(days=days_back)
    return {
        "id": f"span-{days_back:03d}",
        "start_time": start,
        "end_time": start + timedelta(seconds=1),
        "created_at": start,
        "updated_at": start + timedelta(microseconds=1),
        **overrides,
    }


def _days(rows):
    """The distinct UTC ``start_time`` days (``spans`` partitions) of rows."""
    return {row["start_time"].astimezone(UTC).date() for row in rows}


def test_a_tombstone_page_over_many_days_is_cut_into_blocks_of_100_days(
    span_ch, monkeypatch
):
    # One page of 150 spans on 150 days. ``spans`` is PARTITION BY
    # toDate(start_time), and ClickHouse refuses an insert block over more
    # than 100 partitions, so one insert would fail on every retry.
    reads = _GroupingReads([_stored(10, **_day_fields(n)) for n in range(150)], span_ch)
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    assert collector_tombstones.tombstone_spans(PROJECT, [TRACE], limit=1000) == 150
    first, second = _span_inserts(span_ch)
    assert (len(first), len(second)) == (100, 50)
    assert (len(_days(first)), len(_days(second))) == (100, 50)
    assert not _days(first) & _days(second)
    assert {row["is_deleted"] for row in first + second} == {1}
    # One row per span id in each block: both sent as before.
    assert span_ch.kwargs == [{}, {}]
    assert collector_tombstones.live_span_counts(PROJECT, [TRACE]) == {}


def test_only_the_block_holding_two_rows_of_a_span_turns_the_dedup_off(
    span_ch, monkeypatch
):
    # span-a has two identities inside one hour (one day, one block); the
    # other block holds one row per span id and is sent as before.
    moved = START + timedelta(seconds=7)
    reads = _GroupingReads(
        [_stored(10), _stored(20, start_time=moved)]
        + [_stored(10, **_day_fields(n)) for n in range(1, 151)],
        span_ch,
    )
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    assert collector_tombstones.tombstone_spans(PROJECT, [TRACE], limit=1000) == 151
    first, second = _span_inserts(span_ch)
    assert sorted(row["start_time"] for row in first if row["id"] == "span-a") == [
        START,
        moved,
    ]
    assert (len(_days(first)), len(_days(second))) == (100, 51)
    assert span_ch.kwargs == [{"settings": {"optimize_on_insert": 0}}, {}]
    assert reads.reader_live([TRACE]) == []


def test_a_tombstone_page_within_100_days_is_still_one_insert(span_ch, monkeypatch):
    reads = _GroupingReads([_stored(10, **_day_fields(n)) for n in range(100)], span_ch)
    monkeypatch.setattr(collector_tombstones, "V2AnalyticsQueryService", reads)
    assert collector_tombstones.tombstone_spans(PROJECT, [TRACE], limit=1000) == 100
    (sent,) = _span_inserts(span_ch)
    assert len(_days(sent)) == 100
    assert span_ch.kwargs == [{}]


def test_partition_days_are_utc_days_of_aware_and_naive_start_times():
    at = CH_INSERT_COLUMNS.index("start_time")

    def row(start):
        values = [None] * (len(CH_INSERT_COLUMNS) + 1)
        values[at] = start
        return tuple(values)

    # 23:30 at UTC-5 is 04:30 UTC the next day, the day of the naive row
    # (taken as UTC, the column's zone); the last row is a day later.
    utc_minus_5 = timezone(-timedelta(hours=5))
    late_evening = row(datetime(2026, 5, 1, 23, 30, tzinfo=utc_minus_5))
    naive = row(datetime(2026, 5, 2, 1, 0))
    next_day = row(datetime(2026, 5, 3, 0, 0, tzinfo=UTC))
    assert split_by_partition_day([late_evening, naive, next_day], max_days=1) == [
        [late_evening, naive],
        [next_day],
    ]
    assert split_by_partition_day([late_evening, naive, next_day]) == [
        [late_evening, naive, next_day]
    ]
    assert split_by_partition_day([]) == []


def test_the_tombstone_task_is_registered_with_the_worker():
    from tfc.temporal.common.registry import TEMPORAL_ACTIVITY_MODULES
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
    from tracer.tasks.span_tombstones import tombstone_trace_spans_task

    assert "tracer.tasks.span_tombstones" in TEMPORAL_ACTIVITY_MODULES
    assert _ACTIVITY_REGISTRY[tombstone_trace_spans_task.name]["queue"] == "tasks_s"


@pytest.mark.django_db
def test_version_delete_mirrors_its_spans_outside_its_traces(
    project,
    project_version,
    span_ch,
    tombstones,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from tracer.views import project_version as version_views

    monkeypatch.setattr(
        version_views, "_retire_version_only_span_evaluations", lambda *args: None
    )
    unversioned_trace = Trace.objects.create(project=project, name="no version")
    span = _pg_span(project, unversioned_trace, project_version=project_version)
    with django_capture_on_commit_callbacks(execute=True):
        version_views._soft_delete_project_version_tree([project_version])
    stored = ObservationSpan.all_objects.get(id=span.id)
    assert stored.deleted and stored.updated_at > span.updated_at
    (row,) = _span_rows(span_ch)
    assert (row["id"], row["is_deleted"]) == (span.id, 1)
    assert row["_version"] == _ns(stored.updated_at)
    assert tombstones.pages == tombstones.queued == []


# ── Eval status ─────────────────────────────────────────────────────────────


def _not_started_span(project, trace, project_version):
    return _pg_span(
        project,
        trace,
        project_version=project_version,
        eval_status=StatusType.NOT_STARTED.value,
    )


@pytest.mark.django_db
def test_the_eval_pass_mirrors_the_spans_it_moved_in_one_insert(
    project,
    trace,
    project_version,
    span_ch,
    django_capture_on_commit_callbacks,
):
    import tracer.utils.span as span_module

    spans = [_not_started_span(project, trace, project_version) for _ in range(2)]
    with django_capture_on_commit_callbacks(execute=True):
        span_module.run_evals_on_spans._original_func()
    (sent,) = _span_inserts(span_ch)
    assert {row["id"] for row in sent} == {span.id for span in spans}
    for row in sent:
        stored = ObservationSpan.objects.get(id=row["id"])
        assert row["eval_status"] == StatusType.COMPLETED.value
        assert row["_version"] == _ns(stored.updated_at)


@pytest.mark.django_db
def test_the_eval_pass_reads_nothing_back_with_the_span_flag_off(
    project,
    trace,
    project_version,
    span_ch_off,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    import tracer.utils.span as span_module

    monkeypatch.setattr(span_writer, "stored_span_rows", _refuse)
    span = _not_started_span(project, trace, project_version)
    with django_capture_on_commit_callbacks(execute=True):
        span_module.run_evals_on_spans._original_func()
    span.refresh_from_db()
    assert span.eval_status == StatusType.COMPLETED.value
    assert _span_inserts(span_ch_off) == []


@pytest.mark.django_db
def test_an_eval_status_save_mirrors_the_changed_row(
    project,
    trace,
    project_version,
    span_ch,
    django_capture_on_commit_callbacks,
):
    from tracer.utils.eval import _save_eval_status

    span = _not_started_span(project, trace, project_version)
    with django_capture_on_commit_callbacks(execute=True):
        _save_eval_status(span, StatusType.FAILED.value)
    (row,) = _span_rows(span_ch)
    span.refresh_from_db()
    assert row["eval_status"] == StatusType.FAILED.value
    assert row["_version"] == _ns(span.updated_at)

    # A span read from ClickHouse saves nothing to Postgres: nothing is sent.
    span_ch.inserts.clear()
    span.save = lambda *args, **kwargs: None
    with django_capture_on_commit_callbacks(execute=True):
        _save_eval_status(span, StatusType.COMPLETED.value)
    assert _span_inserts(span_ch) == []


@pytest.mark.django_db
def test_an_eval_status_save_keeps_a_span_deleted_during_its_evals(
    project,
    trace,
    project_version,
    span_ch,
    django_capture_on_commit_callbacks,
):
    from tracer.utils.eval import _save_eval_status

    span = _not_started_span(project, trace, project_version)
    # A trace delete marks the span with a queryset update while it runs.
    ObservationSpan.objects.filter(id=span.id).update(deleted=True)
    with django_capture_on_commit_callbacks(execute=True):
        _save_eval_status(span, StatusType.COMPLETED.value)
    stored = ObservationSpan.all_objects.get(id=span.id)
    assert stored.deleted and stored.eval_status == StatusType.COMPLETED.value
    (row,) = _span_rows(span_ch)
    assert (row["is_deleted"], row["_version"]) == (1, _ns(stored.updated_at))


@pytest.mark.django_db
def test_an_eval_status_save_reads_nothing_back_with_the_span_flag_off(
    project,
    trace,
    project_version,
    span_ch_off,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from tracer.utils.eval import _save_eval_status

    monkeypatch.setattr(span_writer, "stored_span_rows", _refuse)
    span = _not_started_span(project, trace, project_version)
    with django_capture_on_commit_callbacks(execute=True):
        _save_eval_status(span, StatusType.COMPLETED.value)
    span.refresh_from_db()
    assert span.eval_status == StatusType.COMPLETED.value
    assert _span_inserts(span_ch_off) == []
