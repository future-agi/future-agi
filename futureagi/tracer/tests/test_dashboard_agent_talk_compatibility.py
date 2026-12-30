"""Offline compiler contracts, not SQL execution or complete voice UI parity."""

import re
from copy import deepcopy

import pytest

from tracer.services.trajectdb.query_builders.dashboard import (
    DashboardQueryBuilder,
    InvalidMetricCombinationError,
)
from tracer.services.trajectdb.query_builders.simulation_dashboard import (
    SimulationQueryBuilder,
)
from tracer.services.property_catalog.source_adapters import (
    canonical_system_definitions,
    definition_metric,
)
from tracer.services.trajectdb.query_builders.dashboard import DashboardQueryBuilderV2
from tracer.utils.property_registry import (
    parse_property_registry_id,
    validate_property_metric_binding,
)

pytestmark = pytest.mark.unit
NAME = "agent_talk_percentage"
IDENTITY = "system_attribute:traces:agent_talk_percentage"
PROJECT = "11111111-1111-4111-8111-111111111111"
SIBLING = "22222222-2222-4222-8222-222222222222"
FOREIGN = "33333333-3333-4333-8333-333333333333"


@pytest.fixture(
    params=[DashboardQueryBuilder, DashboardQueryBuilderV2], ids=["legacy", "v2"]
)
def builder(request):
    return request.param


@pytest.fixture(
    params=[(PROJECT,), (PROJECT, SIBLING)], ids=["fixed", "authorized-projects"]
)
def config(request):
    # The caller authorizes this finite project set; the compiler must preserve it.
    return {
        "project_ids": list(request.param),
        "granularity": "day",
        "time_range": {
            "custom_start": "2026-09-01T00:00:00Z",
            "custom_end": "2026-09-02T00:00:00Z",
        },
        "filters": [],
        "breakdowns": [],
    }


def _metric(name=NAME, aggregation="avg", source="traces"):
    definition = next(
        item
        for item in canonical_system_definitions()
        if item.primary_source == source and item.name == name
    )
    catalog = definition_metric(definition)
    identity = f"system_attribute:{source}:{name}"
    assert catalog["property_id"] == identity
    assert parse_property_registry_id(identity)["metric_name"] == name
    assert catalog["role"] == "metric"
    validate_property_metric_binding(
        identity, metric_name=name, metric_type="system_metric", source=source
    )
    return {
        "id": name,
        "name": name,
        "display_name": catalog["display_name"],
        "property_id": identity,
        "type": "system_metric",
        "source": source,
        "aggregation": aggregation,
    }


def _build(builder, metric, config):
    before = deepcopy((metric, config))
    instance = builder(config)
    sql, params = instance.build_metric_query(metric)
    assert (metric, config) == before
    assert set(re.findall(r"%\((\w+)\)s", sql)) <= params.keys()
    assert "project_id IN %(project_ids)s" in sql
    assert params["project_ids"] == config["project_ids"]
    assert FOREIGN not in str(params) and FOREIGN not in sql
    assert "start_time >= %(start_date)s" in sql
    assert "start_time < %(end_date)s" in sql
    deleted = (
        "is_deleted" if builder is DashboardQueryBuilderV2 else "_peerdb_is_deleted"
    )
    assert f"{deleted} = 0" in sql
    return instance, sql, params


@pytest.mark.parametrize("source", ["datasets", "simulation"])
def test_trace_agent_talk_identity_does_not_bind_other_sources(source):
    with pytest.raises(ValueError, match="not compatible with source"):
        validate_property_metric_binding(
            IDENTITY, metric_name=NAME, metric_type="system_metric", source=source
        )


def test_legacy_raw_ratio_is_not_promoted_to_catalog_system_metric(builder, config):
    metric = _metric()
    metric.update(
        id="call.talk_ratio",
        name="call.talk_ratio",
        property_id="system_attribute:traces:call.talk_ratio",
    )
    with pytest.raises(
        InvalidMetricCombinationError, match="Unsupported cataloged system metric"
    ):
        builder(config).build_metric_query(metric)


def test_simulation_talk_ratio_retains_its_separate_formula(config):
    metric = _metric("talk_ratio", source="simulation")
    sql, _ = SimulationQueryBuilder(config).build_metric_query(metric)
    assert metric["property_id"] == "system_attribute:simulation:talk_ratio"
    assert (
        "avg(if(talk_ratio IS NULL OR talk_ratio <= 0, CAST(NULL, 'Nullable(Float64)'), (talk_ratio / (talk_ratio + 1)) * 100)) AS value"
        in sql
    )
    assert "isFinite" not in sql and "call.talk_ratio" not in sql
