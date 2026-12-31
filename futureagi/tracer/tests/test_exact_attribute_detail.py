"""Exact attribute-detail latest-state and result-shape regressions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.serializers.dashboard import DashboardFilterValuesQuerySerializer
from tracer.serializers.span_attributes import SpanAttributeDetailResponseSerializer
from tracer.services.trajectdb import exact_attribute_detail as detail_module
from tracer.services.trajectdb.attribute_reads import (
    AttributeQueryPage,
    V2AttributeQueryExecutor,
)
from tracer.services.trajectdb.exact_attribute_detail import read_exact_attribute_detail
from tracer.tests._tdb_seed import seed_spans

PROJECT_ID = "c4de3065-12b5-488c-a814-aa1c8e3f856f"
NOW = datetime(2026, 8, 6, 12, 0, tzinfo=UTC)


class _TimedExecutor(V2AttributeQueryExecutor):
    """The production executor, with the time each statement was given."""

    def __init__(self):
        super().__init__()
        self.timeouts = []

    def execute(self, query, params, **kwargs):
        self.timeouts.append(kwargs["timeout_ms"])
        return super().execute(query, params, **kwargs)


def _seed(key, values, project_id=None):
    """Spans of one project, each with this value of the key. A pair is a span
    stored twice, whose later state holds the second value; None is no value."""
    project_id = project_id or str(uuid4())
    spans = []
    for value in values:
        span = {
            "id": uuid4().hex[:16],
            "project_id": project_id,
            "trace_id": str(uuid4()),
            "name": "turn",
            "observation_type": "llm",
            "start_time": NOW - timedelta(days=1),
            "end_time": NOW,
        }
        states = value if isinstance(value, tuple) else (value,)
        for number, state in enumerate(states):
            spans.append(
                {
                    **span,
                    "updated_at": NOW + timedelta(seconds=number),
                    "span_attributes": {} if state is None else {key: state},
                }
            )
    seed_spans(spans)
    return project_id


def _read(project_id, key, executor=None):
    return read_exact_attribute_detail(
        project_id=project_id, attribute_key=key, executor=executor, window_end=NOW
    )


@pytest.mark.integration
def test_exact_detail_empty_result_is_complete_and_not_sampled():
    key = "removed.by.latest.version"
    project = _seed(key, [("old", None)])
    # The key is another project's, too.
    _seed(key, ["theirs"])

    payload = _read(project, key)

    assert payload["type"] is None
    assert payload["count"] == 0
    assert payload["unique_values"] == 0
    assert payload["top_values"] == []
    assert payload["query_complete"] is True
    assert payload["query_status"] == "complete"
    assert payload["query_sampled"] is False


@pytest.mark.integration
def test_exact_detail_dominant_type_is_deterministic():
    payload = _read(_seed("mixed", [True, "true", True, "true"]), "mixed")

    assert payload["type"] == "string"
    assert payload["count"] == 4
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


@pytest.mark.integration
def test_exact_detail_total_and_percentages_use_distinct_physical_spans():
    """A span stored twice is one span, under the type of its latest state."""
    key = "mixed.storage"

    payload = _read(_seed(key, [(1.0, "1"), "1", 1.0]), key)

    assert payload["count"] == 3
    assert payload["types"] == [
        {"type": "string", "count": 2, "unique_values": 1},
        {"type": "number", "count": 1, "unique_values": 1},
    ]
    assert [(row["value"], row["percentage"]) for row in payload["top_values"]] == [
        ("1", pytest.approx(200 / 3)),
        (1.0, pytest.approx(100 / 3)),
    ]


@pytest.mark.integration
def test_exact_detail_of_a_number_has_its_statistics():
    payload = _read(_seed("score", [10, 10, 10, 20, 20]), "score")

    assert payload["type"] == "number"
    assert payload["stats"] == {
        "min": 10,
        "max": 20,
        "avg": 14,
        "p50": 10,
        "p95": 20,
    }
    assert [(row["value"], row["count"]) for row in payload["top_values"]] == [
        (10, 3),
        (20, 2),
    ]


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


@pytest.mark.integration
def test_the_statements_of_one_read_share_one_deadline():
    executor = _TimedExecutor()
    project = _seed("latency.score", [1, 2])

    payload = _read(project, "latency.score", executor)

    assert len(executor.timeouts) == payload["query_count"] > 1
    assert executor.timeouts[0] <= detail_module.EXACT_ATTRIBUTE_DETAIL_QUERY_TIMEOUT_MS
    assert executor.timeouts == sorted(executor.timeouts, reverse=True)
    assert executor.timeouts[-1] < executor.timeouts[0]


def test_production_executor_is_not_an_application_read(monkeypatch):
    seen = []

    class _Recording:
        def __init__(self, *args, **kwargs):
            seen.append((args, kwargs))
            self.client = None

        def execute(self, query, params, **kwargs):
            return AttributeQueryPage([{"n": 0}], 1.0)

    monkeypatch.setattr(detail_module, "V2AttributeQueryExecutor", _Recording)
    read_exact_attribute_detail(
        project_id=PROJECT_ID, attribute_key="latency.score", window_end=NOW
    )
    assert len(seen) == 1
    args, kwargs = seen[0]
    assert args == ()
    assert kwargs.get("application_read", False) is False
