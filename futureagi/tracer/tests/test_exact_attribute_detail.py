"""Exact attribute-detail latest-state and result-shape regressions."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.serializers.dashboard import DashboardFilterValuesQuerySerializer
from tracer.serializers.span_attributes import SpanAttributeDetailResponseSerializer
from tracer.services.trajectdb import exact_attribute_detail as detail_module
from tracer.services.trajectdb.attribute_reads import (
    AttributeQueryPage,
)
from tracer.services.trajectdb.exact_attribute_detail import read_exact_attribute_detail

PROJECT_ID = "c4de3065-12b5-488c-a814-aa1c8e3f856f"
NOW = datetime(2026, 8, 6, 12, 0, tzinfo=UTC)


class _Executor:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute(self, query, params, **kwargs):
        self.calls.append((query, params, kwargs))
        return AttributeQueryPage(list(self.rows), 1.0)


DEV_SQL_SHA256 = "e1f450175717df31002cb4bce78751013adab5cb1128c008e44fe1879580f88c"
SEMI_JOIN_HEAD_SHA256 = (
    "07ca701078dfcad6f891f1ec6872304cd2df6c6b72461766399e1684733b262e"
)
_MIB = 1024 * 1024
_SETTINGS_LANE = SimpleNamespace(
    server_enforced_readonly=False,
    allow_query_settings_with_server_readonly=False,
)


class _FlaggedExecutor(_Executor):
    """A double whose client identifies the settings lane, so level 1 runs."""

    def __init__(self, rows, client=_SETTINGS_LANE):
        super().__init__(rows)
        self.client = client


def _read(executor, key="latency.score"):
    return read_exact_attribute_detail(
        project_id=PROJECT_ID, attribute_key=key, executor=executor, window_end=NOW
    )


class _CH25ExactAttributeExecutor:
    """Adapt a real native client to the narrow attribute executor protocol.

    ``client`` carries only the lane flags, so the reader sees the settings
    lane and runs the configured level; the raw driver is ``driver``.
    """

    def __init__(self, driver):
        self.driver = driver
        self.client = SimpleNamespace(
            server_enforced_readonly=False,
            allow_query_settings_with_server_readonly=False,
        )
        self.queries = []

    def execute(self, query, params, **kwargs):
        self.queries.append(query)
        rows, columns = self.driver.execute(
            query,
            params,
            with_column_types=True,
            settings=kwargs.get("settings"),
        )
        names = [name for name, _column_type in columns]
        return AttributeQueryPage(
            [dict(zip(names, row, strict=True)) for row in rows],
            0.0,
        )


_EDGE_KEY = "edge.key"
_BUILT_LEVELS = (0, 1)
# Payload fields that describe the request rather than the data.
_REQUEST_FIELDS = frozenset(
    {
        "key",
        "query_complete",
        "query_status",
        "query_sampled",
        "query_window_start",
        "query_window_end",
        "query_count",
        "query_elapsed_ms",
    }
)


def _edge_row(trace_id, span_id, started_at, version, *, strings=None, numbers=None):
    return (
        PROJECT_ID,
        trace_id,
        span_id,
        started_at,
        strings or {},
        numbers or {},
        {},
        "{}",
        0,
        version,
    )


def _one_string(value, count=1, total=1):
    return {
        "type": "string",
        "types": [{"type": "string", "count": total, "unique_values": 1}],
        "count": total,
        "unique_values": 1,
        "top_values": [
            {
                "value": value,
                "type": "string",
                "count": count,
                "percentage": count * 100.0 / total,
            }
        ],
    }


def _data_fields(payload):
    return {k: v for k, v in payload.items() if k not in _REQUEST_FIELDS}


def test_exact_detail_empty_result_is_complete_and_not_sampled():
    payload = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="removed.by.latest.version",
        executor=_Executor([]),
        window_end=NOW,
    )

    assert payload["type"] is None
    assert payload["count"] == 0
    assert payload["unique_values"] == 0
    assert payload["top_values"] == []
    assert payload["query_complete"] is True
    assert payload["query_status"] == "complete"
    assert payload["query_sampled"] is False


def test_exact_detail_dominant_type_is_deterministic():
    shared = {
        "value_count": 2,
        "type_count": 2,
        "unique_values": 1,
        "numeric_min": None,
        "numeric_max": None,
        "numeric_avg": None,
        "numeric_p50": None,
        "numeric_p95": None,
        "span_count": 2,
    }
    payload = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="mixed",
        executor=_Executor(
            [
                {**shared, "attribute_type": "boolean", "value_json": "true"},
                {**shared, "attribute_type": "string", "value_json": '"true"'},
            ]
        ),
        window_end=NOW,
    )

    assert payload["type"] == "string"
    assert payload["count"] == 2
    assert payload["unique_values"] == 2
    assert payload["types"] == [
        {"type": "string", "count": 2, "unique_values": 1},
        {"type": "boolean", "count": 2, "unique_values": 1},
    ]
    assert payload["top_values"][0]["value"] == "true"
    assert {row["type"] for row in payload["top_values"]} == {
        "string",
        "boolean",
    }


def test_exact_detail_total_and_percentages_use_distinct_physical_spans():
    """A dual-written live span is one span even when two type rows exist."""

    common = {
        "type_count": 2,
        "unique_values": 1,
        "numeric_min": None,
        "numeric_max": None,
        "numeric_avg": None,
        "numeric_p50": None,
        "numeric_p95": None,
        # Three distinct live spans exist overall. One appears in both typed
        # representations, so the per-type counts sum to four.
        "span_count": 3,
    }
    payload = read_exact_attribute_detail(
        project_id=PROJECT_ID,
        attribute_key="mixed.storage",
        executor=_Executor(
            [
                {
                    **common,
                    "attribute_type": "string",
                    "value_json": '"1"',
                    "value_count": 2,
                },
                {
                    **common,
                    "attribute_type": "number",
                    "value_json": "1.0",
                    "value_count": 2,
                },
            ]
        ),
        window_end=NOW,
    )

    assert payload["count"] == 3
    assert [summary["count"] for summary in payload["types"]] == [2, 2]
    assert all(
        row["percentage"] == pytest.approx(200 / 3) for row in payload["top_values"]
    )


def test_attribute_detail_exact_worker_namespace_dispatches(monkeypatch):
    from tracer.tasks import exact_aggregation

    identity = {
        "workspace_id": "workspace-a",
        "project_id": PROJECT_ID,
        "attribute_key": "final_status",
        "horizon_days": 365,
    }
    expected = {
        "key": "final_status",
        "type": "string",
        "count": 0,
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    captured = []

    def load(received_identity):
        captured.append(received_identity)
        return expected

    monkeypatch.setattr(exact_aggregation, "_attribute_detail_payload", load)

    assert (
        exact_aggregation._load_exact_payload("attribute-detail", identity) == expected
    )
    assert captured == [identity]


@pytest.mark.django_db
def test_attribute_detail_worker_uses_canonical_default_workspace_scope(
    monkeypatch, organization, workspace, user
):
    from tracer.tasks import exact_aggregation

    legacy_project = Project.no_workspace_objects.create(
        name="Legacy null attribute project",
        organization=organization,
        workspace=None,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    expected = {"query_complete": True, "query_status": "complete"}

    def read(**_kwargs):
        return expected

    monkeypatch.setattr(
        "tracer.services.trajectdb.exact_attribute_detail.read_exact_attribute_detail",
        read,
    )

    payload = exact_aggregation._attribute_detail_payload(
        {
            "organization_id": str(organization.id),
            "workspace_id": str(workspace.id),
            "project_id": str(legacy_project.id),
            "attribute_key": "final_status",
            "horizon_days": 365,
        }
    )

    assert payload is expected


@pytest.mark.django_db
def test_attribute_detail_worker_rejects_non_default_workspace_project(
    monkeypatch, organization, workspace, user
):
    from tracer.tasks import exact_aggregation

    other_workspace = Workspace.objects.create(
        name="Other attribute workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_project = Project.no_workspace_objects.create(
        name="Other workspace attribute project",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    monkeypatch.setattr(
        "tracer.services.trajectdb.exact_attribute_detail.read_exact_attribute_detail",
        lambda **_kwargs: pytest.fail("unauthorized project reached ClickHouse"),
    )

    with pytest.raises(ValueError, match="project scope is unavailable"):
        exact_aggregation._attribute_detail_payload(
            {
                "organization_id": str(organization.id),
                "workspace_id": str(workspace.id),
                "project_id": str(other_project.id),
                "attribute_key": "final_status",
                "horizon_days": 365,
            }
        )


def test_attribute_contracts_accept_all_types_and_pending_exact_response():
    for attribute_type in ("string", "number", "boolean", "array", "map", "json"):
        query = DashboardFilterValuesQuerySerializer(
            data={
                "metric_name": "metadata",
                "metric_type": "custom_attribute",
                "source": "traces",
                "page_size": 10,
                "attribute_type": attribute_type,
            }
        )
        assert query.is_valid(), query.errors
        assert query.validated_data["attribute_type"] == attribute_type

    pending = SpanAttributeDetailResponseSerializer(
        data={
            "key": "metadata",
            "type": None,
            "count": 0,
            "unique_values": 0,
            "top_values": [],
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
            "query_refreshing": True,
        }
    )
    assert pending.is_valid(), pending.errors


_NUMERIC_ROWS = [
    {
        "attribute_type": "number",
        "value_json": "10.0",
        "value_count": 3,
        "type_count": 5,
        "unique_values": 2,
        "numeric_min": 10.0,
        "numeric_max": 20.0,
        "numeric_avg": 14.0,
        "numeric_p50": 10.0,
        "numeric_p95": 20.0,
        "span_count": 5,
    },
]


# Routing only: the double returns the same rows at every level, so the
# payloads are equal by construction. It pins which statement and settings
# each level sends; the CH25 tests above execute the statements.


@pytest.mark.parametrize(
    ("level", "reshaped", "wall", "expected"),
    [
        (0, 120_000, 180_000, 30_000),
        (1, 30_000, 180_000, 30_000),
        (1, 120_000, 180_000, 120_000),
        (1, 120_000, 60_000, 60_000),
        (1, 30_000, 10_000, 30_000),
        (1, 10_000, 180_000, 10_000),
    ],
)
def test_deadline_follows_effective_level(settings, level, reshaped, wall, expected):
    settings.EXACT_ATTRIBUTE_DETAIL_SQL_LEVEL = level
    settings.EXACT_ATTRIBUTE_DETAIL_RESHAPED_TIMEOUT_MS = reshaped
    settings.GRAPH_BACKGROUND_WALL_MS = wall
    executor = _FlaggedExecutor([])
    _read(executor)
    assert executor.calls[0][2]["timeout_ms"] == expected


def test_production_executor_is_not_an_application_read(monkeypatch):
    seen = []

    class _Recording:
        def __init__(self, *args, **kwargs):
            seen.append((args, kwargs))
            self.client = None

        def execute(self, query, params, **kwargs):
            return AttributeQueryPage([], 1.0)

    monkeypatch.setattr(detail_module, "V2AttributeQueryExecutor", _Recording)
    read_exact_attribute_detail(
        project_id=PROJECT_ID, attribute_key="latency.score", window_end=NOW
    )
    assert len(seen) == 1
    args, kwargs = seen[0]
    assert args == ()
    assert kwargs.get("application_read", False) is False
