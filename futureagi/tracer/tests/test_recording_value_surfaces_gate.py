"""Regression tests for trace-wide recording gating on value surfaces.

Covers:
1. Exact attribute-detail snapshots (``exact_attribute_detail`` +
   ``tasks.exact_aggregation._attribute_detail_payload``).
2. System-metric filter value pickers (``filter_value_reads`` +
   ``DashboardViewSet.filter_values`` + ``ai_filter``).
3. Dashboard breakdown series labels on both spans (``system_metric`` /
   ``custom_attribute``) and eval usage (``eval_metric``) metrics, plus
   ``DashboardWidgetViewSet._execute_ch_query_config``.

The values, their source traces and what those traces name are read from spans
in the test's TrajectDB (``_Live``), and the runs that decide them are real.
Only the tests of how the source lookup walks a window use an in-memory store
(``_FakeTraceStore``): they need a server that runs out of memory or time at a
chosen statement.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from model_hub.tests.test_eval_playground_call_recording_gate import (
    evidence_execute_for,
)
from tracer.services import simulation_recordings
from tracer.services.exact_aggregation_cache import exact_payload_is_complete
from tracer.services.read_deadlines import (
    ReadDeadline,
    ReadDeadlineExceeded,
    read_deadline,
)
from tracer.services.simulation_recordings import PROVENANCE_TABLE
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
)
from tracer.services.trajectdb import value_recording_gate
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbError,
    TrajectDbRateLimitError,
    TrajectDbTimeoutError,
    TrajectDbUnavailableError,
)
from tracer.services.trajectdb.exact_attribute_detail import (
    read_exact_attribute_detail,
)
from tracer.services.trajectdb.filter_value_reads import (
    FilterValueRead,
    read_end_user_filter_value_cursor_page,
    read_session_message_filter_values,
    read_span_system_filter_value_cursor_page,
    read_span_system_filter_values,
)
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    DashboardQueryBuilder,
)
from tracer.services.trajectdb.span_reader import to_ns
from tracer.services.trajectdb.value_recording_gate import (
    _window_slices,
    decide_url_values,
)
from tracer.services.trajectdb.writers.dimensions import (
    CuratedEndUser,
    CuratedSession,
    write_dimensions,
)
from tracer.tests._tdb_seed import seed_spans
from tracer.tests.test_simulation_call_recordings import linked_call

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
ORG_ID = "00000000-0000-4000-8000-000000000010"
WORKSPACE_ID = "00000000-0000-4000-8000-000000000020"

WITHHELD_CALL_ID = "11111111-1111-4111-8111-111111111111"
KEPT_CALL_ID = "22222222-2222-4222-8222-222222222222"

WITHHELD_TRACE = "trace-withheld-01"
KEPT_TRACE = "trace-kept-03"

RECORDING_URL_WITHHELD = "https://recordings.example.test/calls/secret-audio.mp3"
GENERIC_URL_WITHHELD = "https://cdn.example.test/attachments/other-asset.png"
RECORDING_URL_KEPT = "https://recordings.example.test/calls/kept-audio.mp3"

ATTRIBUTE_SQL = "attributes[{sv_key:String}]"
HELD_SQL = "attributes[{sv_key:String}] IS NOT NULL"


# ---------------------------------------------------------------------------
# Values in TrajectDB
# ---------------------------------------------------------------------------


class _Recorded:
    """The evidence read's executor, with every statement it was given. With
    ``fail``, the statements that say what a trace names cannot be answered."""

    def __init__(self, *, fail: bool = False) -> None:
        self.execute = simulation_recordings.evidence_execute
        self.fail = fail
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(
        self, sql: str, params: Any, settings: Any, timeout_ms: int
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params)))
        if self.fail and "ev_key_traces" in params:
            raise TrajectDbUnavailableError("busy", status=503)
        return self.execute(sql, params, settings, timeout_ms)

    def sources(self) -> list[str]:
        """The statements that looked for the traces of a value."""
        return [sql for sql, params in self.calls if "sv_values" in params]

    def reads(self) -> int:
        """How many statements asked what a trace names."""
        return sum("ev_key_traces" in params for _sql, params in self.calls)


class _Live:
    """Traces of one project. The values sit on spans that name nothing: a
    sibling span links the trace's call, so only the whole trace decides them."""

    def __init__(self, project: Any, organization: Any, workspace: Any) -> None:
        self.project = project
        self.organization = organization
        self.workspace = workspace
        self.start = datetime.now(UTC) - timedelta(hours=1)
        self.window = (self.start - timedelta(days=6), datetime.now(UTC))

    @property
    def id(self) -> str:
        return str(self.project.id)

    def call(self, level: str) -> str:
        """A call whose run keeps its recordings (``full``) or not (``traces``)."""
        return str(linked_call(self.organization, self.workspace, level).id)

    def _span(self, trace: str, **values: Any) -> dict[str, Any]:
        return {
            "id": uuid.uuid4().hex[:16],
            "trace_id": trace,
            "project_id": self.id,
            "org_id": str(self.organization.id),
            "parent_span_id": None,
            "name": "turn",
            "observation_type": "llm",
            "status": "OK",
            "start_time": self.start,
            "end_time": self.start + timedelta(seconds=1),
            "latency_ms": 1_000,
            "span_attributes": {},
            "metadata": {},
            "created_at": self.start,
            "updated_at": self.start,
            **values,
        }

    def trace(
        self,
        *spans: dict[str, Any],
        call: str | None = None,
        resources: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """One trace: a parentless span with each of ``spans`` as its fields, and
        a child that links ``call`` and holds ``resources``."""
        trace = str(uuid.uuid4())
        rows = [self._span(trace, **values) for values in spans]
        rows.append(
            self._span(
                trace,
                parent_span_id=rows[0]["id"],
                name="link",
                span_attributes={SIMULATION_MARK_KEY: call} if call else {},
                resource_attributes=resources or {},
            )
        )
        seed_spans(rows)
        cache.clear()
        return rows

    def standard(self, field: Callable[[str], dict[str, Any]], *plain: str) -> None:
        """``field(value)`` on spans: two URLs whose trace is withheld, one whose
        trace keeps its recordings, and the ``plain`` values."""
        self.trace(
            field(RECORDING_URL_WITHHELD),
            field(GENERIC_URL_WITHHELD),
            call=self.call("traces"),
        )
        self.trace(field(RECORDING_URL_KEPT), call=self.call("full"))
        self.trace(*(field(value) for value in plain))


@pytest.fixture
def live(observe_project: Any, organization: Any, workspace: Any) -> _Live:
    return _Live(observe_project, organization, workspace)


def _attribute(key: str) -> Callable[[Any], dict[str, Any]]:
    return lambda value: {"span_attributes": {key: value}}


# ---------------------------------------------------------------------------
# An in-memory store, for the walks of the source lookup
# ---------------------------------------------------------------------------


def _stub_recording_visibility(
    monkeypatch: pytest.MonkeyPatch,
    *,
    has_calls: bool = True,
    withheld_calls: frozenset[str] = frozenset({WITHHELD_CALL_ID}),
) -> None:
    from simulate.utils import recording_visibility

    monkeypatch.setattr(
        recording_visibility,
        "organization_has_calls",
        lambda org, _memo=None: True if org is None else has_calls,
    )
    monkeypatch.setattr(
        recording_visibility,
        "resolve_provider_call_ids",
        lambda _provider_ids, _org, _memo=None: {},
    )
    monkeypatch.setattr(
        recording_visibility,
        "withheld_linked_call_ids",
        lambda call_ids, org, _memo=None: (
            set(call_ids)
            if org is None
            else {cid for cid in call_ids if cid in withheld_calls}
        ),
    )


def _memory_overrun() -> TrajectDbError:
    """A statement over the server's memory limit."""
    return TrajectDbRateLimitError("memory limit exceeded", status=400, code=241)


class _FakeTraceStore:
    """An ``EvidenceExecute`` over ``span_times`` (value -> trace id -> the start
    times of its spans that hold it). The source lookup honours its window, takes
    each trace's newest matching span and keeps the newest traces of each value,
    as the statement does. ``calls_of`` holds the call each trace links."""

    def __init__(
        self,
        span_times: dict[str, dict[str, list[datetime]]],
        calls_of: dict[str, str],
        *,
        fail_evidence: bool = False,
        fail_source: (
            Callable[[int, dict[str, Any]], BaseException | None] | None
        ) = None,
    ) -> None:
        self.span_times = span_times
        self.fail_evidence = fail_evidence
        self.fail_source = fail_source
        self.source_timeouts: list[int] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._evidence = evidence_execute_for(
            {
                trace: [({SIMULATION_MARK_KEY: call}, None)]
                for trace, call in calls_of.items()
            }
        )

    def _source_rows(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        low, high = params.get("sv_from"), params.get("sv_to")
        rows: list[dict[str, Any]] = []
        if PROJECT_ID not in params["sv_projects"]:
            return rows
        for value in params["sv_values"]:
            ranked: list[tuple[int, str]] = []
            for trace_id, times in self.span_times.get(value, {}).items():
                inside = [
                    to_ns(moment)
                    for moment in times
                    if (low is None or to_ns(moment) >= low)
                    and (high is None or to_ns(moment) <= high)
                ]
                if inside:
                    ranked.append((max(inside), trace_id))
            ranked.sort(key=lambda item: (-item[0], item[1]))
            rows.extend(
                {
                    "sv_value": value,
                    "sv_project_id": PROJECT_ID,
                    "sv_trace_id": trace_id,
                    "sv_last": last,
                }
                for last, trace_id in ranked[: params["sv_limit"]]
            )
        return rows

    def __call__(
        self,
        statement: str,
        params: dict[str, Any],
        settings: dict[str, Any],
        timeout_ms: int,
    ) -> list[dict[str, Any]]:
        self.calls.append((statement, dict(params)))
        if "sv_values" in params:
            self.source_timeouts.append(timeout_ms)
            if self.fail_source is not None:
                failure = self.fail_source(len(self.source_timeouts), params)
                if failure is not None:
                    raise failure
            return self._source_rows(params)
        if self.fail_evidence and PROVENANCE_TABLE not in statement:
            raise TrajectDbUnavailableError("busy", status=503)
        return self._evidence(statement, params, settings, timeout_ms)


def _standard_store(
    *, fail_evidence: bool = False, kept_at: datetime | None = None
) -> _FakeTraceStore:
    """The three URLs, held inside the window of ``_dashboard_config``; the kept
    one at ``kept_at`` where given."""
    inside = datetime(2026, 4, 1, 12, tzinfo=UTC)
    return _FakeTraceStore(
        {
            RECORDING_URL_WITHHELD: {WITHHELD_TRACE: [inside]},
            GENERIC_URL_WITHHELD: {WITHHELD_TRACE: [inside]},
            RECORDING_URL_KEPT: {KEPT_TRACE: [kept_at or inside]},
        },
        {WITHHELD_TRACE: WITHHELD_CALL_ID, KEPT_TRACE: KEPT_CALL_ID},
        fail_evidence=fail_evidence,
    )


class _Builder(DashboardQueryBuilder):
    """The builder of the dashboard views. It takes no executor, so
    ``trace_execute`` stands in for the evidence read's own during one call."""

    def format_results(self, *args: Any, trace_execute: Any, **kwargs: Any) -> Any:
        with patch.object(simulation_recordings, "evidence_execute", trace_execute):
            return super().format_results(*args, **kwargs)

    def gate_breakdown_results(
        self, *args: Any, trace_execute: Any = None, **kwargs: Any
    ) -> Any:
        if trace_execute is None:
            return super().gate_breakdown_results(*args, **kwargs)
        with patch.object(simulation_recordings, "evidence_execute", trace_execute):
            return super().gate_breakdown_results(*args, **kwargs)


# ---------------------------------------------------------------------------
# Surface 1: Attribute-detail exact snapshot
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_exact_attribute_detail_gates_string_urls_by_source_trace(live):
    field = _attribute("recording_url")
    live.trace(
        *[field(RECORDING_URL_WITHHELD)] * 5,
        *[field(GENERIC_URL_WITHHELD)] * 3,
        call=live.call("traces"),
    )
    live.trace(*[field(RECORDING_URL_KEPT)] * 2, call=live.call("full"))
    live.trace(*[field("plain-label")] * 2)
    executor = _Recorded()

    payload = read_exact_attribute_detail(
        project_id=live.id,
        attribute_key="recording_url",
        organization=live.organization,
        trace_execute=executor,
    )

    served_values = [item["value"] for item in payload["top_values"]]
    assert served_values == [RECORDING_URL_KEPT, "plain-label"]
    assert RECORDING_URL_WITHHELD not in json.dumps(payload)
    assert GENERIC_URL_WITHHELD not in json.dumps(payload)
    assert payload["count"] == 12
    assert payload["query_complete"] is True
    assert payload["query_status"] == "complete"
    assert exact_payload_is_complete(payload) is True
    assert executor.reads()


@pytest.mark.django_db
def test_exact_attribute_detail_gates_attributes_extra_json_urls(live):
    field = _attribute("media_payload")
    live.trace(
        *[field({"audio": RECORDING_URL_WITHHELD})] * 3, call=live.call("traces")
    )
    live.trace(*[field([RECORDING_URL_KEPT])] * 2, call=live.call("full"))
    executor = _Recorded()

    payload = read_exact_attribute_detail(
        project_id=live.id,
        attribute_key="media_payload",
        organization=live.organization,
        trace_execute=executor,
    )

    assert RECORDING_URL_WITHHELD not in json.dumps(payload)
    assert [item["value"] for item in payload["top_values"]] == [[RECORDING_URL_KEPT]]
    assert payload["query_complete"] is True
    assert any("JSONExtractRaw" in sql for sql in executor.sources())


@pytest.mark.django_db
def test_exact_attribute_detail_withholds_resource_only_marked_trace(live):
    # The organization has no simulation run, and the span that holds the value
    # names nothing, while a sibling span of the same trace carries a mark in its
    # resource attributes only.
    field = _attribute("audio_ref")
    live.trace(
        *[field(RECORDING_URL_WITHHELD)] * 4,
        resources={RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE},
    )
    live.trace(field(RECORDING_URL_KEPT))

    payload = read_exact_attribute_detail(
        project_id=live.id,
        attribute_key="audio_ref",
        organization=live.organization,
    )

    # Keep twin: the same organization, a trace without the mark.
    assert [item["value"] for item in payload["top_values"]] == [RECORDING_URL_KEPT]
    assert RECORDING_URL_WITHHELD not in json.dumps(payload)
    assert payload["query_complete"] is True


@pytest.mark.django_db
def test_exact_attribute_detail_evidence_read_error_drops_urls_and_degrades(live):
    # An evidence read that fails drops the URL values and marks the detail
    # degraded, so the worker does not publish it as a complete snapshot and the
    # refresh is retried.
    field = _attribute("recording_url")
    live.trace(*[field(RECORDING_URL_KEPT)] * 2, call=live.call("full"))
    live.trace(*[field("safe-plain")] * 2)

    payload = read_exact_attribute_detail(
        project_id=live.id,
        attribute_key="recording_url",
        organization=live.organization,
        trace_execute=_Recorded(fail=True),
    )

    assert [item["value"] for item in payload["top_values"]] == ["safe-plain"]
    assert "://" not in json.dumps(payload["top_values"])
    assert payload["count"] == 4
    assert payload["unique_values"] == 2
    assert payload["query_complete"] is False
    assert payload["query_status"] == "degraded"
    assert payload["query_error_code"] == "query_failed"
    assert exact_payload_is_complete(payload) is False


@pytest.mark.unit
def test_decide_url_values_flags_errored_only_for_failed_lookups():
    def failing_execute(*_args, **_kwargs):
        raise RuntimeError("store timeout")

    asked = {
        "project_ids": [PROJECT_ID],
        "value_sql": ATTRIBUTE_SQL,
        "held_sql": HELD_SQL,
        "attribute_key": "recording_url",
    }
    failed = decide_url_values(
        [RECORDING_URL_KEPT], trace_execute=failing_execute, **asked
    )
    assert failed.served == frozenset()
    assert failed.omitted == frozenset({RECORDING_URL_KEPT})
    assert failed.errored is True

    no_source = decide_url_values(
        ["https://docs.example.test/no-source"],
        trace_execute=_standard_store(),
        **asked,
    )
    assert no_source.served == frozenset()
    assert no_source.omitted == frozenset({"https://docs.example.test/no-source"})
    assert no_source.errored is False


@pytest.mark.django_db
def test_exact_attribute_detail_drops_url_without_source_trace(live, monkeypatch):
    # A URL value whose source trace is not found (it left the store after the
    # values were counted) is dropped; the snapshot stays publishable.
    orphan_url = "https://docs.example.test/no-source"
    field = _attribute("recording_url")
    live.trace(field(RECORDING_URL_KEPT), call=live.call("full"))
    live.trace(field("safe-plain"))
    orphan = live.trace(*[field(orphan_url)] * 3)
    executor = _Recorded()

    def without_the_orphan(sql, params, settings, timeout_ms):
        rows = executor(sql, params, settings, timeout_ms)
        return [row for row in rows if row.get("sv_trace_id") != orphan[0]["trace_id"]]

    payload = read_exact_attribute_detail(
        project_id=live.id,
        attribute_key="recording_url",
        organization=live.organization,
        trace_execute=without_the_orphan,
    )

    assert [item["value"] for item in payload["top_values"]] == [
        RECORDING_URL_KEPT,
        "safe-plain",
    ]
    assert orphan_url not in json.dumps(payload)
    assert payload["query_complete"] is True
    assert exact_payload_is_complete(payload) is True


@pytest.mark.unit
def test_attribute_detail_worker_passes_organization_to_reader(monkeypatch):
    from accounts.models import Workspace
    from tracer.tasks import exact_aggregation
    from tracer.utils import workspace_scope

    org = SimpleNamespace(id=ORG_ID)
    ws = SimpleNamespace(id=WORKSPACE_ID, organization=org)
    captured: dict[str, Any] = {}

    def fake_read(**kwargs):
        captured.update(kwargs)
        return {"query_complete": True, "query_status": "complete"}

    ws_qs = MagicMock()
    ws_qs.get.return_value = ws
    proj_qs = MagicMock()
    proj_qs.filter.return_value.exists.return_value = True

    monkeypatch.setattr(Workspace.objects, "select_related", lambda *_a, **_kw: ws_qs)
    monkeypatch.setattr(
        workspace_scope, "project_queryset_for_stored_workspace", lambda _ws: proj_qs
    )
    monkeypatch.setattr(
        "tracer.services.trajectdb.exact_attribute_detail.read_exact_attribute_detail",
        fake_read,
    )

    exact_aggregation._attribute_detail_payload(
        {
            "organization_id": ORG_ID,
            "workspace_id": WORKSPACE_ID,
            "project_id": PROJECT_ID,
            "attribute_key": "recording_url",
            "horizon_days": 30,
        }
    )

    assert captured["organization"] is org
    assert captured["project_id"] == PROJECT_ID
    assert captured["attribute_key"] == "recording_url"


# ---------------------------------------------------------------------------
# Surface 2: System-metric filter values
# ---------------------------------------------------------------------------

SYSTEM_FIELDS: dict[str, Callable[[str], dict[str, Any]]] = {
    "name": lambda value: {"name": value},
    "model": lambda value: {"model": value},
    "tag": lambda value: {"tags": [value]},
    "ended_reason": lambda value: {
        "observation_type": "conversation",
        "span_attributes": {"ended_reason": value},
    },
}


@pytest.mark.django_db
@pytest.mark.parametrize("metric_name", list(SYSTEM_FIELDS))
def test_system_filter_values_gate_urls_across_metrics(live, metric_name):
    live.standard(SYSTEM_FIELDS[metric_name], "plain-value")
    executor = _Recorded()

    read = read_span_system_filter_values(
        None,
        project_ids=[live.id],
        metric_name=metric_name,
        organization=live.organization,
        trace_execute=executor,
    )

    assert read.query_complete is True
    assert read.values == (RECORDING_URL_KEPT, "plain-value")
    assert executor.reads()
    if metric_name == "tag":
        # A span has several tags; each is looked up on its own.
        assert all("arrayJoin(tags)" in sql for sql in executor.sources())


@pytest.mark.django_db
def test_system_filter_values_drop_unverified_urls_on_evidence_error(live):
    live.standard(SYSTEM_FIELDS["name"], "plain-value")

    read = read_span_system_filter_values(
        None,
        project_ids=[live.id],
        metric_name="name",
        organization=live.organization,
        trace_execute=_Recorded(fail=True),
    )

    assert read.query_complete is True
    assert read.query_error_code is None
    assert read.values == ("plain-value",)


def _walk_values(live: _Live, metric_name: str, **options: Any) -> list[str]:
    """Every value the cursor pages of a picker show. The pages go through the
    window slice by slice, so one can be empty and still say there is more. Each
    is complete, and no cursor names a URL that may not be shown."""
    shown: list[str] = []
    place: dict[str, Any] = {}
    window_end = datetime.now(UTC)
    for _ in range(50):
        page = read_span_system_filter_value_cursor_page(
            None,
            project_ids=[live.id],
            metric_name=metric_name,
            page_size=2,
            window_start=live.window[0],
            window_end=window_end,
            organization=live.organization,
            **options,
            **place,
        )
        assert page.complete is True
        assert page.metadata()["query_complete"] is True
        assert len(page.values) <= 2
        assert page.next_value_after is None or page.next_value_after in page.values
        shown.extend(page.values)
        if not page.has_more:
            return shown
        place = {
            "segment_end": page.next_segment_end,
            "segment_start": page.next_segment_start,
            "value_after": page.next_value_after,
            "seen_value_digests": page.seen_value_digests,
        }
    raise AssertionError("the cursor never reached the end of the window")


SAVED_ONLY_TAG_URL = "https://github.com/acme/app/issues/42"


@pytest.mark.django_db
def test_tag_filter_values_drop_saved_only_url_tag_and_keep_page(live):
    # The picker lists a URL tag saved in the UI that no span carries. It has no
    # span source, so it is dropped, and every other tag (including a verified
    # URL tag) is still served.
    live.trace({"tags": [RECORDING_URL_KEPT]}, call=live.call("full"))
    edited, _link = live.trace({"tags": []})
    get_trajectdb_client().insert_rows(
        "saved_tags",
        [
            {
                "project_id": live.id,
                "entity_type": "span",
                "entity_id": edited["id"],
                "tags": json.dumps(["prod", SAVED_ONLY_TAG_URL]),
                "organization_id": str(live.organization.id),
                "version": time.time_ns(),
            }
        ],
    )

    read = read_span_system_filter_values(
        None,
        project_ids=[live.id],
        metric_name="tag",
        organization=live.organization,
    )

    assert read.query_complete is True
    assert read.query_error_code is None
    assert read.values == (RECORDING_URL_KEPT, "prod")

    assert sorted(_walk_values(live, "tag")) == [RECORDING_URL_KEPT, "prod"]


@pytest.mark.django_db
def test_system_filter_value_cursor_page_gates_urls_and_keeps_cursor_clean(live):
    live.standard(SYSTEM_FIELDS["model"], "alpha", "zeta")

    assert _walk_values(live, "model") == ["alpha", RECORDING_URL_KEPT, "zeta"]
    assert _walk_values(live, "model", trace_execute=_Recorded(fail=True)) == [
        "alpha",
        "zeta",
    ]


@pytest.mark.django_db
def test_end_user_filter_value_cursor_page_gates_urls_and_drops_unverified(live):
    ids: dict[str, str] = {}

    def of_user(name: str) -> dict[str, Any]:
        ids[name] = str(uuid.uuid4())
        return {"end_user_id": ids[name]}

    live.standard(of_user, "alice", "zoe")
    write_dimensions(
        [
            CuratedEndUser(
                project_id=live.project.id,
                organization_id=live.organization.id,
                end_user_id=end_user,
                user_id=name,
            )
            for name, end_user in ids.items()
        ]
    )
    asked = {
        "project_ids": [live.id],
        "source_column": "user_id",
        "page_size": 2,
        "organization": live.organization,
    }

    page = read_end_user_filter_value_cursor_page(None, **asked)

    assert page.complete is True
    assert page.values == ("alice", RECORDING_URL_KEPT)
    assert page.next_value_after == RECORDING_URL_KEPT
    assert page.has_more is True

    failed_page = read_end_user_filter_value_cursor_page(
        None, trace_execute=_Recorded(fail=True), **asked
    )
    assert failed_page.complete is True
    assert failed_page.values == ("alice", "zoe")


@pytest.mark.django_db
def test_session_message_filter_values_gate_urls_and_drop_unverified(live):
    live.standard(
        lambda text: {"input": text, "trace_session_id": str(uuid.uuid4())}, "hello"
    )
    # Each message is the root's of a trace of its own.
    live.trace(
        {"input": GENERIC_URL_WITHHELD, "trace_session_id": str(uuid.uuid4())},
        call=live.call("traces"),
    )
    asked = {
        "project_id": live.id,
        "message_position": "first",
        "organization": live.organization,
    }

    read = read_session_message_filter_values(None, **asked)

    assert read.query_complete is True
    assert read.values == ("hello", RECORDING_URL_KEPT)

    failed = read_session_message_filter_values(
        None, trace_execute=_Recorded(fail=True), **asked
    )
    assert failed.query_complete is True
    assert failed.query_error_code is None
    assert failed.values == ("hello",)


def _system_values_response(client: Any, live: _Live, metric_name: str) -> Any:
    return client.get(
        "/tracer/dashboard/filter_values/",
        {
            "project_ids": live.id,
            "metric_type": "system_metric",
            "metric_name": metric_name,
            "source": "traces",
        },
    )


@pytest.mark.django_db
def test_dashboard_filter_values_http_passes_org_and_returns_503_without_verdict(
    auth_client, live, monkeypatch
):
    captured: dict[str, Any] = {}

    def without_verdict(*_args, **kwargs):
        captured.update(kwargs)
        now = datetime.now(UTC)
        return FilterValueRead(
            (), False, "recording_gate_unavailable", now - timedelta(days=7), now
        )

    monkeypatch.setattr(
        "tracer.views.dashboard.read_span_system_filter_values", without_verdict
    )

    response = _system_values_response(auth_client, live, "name")

    assert captured["organization"].id == live.organization.id
    assert response.status_code == 503


@pytest.mark.django_db
def test_dashboard_session_options_drop_withheld_session_and_keep_kept_one(
    auth_client, live
):
    from tracer.models.trace_session import TraceSessionOverlay

    names = {
        RECORDING_URL_WITHHELD: ("Call Session", "traces"),
        RECORDING_URL_KEPT: ("Kept Session", "full"),
    }
    sessions = {url: str(uuid.uuid4()) for url in names}
    for url, (display_name, level) in names.items():
        live.trace({"trace_session_id": sessions[url]}, call=live.call(level))
        TraceSessionOverlay.objects.create(
            project_id=live.project.id,
            trace_session_id=sessions[url],
            display_name=display_name,
        )
    write_dimensions(
        None,
        [
            CuratedSession(
                project_id=live.project.id,
                trace_session_id=session,
                external_session_id=url,
            )
            for url, session in sessions.items()
        ],
    )

    response = _system_values_response(auth_client, live, "session")

    assert response.status_code == 200, response.content
    assert RECORDING_URL_WITHHELD not in response.content.decode()
    assert response.json()["result"]["values"] == [
        {
            "value": sessions[RECORDING_URL_KEPT],
            "label": "Kept Session",
            "description": RECORDING_URL_KEPT,
        }
    ]


@pytest.mark.unit
def test_ai_filter_passes_organization_to_system_filter_value_reader(monkeypatch):
    from model_hub.views import ai_filter
    from tracer.services.trajectdb import filter_value_reads

    org = SimpleNamespace(id=ORG_ID)
    captured: dict[str, Any] = {}

    def fake_read(_analytics, **kwargs):
        captured.update(kwargs)
        now = datetime(2026, 4, 2, tzinfo=UTC)
        return FilterValueRead(("gpt-4o",), True, None, now - timedelta(days=7), now)

    monkeypatch.setattr(filter_value_reads, "read_span_system_filter_values", fake_read)

    values = ai_filter._fetch_trace_field_values(
        [PROJECT_ID],
        "model",
        "system_metric",
        search_query="gpt",
        organization=org,
    )

    assert values == ["gpt-4o"]
    assert captured["organization"] is org


# ---------------------------------------------------------------------------
# Surface 3: Dashboard breakdowns (spans & eval metrics)
# ---------------------------------------------------------------------------


def _dashboard_config(
    *,
    metric: dict[str, Any],
    breakdowns: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "project_ids": [PROJECT_ID],
        "organization_id": ORG_ID,
        "workspace_id": WORKSPACE_ID,
        "granularity": "day",
        "time_range": {
            "preset": "custom",
            "custom_start": "2026-04-01T00:00:00Z",
            "custom_end": "2026-04-02T00:00:00Z",
        },
        "metrics": [metric],
        "filters": [],
        "breakdowns": breakdowns,
    }


@pytest.mark.unit
def test_dashboard_spans_breakdown_gates_custom_string_attribute_urls(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    metric = {
        "id": "m_spans",
        "name": "trace_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    builder = _Builder(
        _dashboard_config(
            metric=metric,
            breakdowns=[
                {
                    "type": "custom_attribute",
                    "name": "recording_url",
                    "attribute_type": "string",
                }
            ],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    rows = [
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_WITHHELD, "value": 5},
        {"time_bucket": bucket, "breakdown_value": GENERIC_URL_WITHHELD, "value": 4},
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_KEPT, "value": 3},
        {"time_bucket": bucket, "breakdown_value": "plain-bucket", "value": 2},
    ]

    formatted = builder.format_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    series_names = [s["name"] for s in formatted["metrics"][0]["series"]]
    assert RECORDING_URL_WITHHELD not in series_names
    assert GENERIC_URL_WITHHELD not in series_names
    assert series_names == [RECORDING_URL_KEPT, "plain-bucket"]
    assert formatted["metrics"][0]["query_complete"] is True
    assert formatted["metrics"][0]["query_status"] == "complete"


@pytest.mark.unit
def test_dashboard_eval_metric_breakdown_gates_custom_attr_urls_with_widening(
    monkeypatch,
):
    _stub_recording_visibility(monkeypatch)
    # Eval created in [2026-04-01, 2026-04-02] may join an older root span:
    # Pass 1 (bounded) returns empty for RECORDING_URL_KEPT; Pass 2 (widened)
    # finds the older keeping trace.
    store = _standard_store(kept_at=datetime(2026, 3, 1, tzinfo=UTC))
    metric = {
        "id": "m_eval",
        "name": "tone_eval",
        "type": "eval_metric",
        "aggregation": "avg",
    }
    builder = _Builder(
        _dashboard_config(
            metric=metric,
            breakdowns=[{"type": "custom_attribute", "name": "recording_url"}],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    rows = [
        {
            "time_bucket": bucket,
            "breakdown_value": RECORDING_URL_WITHHELD,
            "value": 0.9,
        },
        {"time_bucket": bucket, "breakdown_value": GENERIC_URL_WITHHELD, "value": 0.8},
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_KEPT, "value": 0.7},
    ]

    formatted = builder.format_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    series_names = [s["name"] for s in formatted["metrics"][0]["series"]]
    assert RECORDING_URL_WITHHELD not in series_names
    assert GENERIC_URL_WITHHELD not in series_names
    assert series_names == [RECORDING_URL_KEPT]
    assert formatted["metrics"][0]["query_complete"] is True
    source_calls = [params for _sql, params in store.calls if "sv_values" in params]
    assert any("sv_from" in params for params in source_calls)
    assert any(
        "sv_from" not in params and RECORDING_URL_KEPT in params["sv_values"]
        for params in source_calls
    )


@pytest.mark.unit
def test_dashboard_multi_breakdown_gates_custom_attribute_segments_and_drops_ambiguous(
    monkeypatch,
):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    metric = {
        "id": "m_multi",
        "name": "trace_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    builder = _Builder(
        _dashboard_config(
            metric=metric,
            breakdowns=[
                {"type": "system_metric", "name": "model"},
                {
                    "type": "custom_attribute",
                    "name": "recording_url",
                    "attribute_type": "string",
                },
            ],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    rows = [
        {
            "time_bucket": bucket,
            "breakdown_value": f"gpt-4o / {RECORDING_URL_WITHHELD}",
            "value": 5,
        },
        {
            "time_bucket": bucket,
            "breakdown_value": f"gpt-4o / {RECORDING_URL_KEPT}",
            "value": 3,
        },
    ]

    formatted = builder.format_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )
    assert [s["name"] for s in formatted["metrics"][0]["series"]] == [
        f"gpt-4o / {RECORDING_URL_KEPT}"
    ]
    assert formatted["metrics"][0]["query_complete"] is True

    # An ambiguous " / " separator alongside a URL drops only that row; the
    # other rows still render and the metric stays complete.
    ambiguous_rows = [
        {
            "time_bucket": bucket,
            "breakdown_value": f"gpt-4o / extra / {RECORDING_URL_KEPT}",
            "value": 1,
        },
        {
            "time_bucket": bucket,
            "breakdown_value": "gpt-4o / plain-bucket",
            "value": 2,
        },
    ]
    ambiguous = builder.format_results(
        [(metric_info, ambiguous_rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )
    assert "://" not in json.dumps(ambiguous["metrics"][0]["series"])
    assert [s["name"] for s in ambiguous["metrics"][0]["series"]] == [
        "gpt-4o / plain-bucket"
    ]
    assert ambiguous["metrics"][0]["query_complete"] is True
    assert ambiguous["metrics"][0]["query_status"] == "complete"


@pytest.mark.unit
def test_dashboard_annotation_label_breakdown_with_url_text_still_renders(
    monkeypatch,
):
    # A text-annotation metric grouped by its own label: one annotation text
    # holds a link. Annotation slots have no span source, so that row is
    # dropped; the metric keeps its completeness instead of a 400.
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    metric = {
        "id": "m_ann",
        "name": "trace_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    builder = _Builder(
        _dashboard_config(
            metric=metric,
            breakdowns=[{"type": "annotation", "name": "reviewer_note"}],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        "id": "m_ann",
        "name": "reviewer_note",
        "type": "annotation_metric",
        "aggregation": "count",
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    url_text = "hallucinated source https://docs.example.test/x"
    plain_row = {"time_bucket": bucket, "breakdown_value": "looks right", "value": 4}
    rows = [
        {"time_bucket": bucket, "breakdown_value": url_text, "value": 1},
        plain_row,
    ]

    [(gated_info, gated_rows)] = builder.gate_breakdown_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )

    assert gated_rows == [plain_row]
    assert gated_info["query_complete"] is True
    assert gated_info["query_status"] == "complete"
    assert "query_error_code" not in gated_info
    assert not [params for _sql, params in store.calls if "sv_values" in params]


@pytest.mark.unit
@pytest.mark.parametrize(
    "metric",
    [
        {
            "id": "m_spans",
            "name": "trace_count",
            "type": "system_metric",
            "aggregation": "count",
        },
        {
            "id": "m_eval",
            "name": "tone_eval",
            "type": "eval_metric",
            "aggregation": "avg",
        },
    ],
)
def test_dashboard_breakdown_evidence_failure_drops_url_rows_only(monkeypatch, metric):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store(fail_evidence=True)
    builder = _Builder(
        _dashboard_config(
            metric=metric,
            breakdowns=[{"type": "custom_attribute", "name": "recording_url"}],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    rows = [
        {"time_bucket": bucket, "breakdown_value": RECORDING_URL_KEPT, "value": 3},
        {"time_bucket": bucket, "breakdown_value": "plain-bucket", "value": 1},
    ]

    formatted = builder.format_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )
    result_metric = formatted["metrics"][0]
    assert [s["name"] for s in result_metric["series"]] == ["plain-bucket"]
    assert "://" not in json.dumps(result_metric["series"])
    assert result_metric["query_complete"] is True
    assert result_metric["query_status"] == "complete"
    assert result_metric.get("query_error_code") is None

    # The snapshot worker marks the metric degraded on the same failure, so
    # the exact snapshot is not published and the refresh is retried.
    [(worker_info, worker_rows)] = builder.gate_breakdown_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=_standard_store(fail_evidence=True),
        degrade_on_lookup_error=True,
    )
    assert [row["breakdown_value"] for row in worker_rows] == ["plain-bucket"]
    assert worker_info["query_complete"] is False
    assert worker_info["query_status"] == "degraded"
    assert worker_info["query_error_code"] == "query_failed"
    assert metric_info["query_complete"] is True


@pytest.mark.unit
def test_dashboard_breakdown_no_source_trace_stays_complete_in_worker(monkeypatch):
    # A URL label with no source trace is dropped, and the metric stays
    # complete even when the snapshot worker degrades on lookup errors.
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    metric = {
        "id": "m_spans",
        "name": "trace_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    builder = _Builder(
        _dashboard_config(
            metric=metric,
            breakdowns=[{"type": "custom_attribute", "name": "recording_url"}],
        )
    )
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    plain_row = {"time_bucket": bucket, "breakdown_value": "plain-bucket", "value": 1}
    rows = [
        {
            "time_bucket": bucket,
            "breakdown_value": "https://docs.example.test/no-source",
            "value": 3,
        },
        plain_row,
    ]

    [(gated_info, gated_rows)] = builder.gate_breakdown_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
        degrade_on_lookup_error=True,
    )

    assert gated_rows == [plain_row]
    assert gated_info["query_complete"] is True
    assert gated_info["query_status"] == "complete"
    assert "query_error_code" not in gated_info


@pytest.mark.django_db
def test_dashboard_widget_execute_gates_breakdowns_before_completeness(
    live, monkeypatch
):
    from tracer.views.dashboard import DashboardExactReadError, DashboardWidgetViewSet

    field = _attribute("recording_url")
    live.trace(*[field(RECORDING_URL_WITHHELD)] * 5, call=live.call("traces"))
    live.trace(*[field(RECORDING_URL_KEPT)] * 3, call=live.call("full"))
    query_config = {
        "project_ids": [live.id],
        "granularity": "day",
        "time_range": {
            "custom_start": live.window[0].isoformat(),
            "custom_end": live.window[1].isoformat(),
        },
        "metrics": [
            {
                "id": "span_count",
                "name": "span_count",
                "type": "system_metric",
                "aggregation": "count",
                "source": "traces",
            }
        ],
        # The child that links the call holds no value of its own.
        "filters": [],
        "breakdowns": [
            {
                "type": "custom_attribute",
                "name": "recording_url",
                "attribute_type": "string",
            }
        ],
    }

    def run() -> Any:
        return DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            live.workspace,
            _exact_worker=True,
            cache_identity_override={
                "workspace_id": str(live.workspace.id),
                "query_config": query_config,
            },
        )

    executor = _Recorded()
    monkeypatch.setattr(simulation_recordings, "evidence_execute", executor)
    response = run()

    assert response.status_code == 200
    assert RECORDING_URL_WITHHELD not in json.dumps(response.data, default=str)
    series_names = [s["name"] for s in response.data["result"]["metrics"][0]["series"]]
    assert RECORDING_URL_KEPT in series_names
    assert not [
        name for name in series_names if "://" in name and name != RECORDING_URL_KEPT
    ]
    # Only one source lookup ran (no second re-gate inside format_results).
    assert len(executor.sources()) == 1

    # In the snapshot worker an evidence failure fails the refresh instead of
    # publishing a snapshot with the unverified URL rows missing, so the
    # failed-state retry applies.
    executor.fail = True
    with pytest.raises(DashboardExactReadError) as failed:
        run()
    assert failed.value.error_code == "query_failed"


# ---------------------------------------------------------------------------
# URL source lookup walked in newest-first window slices
# ---------------------------------------------------------------------------

SLICE_END = datetime(2026, 4, 8, tzinfo=UTC)
SLICE_START = SLICE_END - timedelta(days=7)
DAY_NS = 24 * 60 * 60 * 1_000_000_000
URL_A = "https://app.example.test/a"
URL_B = "https://app.example.test/b"
URL_C = "https://app.example.test/c"
URL_D = "https://app.example.test/d"

# value -> trace id -> (keeps its recordings, span start times)
_SliceSpec = dict[str, dict[str, tuple[bool, list[datetime]]]]


def _in_slice(slice_number: int, hour: int = 12, minute: int = 0) -> datetime:
    """A moment inside the ``slice_number``-th newest slice of the 7D window."""
    return SLICE_END - timedelta(days=slice_number, hours=-hour, minutes=-minute)


def _held(
    prefix: str, slice_number: int, count: int, *, start_hour: int = 1
) -> dict[str, tuple[bool, list[datetime]]]:
    return {
        f"{prefix}-{index}": (False, [_in_slice(slice_number, start_hour + index)])
        for index in range(count)
    }


def _sliced_store(
    spec: _SliceSpec,
    *,
    fail_source: Callable[[int, dict[str, Any]], BaseException | None] | None = None,
) -> _FakeTraceStore:
    return _FakeTraceStore(
        {
            value: {trace_id: times for trace_id, (_keeps, times) in traces.items()}
            for value, traces in spec.items()
        },
        {
            trace_id: KEPT_CALL_ID if keeps else WITHHELD_CALL_ID
            for traces in spec.values()
            for trace_id, (keeps, _times) in traces.items()
        },
        fail_source=fail_source,
    )


def _decide_in_window(
    values: list[str],
    store: _FakeTraceStore,
    *,
    slice_window: bool,
    widen_on_miss: bool = False,
    deadline: ReadDeadline | None = None,
    window_start: datetime = SLICE_START,
):
    return decide_url_values(
        values,
        project_ids=[PROJECT_ID],
        value_sql=ATTRIBUTE_SQL,
        held_sql=HELD_SQL,
        attribute_key="http.url",
        window_start=window_start,
        window_end=SLICE_END,
        widen_on_miss=widen_on_miss,
        organization=SimpleNamespace(id=ORG_ID),
        deadline=deadline or ReadDeadline.start(60_000),
        trace_execute=store,
        slice_window=slice_window,
    )


class _JudgedSpy:
    """Records each ``withheld_traces`` call's sources and whether the source
    lookup before it was window-bounded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.store: _FakeTraceStore | None = None
        self.records: list[tuple[bool, dict[str, list[Any]]]] = []
        original = value_recording_gate.withheld_traces

        def spy(sources, **kwargs):
            assert self.store is not None
            last = [p for _sql, p in self.store.calls if "sv_values" in p][-1]
            self.records.append(
                ("sv_from" in last, {v: list(keys) for v, keys in sources.items()})
            )
            return original(sources, **kwargs)

        monkeypatch.setattr(value_recording_gate, "withheld_traces", spy)

    def watch(self, store: _FakeTraceStore) -> None:
        self.store, self.records = store, []

    def joined(self) -> dict[tuple[bool, str], list[Any]]:
        """Each value's judged keys in order, per window / all-time phase."""
        out: dict[tuple[bool, str], list[Any]] = {}
        for bounded, sources in self.records:
            for value, keys in sources.items():
                out.setdefault((bounded, value), []).extend(keys)
        return out


def _source_params(store: _FakeTraceStore) -> list[dict[str, Any]]:
    return [params for _sql, params in store.calls if "sv_values" in params]


def _over_read_cap(_number: int, params: dict[str, Any]) -> BaseException | None:
    """A fake read cap: any bounded lookup wider than 24 h reads too much."""
    low, high = params.get("sv_from"), params.get("sv_to")
    if low is not None and high is not None and high - low > DAY_NS:
        return _memory_overrun()
    return None


def _is_whole_window(params: dict[str, Any], start: datetime = SLICE_START) -> bool:
    return params.get("sv_from") == to_ns(start) and params.get("sv_to") == (
        to_ns(SLICE_END)
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("start", "end", "count"),
    [
        (SLICE_START, SLICE_END, 7),
        (SLICE_END - timedelta(days=30), SLICE_END, 30),
        (SLICE_END - timedelta(days=31), SLICE_END, 31),
        (SLICE_END - timedelta(days=365), SLICE_END, 365),
        (SLICE_END - timedelta(hours=6), SLICE_END, 1),
        (SLICE_END - timedelta(hours=24), SLICE_END, 1),
        (
            SLICE_START + timedelta(minutes=5),
            SLICE_END + timedelta(minutes=5),
            7,
        ),
    ],
    ids=["7d", "30d", "31d", "12m", "6h", "exact-24h", "ends-00-05"],
)
def test_url_window_slices_cover_window_newest_first(start, end, count):
    slices = _window_slices(start, end)

    assert len(slices) == count
    assert slices[0][1] == end
    assert slices[-1][0] == start
    # Every slice, the oldest included, is at most 24 h at any window length.
    for low, high in slices:
        assert low <= high
        assert high - low <= timedelta(hours=24)
    # Newest first, disjoint and gap-free under inclusive µs bounds.
    for (newer_low, _), (_, older_high) in zip(slices, slices[1:], strict=False):
        assert newer_low - older_high == timedelta(microseconds=1)
    if end - start <= timedelta(hours=24):
        assert slices == [(start, end)]


@pytest.mark.unit
def test_decide_url_values_slices_decide_newest_first(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _sliced_store(
        {
            URL_A: {"a-keep": (True, [_in_slice(1)])},
            URL_B: {
                "b-held": (False, [_in_slice(1)]),
                "b-keep": (True, [_in_slice(4)]),
            },
            URL_C: _held("c-held", 6, 3),
        },
        fail_source=_over_read_cap,
    )
    spy = _JudgedSpy(monkeypatch)
    spy.watch(store)

    verdicts = _decide_in_window([URL_A, URL_B, URL_C], store, slice_window=True)

    assert verdicts.served == {URL_A, URL_B}
    assert verdicts.withheld == {URL_C}
    assert verdicts.omitted == frozenset()
    assert verdicts.errored is False
    # The whole window is tried once, overruns the read cap, then is walked.
    whole, *source_calls = _source_params(store)
    assert _is_whole_window(whole)
    assert [set(p["sv_values"]) for p in source_calls] == (
        [{URL_A, URL_B, URL_C}] + [{URL_B, URL_C}] * 3 + [{URL_C}] * 3
    )
    assert [(p["sv_from"], p["sv_to"]) for p in source_calls] == [
        (to_ns(low), to_ns(high))
        for low, high in _window_slices(SLICE_START, SLICE_END)
    ]
    assert not any(_is_whole_window(p) for p in source_calls)
    for keys in spy.joined().values():
        assert len(keys) == len(set(keys))


_MATCH_CASES: dict[str, _SliceSpec] = {
    "full-withheld-then-older-keep": {
        URL_A: {
            **_held("a1", 1, 6),
            **_held("a2", 2, 5),
            **_held("a3", 3, 5),
            "a-keep": (True, [_in_slice(4)]),
        }
    },
    "trace-in-two-slices-ranks-low": {
        URL_A: {
            **_held("a1", 1, 9, start_hour=2),
            "a-twice": (False, [_in_slice(1, 1), _in_slice(3, 23)]),
            **_held("a2", 2, 3),
            **_held("a3", 3, 5),
        }
    },
    "more-than-limit-in-one-slice": {
        URL_A: {**_held("a2", 2, 20), "a-keep": (True, [_in_slice(3)])},
        URL_B: {**_held("b2", 2, 20), "b-keep": (True, [_in_slice(2, 10, 30)])},
    },
    "fewer-than-limit-withheld": {
        URL_A: {
            "a-2": (False, [_in_slice(2)]),
            "a-5": (False, [_in_slice(5)]),
            "a-7": (False, [_in_slice(7)]),
            "a-before": (True, [SLICE_START - timedelta(days=2)]),
        }
    },
    "keep-only-in-newest-slice": {URL_A: {"a-keep": (True, [_in_slice(1)])}},
    "no-trace-in-window": {
        URL_A: {"a-old": (True, [SLICE_START - timedelta(hours=1)])},
        URL_B: {},
    },
}


@pytest.mark.unit
@pytest.mark.parametrize("widen_on_miss", [False, True])
@pytest.mark.parametrize("case", sorted(_MATCH_CASES))
def test_decide_url_values_slices_match_whole_window(monkeypatch, case, widen_on_miss):
    # Each trace reads one evidence row, so every page stays far below
    # EVIDENCE_PAGE_ROWS and the page budget sets nothing aside.
    _stub_recording_visibility(monkeypatch)
    spec = _MATCH_CASES[case]
    values = sorted(spec)
    spy = _JudgedSpy(monkeypatch)

    whole_store = _sliced_store(spec)
    spy.watch(whole_store)
    whole = _decide_in_window(
        values, whole_store, slice_window=False, widen_on_miss=widen_on_miss
    )
    whole_keys = spy.joined()

    # The whole-window lookup overruns the read cap, so the window is walked.
    sliced_store = _sliced_store(spec, fail_source=_over_read_cap)
    spy.watch(sliced_store)
    sliced = _decide_in_window(
        values, sliced_store, slice_window=True, widen_on_miss=widen_on_miss
    )

    assert (sliced.served, sliced.withheld, sliced.omitted, sliced.errored) == (
        whole.served,
        whole.withheld,
        whole.omitted,
        whole.errored,
    )
    assert spy.joined() == whole_keys
    assert len(_source_params(whole_store)) <= 2
    tried, *walked = [p for p in _source_params(sliced_store) if "sv_from" in p]
    assert _is_whole_window(tried)
    assert walked
    assert all(p["sv_to"] - p["sv_from"] <= DAY_NS for p in walked)


@pytest.mark.unit
@pytest.mark.parametrize("widen_on_miss", [False, True])
@pytest.mark.parametrize("days", [7, 365], ids=["7d", "12m"])
@pytest.mark.parametrize(
    "error",
    [
        ReadDeadlineExceeded("read deadline exceeded"),
        TrajectDbTimeoutError("timeout exceeded", code=159),
        TrajectDbRateLimitError("too long", error_class="payload_too_large"),
    ],
    ids=["deadline", "server-timeout", "answer-too-long"],
)
def test_decide_url_values_whole_window_timeout_walks_with_time_left(
    monkeypatch, error, days, widen_on_miss
):
    # A busy project whose whole-window lookup runs out of its time limit: the
    # attempt gets only a share of the deadline, so the walk still has time
    # and the URLs are decided instead of all omitted.
    _stub_recording_visibility(monkeypatch)
    now = [1_000.0]
    monkeypatch.setattr(
        read_deadline, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    def time_out_whole_window(
        number: int, _params: dict[str, Any]
    ) -> BaseException | None:
        if number != 1:
            return None
        now[0] += store.source_timeouts[-1] / 1000
        return error

    store = _sliced_store(
        {
            URL_A: {"a-keep": (True, [_in_slice(1)])},
            URL_B: _held("b", 2, 16),
        },
        fail_source=time_out_whole_window,
    )
    window_start = SLICE_END - timedelta(days=days)

    verdicts = _decide_in_window(
        [URL_A, URL_B],
        store,
        slice_window=True,
        widen_on_miss=widen_on_miss,
        window_start=window_start,
    )

    assert verdicts.served == {URL_A}
    assert verdicts.withheld == {URL_B}
    assert verdicts.omitted == frozenset()
    assert verdicts.errored is False
    whole, *walked = _source_params(store)
    assert _is_whole_window(whole, window_start)
    # Half of the 60 s deadline, the walk's share for a single lookup.
    assert store.source_timeouts[0] <= 30_000
    assert len(walked) == 2
    assert all(p["sv_to"] - p["sv_from"] <= DAY_NS for p in walked)


@pytest.mark.unit
@pytest.mark.parametrize("widen_on_miss", [False, True])
@pytest.mark.parametrize("days", [7, 365], ids=["7d", "12m"])
@pytest.mark.parametrize(
    "error",
    [
        TrajectDbUnavailableError("too many queries", status=503, code=202),
        TrajectDbConnectionError("reset"),
    ],
    ids=["too-many-queries", "connection"],
)
def test_decide_url_values_non_cap_whole_window_error_does_not_slice(
    monkeypatch, error, days, widen_on_miss
):
    # Only a read-cap overrun or a time limit on the whole-window lookup
    # starts the walk; any other error omits every value as errored, with no
    # slice statement.
    _stub_recording_visibility(monkeypatch)
    store = _sliced_store(
        {
            URL_A: {"a-keep": (True, [_in_slice(1)])},
            URL_B: _held("b", 2, 16),
        },
        fail_source=lambda number, _params: error if number == 1 else None,
    )
    window_start = SLICE_END - timedelta(days=days)

    verdicts = _decide_in_window(
        [URL_A, URL_B],
        store,
        slice_window=True,
        widen_on_miss=widen_on_miss,
        window_start=window_start,
    )

    assert verdicts.served == frozenset()
    assert verdicts.withheld == frozenset()
    assert verdicts.omitted == {URL_A, URL_B}
    assert verdicts.errored is True
    [only] = _source_params(store)
    assert _is_whole_window(only, window_start)


@pytest.mark.unit
def test_decide_url_values_slice_failure_keeps_decided(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _sliced_store(
        {
            URL_A: {"a-keep": (True, [_in_slice(1)])},
            URL_B: _held("b", 2, 16),
            URL_C: {"c-keep": (True, [_in_slice(5)])},
            URL_D: {"d-held": (False, [_in_slice(1)])},
        },
        # The whole window (lookup 1) and then the 3rd slice (lookup 4)
        # overrun the read cap.
        fail_source=lambda number, params: (
            _memory_overrun() if number == 4 else _over_read_cap(number, params)
        ),
    )
    deadline = ReadDeadline.start(60_000)

    verdicts = _decide_in_window(
        [URL_A, URL_B, URL_C, URL_D], store, slice_window=True, deadline=deadline
    )

    assert verdicts.served == {URL_A}
    assert verdicts.withheld == {URL_B}
    assert verdicts.omitted == {URL_C, URL_D}
    assert verdicts.errored is True
    whole, *walked = _source_params(store)
    assert _is_whole_window(whole)
    assert len(walked) == 3
    # One walk budget, half of what was left: no statement of the walk gets
    # more time than the one before.
    walk_timeouts = store.source_timeouts[1:]
    assert walk_timeouts == sorted(walk_timeouts, reverse=True)
    assert all(0 < timeout <= 30_000 for timeout in walk_timeouts)


@pytest.mark.unit
@pytest.mark.parametrize("widen_on_miss", [False, True])
def test_decide_url_values_long_window_keeps_day_slices(monkeypatch, widen_on_miss):
    # 12M window: values that never decide early (fewer withheld traces than
    # the limit, or no source at all) walk every slice, and no statement is
    # wider than 24 h, the oldest included.
    _stub_recording_visibility(monkeypatch)
    year_start = SLICE_END - timedelta(days=365)
    spec: _SliceSpec = {
        URL_A: {
            "a-1": (False, [_in_slice(1)]),
            "a-10": (False, [_in_slice(10)]),
            "a-300": (False, [_in_slice(300)]),
        },
        URL_B: {
            "b-2": (False, [_in_slice(2)]),
            "b-keep-200": (True, [_in_slice(200)]),
        },
        URL_C: {},
    }
    values = [URL_A, URL_B, URL_C]

    whole = _decide_in_window(
        values,
        _sliced_store(spec),
        slice_window=False,
        widen_on_miss=widen_on_miss,
        window_start=year_start,
    )
    store = _sliced_store(spec, fail_source=_over_read_cap)
    sliced = _decide_in_window(
        values,
        store,
        slice_window=True,
        widen_on_miss=widen_on_miss,
        window_start=year_start,
    )

    assert sliced.served == {URL_B}
    assert sliced.withheld == {URL_A}
    assert sliced.omitted == {URL_C}
    assert sliced.errored is False
    assert (sliced.served, sliced.withheld, sliced.omitted) == (
        whole.served,
        whole.withheld,
        whole.omitted,
    )
    source_calls = _source_params(store)
    tried, *windowed = [p for p in source_calls if "sv_from" in p]
    assert _is_whole_window(tried, year_start)
    assert len(windowed) == 365
    assert len(source_calls) == 1 + 365 + (1 if widen_on_miss else 0)
    assert all(p["sv_to"] - p["sv_from"] <= DAY_NS for p in windowed)
    assert windowed[0]["sv_to"] == to_ns(SLICE_END)
    assert windowed[-1]["sv_from"] == to_ns(year_start)


@pytest.mark.unit
def test_decide_url_values_walked_window_all_time_overrun_decides_from_window(
    monkeypatch,
):
    # Eval-metric widening on a busy project: the whole window overran and was
    # walked, so the all-time lookup overruns the cap too. Undecided values
    # are decided from the window, as its last pass would, without erroring.
    _stub_recording_visibility(monkeypatch)

    def over_cap_or_all_time(number: int, params: dict[str, Any]):
        if "sv_from" not in params and "sv_to" not in params:
            return _memory_overrun()
        return _over_read_cap(number, params)

    store = _sliced_store(
        {
            URL_A: {"a-keep": (True, [_in_slice(1)])},
            URL_B: {
                "b-held": (False, [_in_slice(3)]),
                "b-old-keep": (True, [SLICE_START - timedelta(days=2)]),
            },
            URL_C: {"c-old-keep": (True, [SLICE_START - timedelta(days=2)])},
        },
        fail_source=over_cap_or_all_time,
    )

    verdicts = _decide_in_window(
        [URL_A, URL_B, URL_C], store, slice_window=True, widen_on_miss=True
    )

    assert verdicts.served == {URL_A}
    assert verdicts.withheld == {URL_B}
    assert verdicts.omitted == {URL_C}
    assert verdicts.errored is False
    source_calls = _source_params(store)
    whole, *windowed = [p for p in source_calls if "sv_from" in p]
    assert _is_whole_window(whole)
    assert len(windowed) == 7
    assert len(source_calls) == 1 + 7 + 1
    assert set(source_calls[-1]["sv_values"]) == {URL_B, URL_C}


@pytest.mark.unit
def test_decide_url_values_long_window_stops_at_shared_deadline(monkeypatch):
    # A walk that outlasts its deadline stops there: decided values keep their
    # verdict, undecided ones are omitted and the verdicts are errored.
    _stub_recording_visibility(monkeypatch)
    year_start = SLICE_END - timedelta(days=365)
    store = _sliced_store(
        {
            URL_A: {"a-keep": (True, [_in_slice(2)])},
            URL_B: {"b-keep-200": (True, [_in_slice(200)])},
            URL_C: {},
        },
        fail_source=lambda number, params: (
            ReadDeadlineExceeded("read deadline exceeded")
            if number == 41
            else _over_read_cap(number, params)
        ),
    )

    verdicts = _decide_in_window(
        [URL_A, URL_B, URL_C], store, slice_window=True, window_start=year_start
    )

    assert verdicts.served == {URL_A}
    assert verdicts.withheld == frozenset()
    assert verdicts.omitted == {URL_B, URL_C}
    assert verdicts.errored is True
    whole, *source_calls = _source_params(store)
    assert _is_whole_window(whole, year_start)
    assert len(source_calls) == 40
    assert all(p["sv_to"] - p["sv_from"] <= DAY_NS for p in source_calls)


@pytest.mark.unit
@pytest.mark.parametrize("path", ["foreground", "worker"])
def test_dashboard_url_breakdown_slices_window_under_read_cap(monkeypatch, path):
    _stub_recording_visibility(monkeypatch)
    url_x = "https://api.example.test/x"
    url_y = "https://api.example.test/y"
    url_z = "https://api.example.test/z"
    url_w = "https://api.example.test/w"
    spec: _SliceSpec = {
        url_x: {"x-keep": (True, [_in_slice(1)])},
        url_y: {"y-keep": (True, [_in_slice(1, 3)])},
        url_z: {"z-keep": (True, [_in_slice(4)])},
        url_w: _held("w-held", 2, 3),
    }

    def over_read_cap(_number: int, params: dict[str, Any]) -> BaseException | None:
        low, high = params.get("sv_from"), params.get("sv_to")
        if low is None or high is None or high - low > 2 * DAY_NS:
            return _memory_overrun()
        return None

    metric = {
        "id": "m_spans",
        "name": "span_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    config = _dashboard_config(
        metric=metric,
        breakdowns=[
            {"type": "custom_attribute", "name": "http.url", "attribute_type": "string"}
        ],
    )
    config["time_range"] = {
        "preset": "custom",
        "custom_start": SLICE_START.isoformat(),
        "custom_end": SLICE_END.isoformat(),
    }
    builder = _Builder(config)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    bucket = datetime(2026, 4, 7, tzinfo=UTC)
    rows = [
        {"time_bucket": bucket, "breakdown_value": label, "value": count}
        for count, label in enumerate([url_x, url_y, url_z, url_w, "plain"], 1)
    ]

    def run(store: _FakeTraceStore) -> tuple[set[str], dict[str, Any]]:
        org = SimpleNamespace(id=ORG_ID)
        if path == "foreground":
            formatted = builder.format_results(
                [(metric_info, rows)], organization=org, trace_execute=store
            )
            result = formatted["metrics"][0]
            return {series["name"] for series in result["series"]}, result
        [(info, gated)] = builder.gate_breakdown_results(
            [(metric_info, rows)],
            organization=org,
            trace_execute=store,
            degrade_on_lookup_error=True,
        )
        return {row["breakdown_value"] for row in gated}, info

    store = _sliced_store(spec, fail_source=over_read_cap)
    names, info = run(store)

    assert names == {url_x, url_y, url_z, "plain"}
    assert info["query_complete"] is True
    assert info["query_status"] == "complete"
    assert info.get("query_error_code") is None
    whole, *walked = _source_params(store)
    assert whole["sv_to"] - whole["sv_from"] > 2 * DAY_NS
    assert walked
    assert all(p["sv_to"] - p["sv_from"] <= DAY_NS for p in walked)

    # Control: the whole-window lookup trips the read cap and drops every URL.
    whole_window = value_recording_gate.decide_url_values
    monkeypatch.setattr(
        value_recording_gate,
        "decide_url_values",
        lambda *args, **kwargs: whole_window(
            *args, **{**kwargs, "slice_window": False}
        ),
    )
    control_names, control_info = run(_sliced_store(spec, fail_source=over_read_cap))
    assert control_names == {"plain"}
    if path == "worker":
        assert control_info["query_complete"] is False
        assert control_info["query_status"] == "degraded"


@pytest.mark.unit
@pytest.mark.parametrize("path", ["foreground", "worker"])
def test_dashboard_url_breakdown_12m_window_stays_under_read_cap(monkeypatch, path):
    # A 365-day (12M) window: a URL seen only 200 days ago and a URL with
    # fewer withheld traces than the limit walk to the oldest slice, and no
    # statement is wider than 24 h, so the read cap never trips.
    _stub_recording_visibility(monkeypatch)
    year_start = SLICE_END - timedelta(days=365)
    url_new = "https://api.example.test/new"
    url_old = "https://api.example.test/old"
    url_held = "https://api.example.test/held"
    spec: _SliceSpec = {
        url_new: {"new-keep": (True, [_in_slice(1)])},
        url_old: {"old-keep": (True, [_in_slice(200)])},
        url_held: {"held-2": (False, [_in_slice(2)])},
    }

    def over_read_cap(_number: int, params: dict[str, Any]) -> BaseException | None:
        low, high = params.get("sv_from"), params.get("sv_to")
        if low is None or high is None or high - low > 2 * DAY_NS:
            return _memory_overrun()
        return None

    metric = {
        "id": "m_spans",
        "name": "span_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    config = _dashboard_config(
        metric=metric,
        breakdowns=[
            {"type": "custom_attribute", "name": "http.url", "attribute_type": "string"}
        ],
    )
    config["time_range"] = {
        "preset": "custom",
        "custom_start": year_start.isoformat(),
        "custom_end": SLICE_END.isoformat(),
    }
    builder = _Builder(config)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    bucket = datetime(2026, 4, 7, tzinfo=UTC)
    rows = [
        {"time_bucket": bucket, "breakdown_value": label, "value": count}
        for count, label in enumerate([url_new, url_old, url_held, "plain"], 1)
    ]
    store = _sliced_store(spec, fail_source=over_read_cap)
    org = SimpleNamespace(id=ORG_ID)

    if path == "foreground":
        formatted = builder.format_results(
            [(metric_info, rows)], organization=org, trace_execute=store
        )
        info = formatted["metrics"][0]
        names = {series["name"] for series in info["series"]}
    else:
        [(info, gated)] = builder.gate_breakdown_results(
            [(metric_info, rows)],
            organization=org,
            trace_execute=store,
            degrade_on_lookup_error=True,
        )
        names = {row["breakdown_value"] for row in gated}

    assert names == {url_new, url_old, "plain"}
    assert info["query_complete"] is True
    assert info["query_status"] == "complete"
    assert info.get("query_error_code") is None
    whole, *source_calls = _source_params(store)
    assert whole["sv_from"] == to_ns(year_start)
    assert whole["sv_to"] - whole["sv_from"] > 2 * DAY_NS
    assert all(p["sv_to"] - p["sv_from"] <= DAY_NS for p in source_calls)
    assert source_calls[-1]["sv_from"] == to_ns(year_start)


@pytest.mark.unit
def test_dashboard_url_breakdown_walk_stops_at_its_budget_and_leaves_the_rest(
    monkeypatch,
):
    # A busy project: the whole 12M lookup overruns the read cap at once, and
    # a walk where each day lookup takes 100 ms would need 36.5 s, far past a
    # 10 s request wall. The walk stops at its own budget (half of what was
    # left), drops only the URLs still undecided, and leaves the other half
    # of the request wall for the reads after the gate.
    _stub_recording_visibility(monkeypatch)
    now = [1_000.0]
    monkeypatch.setattr(
        read_deadline, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    def slow_day(number: int, params: dict[str, Any]) -> BaseException | None:
        overrun = _over_read_cap(number, params)
        if overrun is None:
            now[0] += 0.1
        return overrun

    year_start = SLICE_END - timedelta(days=365)
    url_new = "https://api.example.test/new"
    url_old = "https://api.example.test/old"
    spec: _SliceSpec = {
        url_new: {"new-keep": (True, [_in_slice(1)])},
        url_old: {"old-keep": (True, [_in_slice(200)])},
    }
    metric = {
        "id": "m_spans",
        "name": "span_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    config = _dashboard_config(
        metric=metric,
        breakdowns=[
            {"type": "custom_attribute", "name": "http.url", "attribute_type": "string"}
        ],
    )
    config["time_range"] = {
        "preset": "custom",
        "custom_start": year_start.isoformat(),
        "custom_end": SLICE_END.isoformat(),
    }
    builder = _Builder(config)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    other_info = {**metric_info, "id": "m_other"}
    bucket = datetime(2026, 4, 7, tzinfo=UTC)
    rows = [
        {"time_bucket": bucket, "breakdown_value": label, "value": count}
        for count, label in enumerate([url_new, url_old, "plain"], 1)
    ]
    other_rows = [{"time_bucket": bucket, "breakdown_value": "plain", "value": 7}]
    store = _sliced_store(spec, fail_source=slow_day)
    deadline = ReadDeadline.start(10_000)

    [(info, gated), other] = builder.gate_breakdown_results(
        [(metric_info, rows), (other_info, other_rows)],
        organization=SimpleNamespace(id=ORG_ID),
        deadline=deadline,
        trace_execute=store,
    )

    assert {row["breakdown_value"] for row in gated} == {url_new, "plain"}
    assert info["query_complete"] is True
    assert info["query_status"] == "complete"
    assert other == (other_info, other_rows)
    whole, *source_calls = _source_params(store)
    assert whole["sv_to"] - whole["sv_from"] > DAY_NS
    # 5 s walk budget / 100 ms per day lookup.
    assert len(source_calls) == 50
    assert all(p["sv_to"] - p["sv_from"] <= DAY_NS for p in source_calls)
    assert deadline.remaining_ms() >= 4_900

    # The same walk, decided directly: the undecided URL is omitted, errored.
    decide_store = _sliced_store(spec, fail_source=slow_day)
    decide_deadline = ReadDeadline.start(10_000)
    verdicts = decide_url_values(
        [url_new, url_old],
        project_ids=[PROJECT_ID],
        value_sql=ATTRIBUTE_SQL,
        held_sql=HELD_SQL,
        attribute_key="http.url",
        window_start=year_start,
        window_end=SLICE_END,
        organization=SimpleNamespace(id=ORG_ID),
        deadline=decide_deadline,
        trace_execute=decide_store,
        slice_window=True,
    )
    assert verdicts.served == {url_new}
    assert verdicts.omitted == {url_old}
    assert verdicts.errored is True
    assert decide_deadline.remaining_ms() >= 4_900


@pytest.mark.unit
def test_dashboard_url_breakdown_two_metrics_keep_urls_after_whole_window_timeout(
    monkeypatch,
):
    # A busy project in the worker: the whole 12M lookup runs out of its time
    # limit. It runs once for the widget, both URL metrics walk the window on
    # a split budget, keep their served URLs and stay complete.
    _stub_recording_visibility(monkeypatch)
    now = [1_000.0]
    monkeypatch.setattr(
        read_deadline, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    def slow_or_timed_out(_number: int, params: dict[str, Any]) -> BaseException | None:
        low, high = params.get("sv_from"), params.get("sv_to")
        if low is not None and high is not None and high - low > DAY_NS:
            now[0] += store.source_timeouts[-1] / 1000
            return TrajectDbTimeoutError("timeout exceeded", code=159)
        now[0] += 0.1
        return None

    year_start = SLICE_END - timedelta(days=365)
    url_new = "https://api.example.test/new"
    url_x = "https://api.example.test/x"
    spec: _SliceSpec = {
        url_new: {"new-keep": (True, [_in_slice(1)])},
        url_x: {"x-keep": (True, [_in_slice(3)])},
    }
    metric = {
        "id": "m_spans",
        "name": "span_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    config = _dashboard_config(
        metric=metric,
        breakdowns=[
            {"type": "custom_attribute", "name": "http.url", "attribute_type": "string"}
        ],
    )
    config["time_range"] = {
        "preset": "custom",
        "custom_start": year_start.isoformat(),
        "custom_end": SLICE_END.isoformat(),
    }
    builder = _Builder(config)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    other_info = {**metric_info, "id": "m_other"}
    bucket = datetime(2026, 4, 7, tzinfo=UTC)
    rows = [
        {"time_bucket": bucket, "breakdown_value": url_new, "value": 1},
        {"time_bucket": bucket, "breakdown_value": "plain", "value": 2},
    ]
    other_rows = [
        {"time_bucket": bucket, "breakdown_value": url_x, "value": 3},
        {"time_bucket": bucket, "breakdown_value": "plain", "value": 4},
    ]
    store = _sliced_store(spec, fail_source=slow_or_timed_out)
    deadline = ReadDeadline.start(10_000)

    results = builder.gate_breakdown_results(
        [(metric_info, rows), (other_info, other_rows)],
        organization=SimpleNamespace(id=ORG_ID),
        deadline=deadline,
        trace_execute=store,
        degrade_on_lookup_error=True,
    )

    [(info, gated), (other, other_gated)] = results
    assert {row["breakdown_value"] for row in gated} == {url_new, "plain"}
    assert {row["breakdown_value"] for row in other_gated} == {url_x, "plain"}
    for result_info in (info, other):
        assert result_info["query_complete"] is True
        assert result_info["query_status"] == "complete"
        assert result_info.get("query_error_code") is None
    whole, *walked = _source_params(store)
    assert whole["sv_to"] - whole["sv_from"] > DAY_NS
    # The whole read gets half of what is left, however many lookups follow.
    assert 4_900 <= store.source_timeouts[0] <= 5_000
    # One day for the first metric, three for the second.
    assert len(walked) == 4
    assert all(p["sv_to"] - p["sv_from"] <= DAY_NS for p in walked)
    assert deadline.remaining_ms() >= 4_500


@pytest.mark.unit
@pytest.mark.parametrize("path", ["foreground", "worker"])
def test_dashboard_url_breakdown_12m_small_project_keeps_one_lookup(monkeypatch, path):
    # A small project: the whole 12M lookup fits the read cap, so it stays one
    # statement even when each lookup is slow, and a URL whose only keeping
    # trace is 200 days old is still served with the metric complete.
    _stub_recording_visibility(monkeypatch)
    now = [1_000.0]
    monkeypatch.setattr(
        read_deadline, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    def slow_lookup(_number: int, _params: dict[str, Any]) -> BaseException | None:
        now[0] += 0.1
        return None

    year_start = SLICE_END - timedelta(days=365)
    url_new = "https://api.example.test/new"
    url_old = "https://api.example.test/old"
    spec: _SliceSpec = {
        url_new: {"new-keep": (True, [_in_slice(1)])},
        url_old: {"old-keep": (True, [_in_slice(200)])},
    }
    metric = {
        "id": "m_spans",
        "name": "span_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    config = _dashboard_config(
        metric=metric,
        breakdowns=[
            {"type": "custom_attribute", "name": "http.url", "attribute_type": "string"}
        ],
    )
    config["time_range"] = {
        "preset": "custom",
        "custom_start": year_start.isoformat(),
        "custom_end": SLICE_END.isoformat(),
    }
    builder = _Builder(config)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    bucket = datetime(2026, 4, 7, tzinfo=UTC)
    rows = [
        {"time_bucket": bucket, "breakdown_value": label, "value": count}
        for count, label in enumerate([url_new, url_old, "plain"], 1)
    ]
    store = _sliced_store(spec, fail_source=slow_lookup)

    [(info, gated)] = builder.gate_breakdown_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        deadline=ReadDeadline.start(10_000),
        trace_execute=store,
        degrade_on_lookup_error=path == "worker",
    )

    assert {row["breakdown_value"] for row in gated} == {url_new, url_old, "plain"}
    assert info["query_complete"] is True
    assert info["query_status"] == "complete"
    assert info.get("query_error_code") is None
    [lookup] = _source_params(store)
    assert lookup["sv_from"] == to_ns(year_start)
    assert lookup["sv_to"] - lookup["sv_from"] > 300 * DAY_NS


def _url_breakdown_12m_builder(year_start: datetime) -> tuple[Any, dict[str, Any]]:
    metric = {
        "id": "m_spans",
        "name": "span_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    config = _dashboard_config(
        metric=metric,
        breakdowns=[
            {"type": "custom_attribute", "name": "http.url", "attribute_type": "string"}
        ],
    )
    config["time_range"] = {
        "preset": "custom",
        "custom_start": year_start.isoformat(),
        "custom_end": SLICE_END.isoformat(),
    }
    builder = _Builder(config)
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    return builder, metric_info


@pytest.mark.unit
def test_dashboard_url_breakdown_12m_medium_project_whole_read_keeps_old_url(
    monkeypatch,
):
    # A medium project in the worker: the whole 12M lookup takes 4 s of a 10 s
    # wall. It still answers in one statement, so a URL whose only keeping
    # trace is 200 days old is served and the metric stays complete, as it
    # did before the window could be walked.
    _stub_recording_visibility(monkeypatch)
    now = [1_000.0]
    monkeypatch.setattr(
        read_deadline, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    def four_second_whole_read(
        _number: int, params: dict[str, Any]
    ) -> BaseException | None:
        low, high = params.get("sv_from"), params.get("sv_to")
        if low is not None and high is not None and high - low > DAY_NS:
            if store.source_timeouts[-1] < 4_000:
                now[0] += store.source_timeouts[-1] / 1000
                return TrajectDbTimeoutError("timeout exceeded", code=159)
            now[0] += 4.0
            return None
        now[0] += 0.1
        return None

    year_start = SLICE_END - timedelta(days=365)
    url_new = "https://api.example.test/new"
    url_old = "https://api.example.test/old"
    spec: _SliceSpec = {
        url_new: {"new-keep": (True, [_in_slice(1)])},
        url_old: {"old-keep": (True, [_in_slice(200)])},
    }
    builder, metric_info = _url_breakdown_12m_builder(year_start)
    bucket = datetime(2026, 4, 7, tzinfo=UTC)
    rows = [
        {"time_bucket": bucket, "breakdown_value": label, "value": count}
        for count, label in enumerate([url_new, url_old, "plain"], 1)
    ]
    store = _sliced_store(spec, fail_source=four_second_whole_read)

    [(info, gated)] = builder.gate_breakdown_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        deadline=ReadDeadline.start(10_000),
        trace_execute=store,
        degrade_on_lookup_error=True,
    )

    assert {row["breakdown_value"] for row in gated} == {url_new, url_old, "plain"}
    assert info["query_complete"] is True
    assert info["query_status"] == "complete"
    assert info.get("query_error_code") is None
    [lookup] = _source_params(store)
    assert lookup["sv_from"] == to_ns(year_start)
    assert store.source_timeouts[0] >= 4_000


@pytest.mark.unit
def test_dashboard_url_breakdown_three_metric_whole_reads_keep_old_urls(
    monkeypatch,
):
    # Three URL metrics in the worker on a 10 s wall: each whole 12M lookup
    # takes 2 s and answers when given at least 2 s. Each gets half of what
    # is left (5 s, 4 s, 3 s), not a share split by the lookup count, so all
    # three answer in one statement and URLs whose only keeping trace is 200
    # days old stay served with every metric complete, as before the window
    # could be walked.
    _stub_recording_visibility(monkeypatch)
    now = [1_000.0]
    monkeypatch.setattr(
        read_deadline, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    def two_second_whole_read(
        _number: int, params: dict[str, Any]
    ) -> BaseException | None:
        low, high = params.get("sv_from"), params.get("sv_to")
        if low is not None and high is not None and high - low > DAY_NS:
            if store.source_timeouts[-1] < 2_000:
                now[0] += store.source_timeouts[-1] / 1000
                return TrajectDbTimeoutError("timeout exceeded", code=159)
            now[0] += 2.0
            return None
        now[0] += 0.1
        return None

    year_start = SLICE_END - timedelta(days=365)
    urls = [f"https://api.example.test/old-{index}" for index in range(3)]
    spec: _SliceSpec = {
        url: {f"keep-{index}": (True, [_in_slice(200)])}
        for index, url in enumerate(urls)
    }
    builder, metric_info = _url_breakdown_12m_builder(year_start)
    bucket = datetime(2026, 4, 7, tzinfo=UTC)
    metric_results = [
        (
            {**metric_info, "id": f"m_{index}"},
            [
                {"time_bucket": bucket, "breakdown_value": url, "value": 1},
                {"time_bucket": bucket, "breakdown_value": "plain", "value": 2},
            ],
        )
        for index, url in enumerate(urls)
    ]
    store = _sliced_store(spec, fail_source=two_second_whole_read)

    results = builder.gate_breakdown_results(
        metric_results,
        organization=SimpleNamespace(id=ORG_ID),
        deadline=ReadDeadline.start(10_000),
        trace_execute=store,
        degrade_on_lookup_error=True,
    )

    assert len(results) == 3
    for url, (info, gated) in zip(urls, results, strict=True):
        assert {row["breakdown_value"] for row in gated} == {url, "plain"}
        assert info["query_complete"] is True
        assert info["query_status"] == "complete"
        assert info.get("query_error_code") is None
    lookups = _source_params(store)
    assert len(lookups) == 3
    assert all(p["sv_from"] == to_ns(year_start) for p in lookups)
    assert store.source_timeouts[0] >= 4_900


@pytest.mark.unit
def test_dashboard_url_breakdown_two_metric_walks_split_the_walk_budget(
    monkeypatch,
):
    # Two URL metrics in one gate call, each needing a long walk: the whole
    # 12M lookup overruns the read cap at once and each day lookup takes
    # 100 ms. The two walks split half of the 10 s wall evenly (2.5 s, 25 day
    # lookups each) instead of the first taking half and the second a
    # quarter, and the other half of the wall is left for the later reads.
    _stub_recording_visibility(monkeypatch)
    now = [1_000.0]
    monkeypatch.setattr(
        read_deadline, "time", SimpleNamespace(monotonic=lambda: now[0])
    )

    def slow_day(number: int, params: dict[str, Any]) -> BaseException | None:
        overrun = _over_read_cap(number, params)
        if overrun is None:
            now[0] += 0.1
        return overrun

    year_start = SLICE_END - timedelta(days=365)
    url_a = "https://api.example.test/a"
    url_b = "https://api.example.test/b"
    spec: _SliceSpec = {
        url_a: {"a-keep": (True, [_in_slice(200)])},
        url_b: {"b-keep": (True, [_in_slice(200)])},
    }
    builder, metric_info = _url_breakdown_12m_builder(year_start)
    other_info = {**metric_info, "id": "m_other"}
    bucket = datetime(2026, 4, 7, tzinfo=UTC)
    rows = [
        {"time_bucket": bucket, "breakdown_value": url_a, "value": 1},
        {"time_bucket": bucket, "breakdown_value": "plain", "value": 2},
    ]
    other_rows = [
        {"time_bucket": bucket, "breakdown_value": url_b, "value": 3},
        {"time_bucket": bucket, "breakdown_value": "plain", "value": 4},
    ]
    store = _sliced_store(spec, fail_source=slow_day)
    deadline = ReadDeadline.start(10_000)

    builder.gate_breakdown_results(
        [(metric_info, rows), (other_info, other_rows)],
        organization=SimpleNamespace(id=ORG_ID),
        deadline=deadline,
        trace_execute=store,
    )

    source_calls = _source_params(store)
    day_calls = [p for p in source_calls if _over_read_cap(0, p) is None]
    walk_a = [p for p in day_calls if url_a in p["sv_values"]]
    walk_b = [p for p in day_calls if url_b in p["sv_values"]]
    # One whole-window attempt; the second metric walks at once.
    assert len(source_calls) - len(day_calls) == 1
    assert len(walk_a) + len(walk_b) == len(day_calls)
    assert 24 <= len(walk_a) <= 26
    assert 24 <= len(walk_b) <= 26
    assert abs(len(walk_a) - len(walk_b)) <= 1
    assert deadline.remaining_ms() >= 4_800


@pytest.mark.unit
def test_decide_url_values_sliced_page_budget_only_moves_withheld_to_served(
    monkeypatch,
):
    # The whole-window evidence page passes EVIDENCE_PAGE_ROWS and sets aside
    # its first traces (one row each, ties by key), keeping trace a-0-keep
    # among them. Each slice's page reads only that slice's new traces and
    # fits, so a-0-keep is read and keeps: URL_A moves from withheld to
    # served. Nothing moves the other way, and a set-aside withheld trace
    # that a slice reads (a-1) stays withheld.
    from tracer.services import simulation_recordings as recordings

    _stub_recording_visibility(monkeypatch)
    spec: _SliceSpec = {
        URL_A: {
            "a-0-keep": (True, [_in_slice(3)]),
            "a-1": (False, [_in_slice(1, 1)]),
            "a-2": (False, [_in_slice(1, 2)]),
        },
        URL_B: {
            "b-0": (False, [_in_slice(3, 1)]),
            "b-1": (False, [_in_slice(1, 3)]),
            "b-2": (False, [_in_slice(1, 4)]),
        },
        URL_C: {"c-9-keep": (True, [_in_slice(1, 5)])},
    }
    values = [URL_A, URL_B, URL_C]

    # Without a page budget both reads agree.
    unbudgeted = _decide_in_window(values, _sliced_store(spec), slice_window=False)
    assert unbudgeted.served == {URL_A, URL_C}
    assert unbudgeted.withheld == {URL_B}

    monkeypatch.setattr(recordings, "EVIDENCE_PAGE_ROWS", 4)
    whole = _decide_in_window(values, _sliced_store(spec), slice_window=False)
    sliced_store = _sliced_store(spec, fail_source=_over_read_cap)
    sliced = _decide_in_window(values, sliced_store, slice_window=True)

    # The page budget withholds URL_A on the whole-window page only.
    assert whole.served == {URL_C}
    assert whole.withheld == {URL_A, URL_B}
    assert sliced.served == {URL_A, URL_C}
    assert sliced.withheld == {URL_B}
    assert whole.omitted == sliced.omitted == frozenset()
    assert whole.errored is False and sliced.errored is False
    # One direction only: served stays served, and a value moves from withheld
    # to served only where one of its traces really keeps its recordings.
    assert whole.served <= sliced.served
    assert sliced.withheld <= whole.withheld
    moved = sliced.served - whole.served
    assert moved == {URL_A}
    assert all(any(keeps for keeps, _ in spec[value].values()) for value in moved)
    assert len([p for p in _source_params(sliced_store) if "sv_from" in p]) > 1
