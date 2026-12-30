"""An open-window exact graph hit revalidates its own identity once it is old.

The Observe system-metric charts (``observe-system-graph``,
``observe-session-system-graph``, ``observe-user-system-graph``) and the Agent
Graph (``observe-agent-graph``, which reads the same toolbar window) serve a
cached exact snapshot immediately. When the snapshot's window was still open when it
was computed (window end later than ``completed_at``), spans that arrived since
are missing from it. Once such a hit is older than the revalidation floor, and
no refresh of the same identity is running or recently failed, the read claims
one refresh of the SAME identity and serves the hit marked
``query_refreshing``. It never carries a snapshot across windows, never marks a
hit refreshing without a claim, never takes the last per-project admission
slot, and never makes a Temporal status call.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.cache import cache

from tracer.services import exact_aggregation_cache as eac
from tracer.services.trajectdb import graph_dispatch, session_graph
from tracer.services.read_deadlines.graph_metric_statistic import (
    snapshot_names_its_statistic,
)

pytestmark = pytest.mark.unit

PROJECT = str(uuid4())
ORG = str(uuid4())
WORKSPACE = str(uuid4())
SESSION_NS = "observe-session-system-graph"
AGENT_NS = "observe-agent-graph"
SCOPED = ["observe-system-graph", SESSION_NS, "observe-user-system-graph", AGENT_NS]
_VALUE = 42.5

_MODEL_FILTER = {
    "column_id": "model",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "gpt-4",
        "col_type": "SYSTEM_METRIC",
    },
}


class _Analytics:
    supports_per_query_read_settings = True


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _window(*, end_offset: timedelta) -> dict:
    now = datetime.now(UTC)
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [_iso(now - timedelta(days=7)), _iso(now + end_offset)],
        },
    }


OPEN = timedelta(days=1)  # window ends tomorrow: still open
CLOSED = timedelta(hours=-1)  # window ended an hour ago


def _pending(metric_id: str = "latency") -> dict:
    return graph_dispatch._pending_graph_payload(metric_id)


OLD = timedelta(minutes=30)
YOUNG = timedelta(seconds=20)


def _read(namespace, identity, *, schedule_on_miss=True, revalidate=True, **extra):
    metric_id = identity.get("metric_id")
    return eac.read_or_schedule_exact_snapshot(
        namespace,
        identity,
        refresh=extra.pop("refresh", False),
        pending_payload=_pending(metric_id),
        schedule_on_miss=schedule_on_miss,
        accept_snapshot=lambda payload: snapshot_names_its_statistic(
            namespace, metric_id, payload
        ),
        revalidate_open_window=revalidate,
        **extra,
    )


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def queue(monkeypatch):
    """A configured queue whose worker accepted the job but has not published."""

    from tracer.tasks import exact_aggregation

    enqueued: list[dict] = []
    monkeypatch.setattr(
        eac, "_configured_exact_aggregation_task_queue", lambda: "tasks_xl"
    )

    def apply_async(**call):
        enqueued.append(call["kwargs"])
        return SimpleNamespace(id=f"workflow-{len(enqueued)}")

    monkeypatch.setattr(
        exact_aggregation.refresh_exact_aggregation_snapshot,
        "apply_async",
        apply_async,
    )
    return enqueued


@pytest.fixture
def temporal_status(monkeypatch):
    """Record every Temporal status call; revalidation must never make one."""

    from tfc.temporal.common import client

    calls: list[str] = []

    def status(workflow_id, **_kwargs):
        calls.append(workflow_id)
        return {"status_name": "RUNNING"}

    monkeypatch.setattr(client, "get_workflow_status_sync", status)
    return calls


@pytest.fixture
def no_carry(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("revalidation must never carry another window")

    monkeypatch.setattr(eac, "_carry_exact_snapshot_to_refreshed_identity", refuse)


# ---------------------------------------------------------------------------
# The rule, at the cache layer
# ---------------------------------------------------------------------------


class _TokenCacheFailure:
    """The Django cache, except that one operation on the revalidation token key raises."""

    def __init__(self, operation: str):
        self._operation = operation

    def __getattr__(self, name):
        real = getattr(cache, name)
        if name != self._operation:
            return real

        def failing(key, *args, **kwargs):
            if str(key).endswith(":revalidate-token"):
                raise ConnectionError("cache unavailable")
            return real(key, *args, **kwargs)

        return failing


def test_default_floor_is_the_documented_five_minutes():
    assert eac._DEFAULT_REVALIDATE_AFTER_SECONDS == 300
    assert eac._revalidation_floor_seconds() == 300


def test_floor_is_a_registered_runtime_setting_documented_for_operators():
    # Declared once in runtime_setting_specs.py like every numeric knob, so
    # a blank value means the default (not a crash at settings import) and an
    # out-of-range one is refused with a named error.
    from pathlib import Path

    from tfc.settings.runtime_setting_specs import RUNTIME_NUMERIC_SETTING_SPECS

    spec = RUNTIME_NUMERIC_SETTING_SPECS["EXACT_AGGREGATION_REVALIDATE_AFTER_SECONDS"]
    name = "EXACT_AGGREGATION_REVALIDATE_AFTER_SECONDS"
    assert spec.parse(name) == eac._DEFAULT_REVALIDATE_AFTER_SECONDS
    assert spec.parse(name, "") == eac._DEFAULT_REVALIDATE_AFTER_SECONDS
    assert spec.parse(name, "  ") == eac._DEFAULT_REVALIDATE_AFTER_SECONDS
    assert spec.parse(name, "0") == 0  # off
    with pytest.raises(ValueError, match=name):
        spec.parse(name, "-1")
    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    assert f"\n{name}=300\n" in env_example.read_text()


# ---------------------------------------------------------------------------
# The three graph entry points
# ---------------------------------------------------------------------------


def _unaffordable(monkeypatch):
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_raw_graph_seed",
        lambda **_: graph_dispatch._GraphReadUnaffordable(estimated_rows=None),
    )
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_user_graph_read",
        lambda **_: graph_dispatch._GraphReadUnaffordable(estimated_rows=None),
    )


def _trace(filters, refresh):
    return graph_dispatch.fetch_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=filters,
        interval="day",
        metric_id="latency",
        organization_id=ORG,
        refresh=refresh,
    )


def _users(filters, refresh):
    return graph_dispatch.fetch_user_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=filters,
        interval="day",
        metric_id="latency",
        organization_id=ORG,
        refresh=refresh,
    )


def _sessions(filters, refresh):
    return session_graph.fetch_session_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=filters,
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": "latency"},
        organization_id=ORG,
        # The session graph reads and refreshes a snapshot only for a request
        # that carries its workspace with its organization.
        workspace_id=WORKSPACE,
        refresh=refresh,
    )


_ENTRY_POINTS = [
    pytest.param("observe-system-graph", _trace, id="trace"),
    pytest.param("observe-user-system-graph", _users, id="users"),
    pytest.param(SESSION_NS, _sessions, id="sessions"),
]


# ---------------------------------------------------------------------------
# Agent Graph shares the toolbar window, so it shares the rule
# ---------------------------------------------------------------------------


def _agent_body() -> dict:
    return {
        "nodes": [
            {
                "id": "agent",
                "cost_coverage": {
                    "status": "complete",
                    "known_subtotal": 0.0,
                    "known_fact_count": 0,
                    "unknown_fact_count": 0,
                },
            }
        ],
        "edges": [],
        "path_edges": [],
        "path_ordering_basis": "observed_start_order",
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        graph_dispatch.EXACT_WINDOW_BOUNDS_FIELD: (
            graph_dispatch.EXACT_WINDOW_BOUNDS_MICROSECOND
        ),
    }


def _agent_graph(filters, refresh):
    return graph_dispatch.fetch_agent_graph_ch(
        project_id=PROJECT,
        filters=filters,
        refresh=refresh,
        organization_id=ORG,
    )


