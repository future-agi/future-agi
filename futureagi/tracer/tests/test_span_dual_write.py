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
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from model_hub.models.choices import StatusType
from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.services.trajectdb.writers import (
    deletes as collector_tombstones,
    traces as trace_writer,
)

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


# ── OTel create (REST single span) ──────────────────────────────────────────


# ── REST bulk create, edit and delete ───────────────────────────────────────


# ── OTLP batch task ─────────────────────────────────────────────────────────


# ── Langfuse upsert ─────────────────────────────────────────────────────────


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


# ── Trace and session deletes ───────────────────────────────────────────────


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


def test_the_tombstone_task_is_registered_with_the_worker():
    from tfc.temporal.common.registry import TEMPORAL_ACTIVITY_MODULES
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
    from tracer.tasks.span_tombstones import tombstone_trace_spans_task

    assert "tracer.tasks.span_tombstones" in TEMPORAL_ACTIVITY_MODULES
    assert _ACTIVITY_REGISTRY[tombstone_trace_spans_task.name]["queue"] == "tasks_s"


# ── Eval status ─────────────────────────────────────────────────────────────


def _not_started_span(project, trace, project_version):
    return _pg_span(
        project,
        trace,
        project_version=project_version,
        eval_status=StatusType.NOT_STARTED.value,
    )


