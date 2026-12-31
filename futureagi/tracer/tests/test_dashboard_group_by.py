"""Group-by serializer, query builder, scoping, and SQL-shape contracts."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.serializers.dashboard import DashboardQuerySerializer
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    DashboardQueryBuilder,
)
from tracer.services.trajectdb.query_builders.why_events import to_ns
from tracer.tests._tdb_doubles import query_result
from tracer.tests._tdb_seed import seed_spans

PROJECT = "11111111-1111-4111-8111-111111111111"
ORG = "22222222-2222-4222-8222-222222222222"
WORKSPACE = "33333333-3333-4333-8333-333333333333"


def config(key="customer.tier", kind="attribute", limit=2):
    return {
        "project_ids": [PROJECT],
        "time_range": {
            "custom_start": "2026-09-10T00:00:00Z",
            "custom_end": "2026-09-11T00:00:00Z",
        },
        "granularity": "hour",
        "metrics": [{"name": "latency", "type": "system_metric", "aggregation": "avg"}],
        "group_by": {"type": kind, "key": key, "limit": limit},
    }


def test_group_by_accepts_exact_opaque_key_and_normalizes_breakdown():
    key = " customer'] OR 1=1 -- "
    serializer = DashboardQuerySerializer(data=config(key))
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["group_by"]["key"] == key
    assert serializer.validated_data["breakdowns"][0]["name"] == key


@pytest.mark.parametrize(
    "group",
    [
        {"type": "attribute", "key": "x", "limit": 0},
        {"type": "attribute", "key": "x", "limit": 11},
        {"type": "attribute", "key": "", "limit": 2},
        {"type": "table", "key": "x", "limit": 2},
        {"type": "tag", "key": "not-tags", "limit": 2},
    ],
)
def test_group_by_rejects_invalid_contract(group):
    payload = config()
    payload["group_by"] = group
    serializer = DashboardQuerySerializer(data=payload)
    assert not serializer.is_valid()
    assert "group_by" in serializer.errors


AT = datetime(2026, 9, 10, 6, tzinfo=UTC)
# The two values with the most spans, and three spans of values below them.
TIERS = (
    ("gold", (10, 20, 60)),
    ("silver", (100, 200)),
    ("bronze", (1000,)),
    ("iron", (3000,)),
)


def seed_tiers(project, kind, key, *, at=AT, tiers=TIERS):
    """One span per latency (ms), holding its tier as the tag or attribute."""
    seed_spans(
        {
            "id": uuid4().hex[:16],
            "project_id": project,
            "trace_id": str(uuid4()),
            "observation_type": "llm",
            "start_time": at,
            "end_time": at + timedelta(milliseconds=ms),
            "span_attributes": {"score": ms, **({} if kind == "tag" else {key: tier})},
            "tags": [tier] if kind == "tag" else [],
        }
        for tier, latencies in tiers
        for ms in latencies
    )


def grouped_values(payload, metric):
    builder = DashboardQueryBuilder(payload)
    sql, params = builder.build_metric_query(metric)
    rows = get_trajectdb_client().query(sql, params).as_dicts()
    assert {row["time_bucket"] for row in rows} == {to_ns(AT)}
    return sql, params, {row["breakdown_value"]: row["value"] for row in rows}


def grouped_payload(kind, key, **changes):
    serializer = DashboardQuerySerializer(data={**config(key, kind), **changes})
    assert serializer.is_valid(), serializer.errors
    return {
        **serializer.validated_data,
        "organization_id": ORG,
        "workspace_id": WORKSPACE,
    }


@pytest.mark.integration
@pytest.mark.parametrize(
    "kind,key",
    [
        ("attribute", "customer.tier"),
        ("attribute", "key'] OR 1=1 --"),
        ("tag", "tag"),
    ],
)
def test_group_by_reads_bound_scoped_top_values(kind, key):
    project, other = str(uuid4()), str(uuid4())
    seed_tiers(project, kind, key)
    # Neither another project's spans nor those outside the window count.
    seed_tiers(other, kind, key, tiers=(("foreign", (9, 9, 9, 9)),))
    seed_tiers(project, kind, key, at=AT + timedelta(days=2))
    payload = grouped_payload(kind, key, project_ids=[project])
    before = deepcopy(payload)

    sql, params, values = grouped_values(payload, payload["metrics"][0])

    # Other is the average of its spans, not of the averages of its values.
    assert values == {"value:gold": 30.0, "value:silver": 150.0, "other": 2000.0}
    assert project in repr(params) and other not in repr(params)
    if kind == "attribute":
        assert key not in sql
        assert key in params.values()
    assert payload == before


@pytest.mark.parametrize(
    "time_range,granularity,expected_error_field",
    [
        (
            {
                "custom_start": "2020-01-01T00:00:00Z",
                "custom_end": "2026-01-01T00:00:00Z",
            },
            "day",
            "group_by",
        ),
        (
            {
                "custom_start": "2026-09-11T00:00:00Z",
                "custom_end": "2026-09-10T00:00:00Z",
            },
            "day",
            "time_range",
        ),
        ({"preset": "12M"}, "minute", "group_by"),
    ],
)
def test_group_by_bounds_window_before_catalog_or_bucket_allocation(
    time_range, granularity, expected_error_field
):
    payload = config()
    payload.update(time_range=time_range, granularity=granularity)
    serializer = DashboardQuerySerializer(data=payload)
    assert not serializer.is_valid()
    assert expected_error_field in serializer.errors


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["attribute", "tag"])
def test_group_by_custom_metric_uses_raw_other_aggregation(kind):
    key = "customer.tier" if kind == "attribute" else "tag"
    project = str(uuid4())
    # Below the top two, twenty spans of one value and one of another: the
    # 95th percentile of all of them is 5, that of the two percentiles 900.
    seed_tiers(
        project,
        kind,
        key,
        tiers=(
            ("gold", tuple(range(1, 41))),
            ("silver", tuple(range(1, 31))),
            ("bronze", (5,) * 20),
            ("iron", (900,)),
        ),
    )
    metric = {
        "name": "score",
        "attribute_key": "score",
        "attribute_type": "number",
        "type": "custom_attribute",
        "aggregation": "p95",
    }
    payload = grouped_payload(kind, key, project_ids=[project], metrics=[metric])

    sql, params, values = grouped_values(payload, payload["metrics"][0])

    assert set(values) == {"value:gold", "value:silver", "other"}
    assert values["other"] == 5.0
    assert "score" in params.values() and "'score'" not in sql


def test_group_by_formats_all_top_values_and_other_without_recapping(settings):
    settings.DASHBOARD_BREAKDOWN_MAX_SERIES = 1
    payload = config()
    payload["organization_id"] = ORG
    payload["workspace_id"] = WORKSPACE
    builder = DashboardQueryBuilder(payload)
    ts = datetime(2026, 9, 10, tzinfo=UTC)
    rows = [
        {"time_bucket": ts, "breakdown_value": "value:gold", "value": 10},
        {"time_bucket": ts, "breakdown_value": "value:other", "value": 20},
        {"time_bucket": ts, "breakdown_value": "other", "value": 25},
    ]
    metric = builder.format_results([(payload["metrics"][0], rows)])["metrics"][0]
    # Ranked largest first; the synthetic Other goes last even when larger.
    assert [s["name"] for s in metric["series"]] == ["other (value)", "gold", "other"]
    assert [s["data"][0]["value"] for s in metric["series"]] == [20, 10, 25]
    assert metric["series_truncated"] is False


@pytest.mark.django_db
def test_group_by_catalog_binding_is_exact_and_scoped(workspace, organization):
    from tracer.services.dashboard_group_by import bind_dashboard_group_by

    project = Project.objects.create(
        name="Grouped",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    payload = config("key'] OR 1=1 --")
    payload.update(
        project_ids=[str(project.id)],
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )
    executor = Mock()
    executor.execute.return_value = query_result([{"attribute_type": "number"}])
    result = bind_dashboard_group_by(payload, executor=executor)
    assert result["breakdowns"][0]["attribute_type"] == "number"
    sql, params = executor.execute.call_args.args[:2]
    assert params["group_by_key"] == payload["group_by"]["key"]
    assert params["organization_id"] == str(organization.id)
    assert params["workspace_id"] == str(workspace.id)
    assert params["project_ids"] == [str(project.id)]
    assert payload["group_by"]["key"] not in sql
    # A key the catalog does not hold, or holds with two types.
    for types in ((), ("number", "string")):
        rows = [{"attribute_type": one} for one in types]
        executor.execute.return_value = query_result(rows)
        with pytest.raises(ValueError, match="catalog"):
            bind_dashboard_group_by(payload, executor=executor)


@pytest.mark.django_db
def test_group_by_cannot_expand_requested_project_scope(workspace, organization):
    from tracer.views.dashboard import (
        DashboardQueryScopeError,
        _materialize_dashboard_query_scope,
    )

    project = Project.objects.create(
        name="Allowed",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    payload = config()
    with pytest.raises(DashboardQueryScopeError):
        _materialize_dashboard_query_scope(
            payload,
            workspace,
            trace_metrics=payload["metrics"],
            dataset_metrics=[],
        )
    payload["project_ids"] = [str(project.id)]
    scoped = _materialize_dashboard_query_scope(
        payload,
        workspace,
        trace_metrics=payload["metrics"],
        dataset_metrics=[],
    )
    assert scoped["project_ids"] == [str(project.id)]
    assert scoped["group_by"] == payload["group_by"]


@pytest.mark.django_db
def test_group_by_foreign_workspace_rejected_before_catalog(
    workspace, organization, user
):
    from accounts.models.workspace import Workspace
    from tracer.views.dashboard import DashboardWidgetViewSet

    foreign_workspace = Workspace.objects.create(
        name="Other workspace", organization=organization, created_by=user
    )
    foreign_project = Project.objects.create(
        name="Foreign",
        organization=organization,
        workspace=foreign_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    payload = config()
    payload["project_ids"] = [str(foreign_project.id)]
    with patch("tracer.services.dashboard_group_by.bind_dashboard_group_by") as bind:
        response = DashboardWidgetViewSet()._execute_ch_query_config(payload, workspace)
    assert response.status_code == 400
    bind.assert_not_called()


