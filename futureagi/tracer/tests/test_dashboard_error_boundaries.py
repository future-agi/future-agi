"""Regression coverage for the dashboard's analytics error boundaries."""

import json
import re
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.serializers.dashboard import DashboardQuerySerializer
from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
    DashboardQueryBuilder,
)
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE
from tracer.views.dashboard import (
    DashboardReadQuerySerializer,
    DashboardViewSet,
    DashboardWidgetViewSet,
    ReservedDashboardQueryError,
    _canonicalize_persisted_dashboard_query_filters_for_read,
    _normalize_dashboard_query_filters,
    _refuse_reserved_dashboard_query,
)


@pytest.fixture
def dashboard(db, workspace, user):
    return Dashboard.objects.create(
        workspace=workspace,
        name="Boundary Dashboard",
        created_by=user,
        updated_by=user,
    )


@pytest.fixture
def dashboard_widget(db, dashboard, user):
    return DashboardWidget.objects.create(
        dashboard=dashboard,
        name="Boundary Widget",
        position=0,
        width=6,
        height=4,
        query_config={
            "project_ids": [str(uuid.uuid4())],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        },
        chart_config={"chart_type": "line"},
        created_by=user,
    )


def _trace_query(project_id):
    return {
        "project_ids": [str(project_id)],
        "granularity": "day",
        "time_range": {"preset": "7D"},
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
    }


def _cold_dashboard_cache_miss(_namespace, _identity, **kwargs):
    """Model the cache-only probe state returned before any refresh is queued."""

    payload = dict(kwargs["pending_payload"])
    payload.update(query_refreshing=False, query_refresh_failed=False)
    return payload


def _legacy_filtered_trace_query(project_id):
    """Exact shape persisted by dashboard d0d98a25 before canonical filters."""

    return {
        "project_ids": [str(project_id)],
        "granularity": "day",
        "time_range": {"preset": "30D"},
        "filters": [
            {
                "value": "32",
                "source": "traces",
                "operator": "equal_to",
                "metric_name": "error_rate",
                "metric_type": "system_metric",
            }
        ],
        "metrics": [
            {
                "id": "error_rate",
                "name": "error_rate",
                "type": "system_metric",
                "source": "traces",
                "aggregation": "count",
                "filters": [
                    {
                        "value": "32",
                        "source": "traces",
                        "operator": "equal_to",
                        "metric_name": "input_tokens",
                        "metric_type": "system_metric",
                    }
                ],
            }
        ],
        "breakdowns": [],
    }


def _canonical_filtered_trace_query(project_id):
    query = _legacy_filtered_trace_query(project_id)
    query["filters"] = [
        {
            "column_id": "error_rate",
            "source": "traces",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "32",
                "col_type": "SYSTEM_METRIC",
            },
        }
    ]
    query["metrics"][0]["filters"] = [
        {
            "column_id": "input_tokens",
            "source": "traces",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "32",
                "col_type": "SYSTEM_METRIC",
            },
        }
    ]
    return query


def _legacy_numeric_operator_query(project_id):
    query = _legacy_filtered_trace_query(project_id)
    query["filters"][0].pop("value")
    query["filters"][0]["operator"] = "is_numeric"
    query["metrics"][0]["filters"][0].pop("value")
    query["metrics"][0]["filters"][0]["operator"] = "is_not_numeric"
    return query


def _canonical_numeric_operator_query(project_id):
    query = _legacy_filtered_trace_query(project_id)
    query["filters"] = [
        {
            "column_id": "error_rate",
            "source": "traces",
            "filter_config": {
                "filter_type": "number",
                "filter_op": "not_equals",
                "filter_value": 0,
                "col_type": "SYSTEM_METRIC",
            },
        }
    ]
    query["metrics"][0]["filters"] = [
        {
            "column_id": "input_tokens",
            "source": "traces",
            "filter_config": {
                "filter_type": "number",
                "filter_op": "equals",
                "filter_value": 0,
                "col_type": "SYSTEM_METRIC",
            },
        }
    ]
    return query


@pytest.mark.parametrize(
    "operator, predicate",
    [
        ("in", r"(WHERE|AND) \(ifNull\((s\.r\d+|status), ''\)\) IN \{v_4:Array"),
        (
            "not_in",
            r"(WHERE|AND) NOT \(\(ifNull\((s\.r\d+|status), ''\)\) IN \{v_4:Array",
        ),
    ],
)
def test_global_scalar_membership_matches_singleton_list(operator, predicate):
    query = _trace_query(uuid.uuid4())
    query["metrics"].append({"name": "error_rate", "type": "system_metric"})
    config = {
        "filter_type": "text",
        "filter_op": operator,
        "filter_value": "OK",
        "col_type": "SYSTEM_METRIC",
    }
    query["filters"] = [{"column_id": "status", "filter_config": config}]
    assert not DashboardQuerySerializer(data=query).is_valid()
    scalar = DashboardReadQuerySerializer(data=query)
    assert scalar.is_valid(), scalar.errors
    assert config["filter_value"] == "OK"

    query["filters"] = [
        {"column_id": "status", "filter_config": {**config, "filter_value": ["OK"]}}
    ]
    singleton = DashboardReadQuerySerializer(data=query)
    assert singleton.is_valid(), singleton.errors
    assert scalar.validated_data == singleton.validated_data
    builder = DashboardQueryBuilder(
        _normalize_dashboard_query_filters(scalar.validated_data)
    )
    assert len(builder.metrics) == 2
    for metric in builder.metrics:
        sql, params = builder.build_metric_query(metric)
        assert re.search(predicate, sql)
        assert params["v_4"] == ["OK"]


def _malformed_dashboard_collection_query(project_id, location, malformed_value):
    query = _trace_query(project_id)
    if location == "filters":
        query["filters"] = malformed_value
    elif location == "metrics":
        query["metrics"] = malformed_value
    else:
        query["metrics"][0]["filters"] = malformed_value
    return query


_MALFORMED_DASHBOARD_COLLECTION_VALUES = (
    None,
    {"private-internal-value": "must-not-leak"},
    "private-internal-value",
    17,
)


@pytest.mark.parametrize(
    "location",
    ("filters", "metrics", "metric_filters"),
)
@pytest.mark.parametrize(
    "malformed_value",
    _MALFORMED_DASHBOARD_COLLECTION_VALUES,
    ids=("null", "object", "string", "number"),
)
def test_dashboard_read_canonicalizer_preserves_malformed_collection_for_validation(
    location,
    malformed_value,
):
    query = _malformed_dashboard_collection_query(
        uuid.uuid4(), location, malformed_value
    )
    before = json.dumps(query, sort_keys=True)

    restored = _canonicalize_persisted_dashboard_query_filters_for_read(query)

    assert json.dumps(query, sort_keys=True) == before
    if location == "filters":
        assert restored["filters"] == malformed_value
    elif location == "metrics":
        assert restored["metrics"] == malformed_value
    else:
        assert restored["metrics"][0]["filters"] == malformed_value


@pytest.mark.parametrize(
    "location",
    ("filters", "metrics", "metric_filters"),
)
@pytest.mark.parametrize(
    "malformed_value",
    _MALFORMED_DASHBOARD_COLLECTION_VALUES,
    ids=("null", "object", "string", "number"),
)
def test_dashboard_read_serializer_rejects_malformed_collections_without_exception(
    location,
    malformed_value,
):
    query = _malformed_dashboard_collection_query(
        uuid.uuid4(), location, malformed_value
    )

    serializer = DashboardReadQuerySerializer(data=query)

    assert not serializer.is_valid()
    errors = json.dumps(serializer.errors).lower()
    assert "expected a list" in errors
    assert "private-internal-value" not in errors


@pytest.mark.django_db
@pytest.mark.parametrize(
    "location",
    ("filters", "metrics", "metric_filters"),
)
@pytest.mark.parametrize(
    "malformed_value",
    _MALFORMED_DASHBOARD_COLLECTION_VALUES,
    ids=("null", "object", "string", "number"),
)
def test_dashboard_query_rejects_malformed_collections_as_sanitized_400(
    auth_client,
    observe_project,
    location,
    malformed_value,
):
    query = _malformed_dashboard_collection_query(
        observe_project.id, location, malformed_value
    )

    with patch(
        "tracer.views.dashboard.read_or_schedule_exact_snapshot",
        side_effect=AssertionError("validation must stop before dashboard execution"),
    ):
        response = auth_client.post(
            "/tracer/dashboard/query/",
            query,
            format="json",
        )

    assert response.status_code == 400
    payload = json.dumps(response.json()).lower()
    assert response.json()["type"] == "validation_error"
    assert response.json()["code"] == "invalid"
    assert "expected a list" in payload
    assert "private-internal-value" not in payload
    assert "typeerror" not in payload
    assert "traceback" not in payload
    assert "internal server" not in payload


@pytest.mark.parametrize(
    "query_factory",
    (_legacy_filtered_trace_query, _canonical_filtered_trace_query),
    ids=("legacy-flattened", "current-canonical"),
)
def test_persisted_dashboard_filter_read_normalization_is_semantically_identical(
    query_factory,
):
    project_id = uuid.uuid4()
    query = query_factory(project_id)

    restored = _canonicalize_persisted_dashboard_query_filters_for_read(query)

    assert restored["filters"] == _canonical_filtered_trace_query(project_id)["filters"]
    assert (
        restored["metrics"][0]["filters"]
        == _canonical_filtered_trace_query(project_id)["metrics"][0]["filters"]
    )
    # Read compatibility must never rewrite the model's in-memory JSON value.
    assert query == query_factory(project_id)


def test_legacy_numeric_operators_normalize_without_mutating_persisted_query():
    project_id = uuid.uuid4()
    legacy_query = _legacy_numeric_operator_query(project_id)

    restored = _canonicalize_persisted_dashboard_query_filters_for_read(legacy_query)

    current_query = _canonical_numeric_operator_query(project_id)
    assert restored["filters"] == current_query["filters"]
    assert restored["metrics"][0]["filters"] == current_query["metrics"][0]["filters"]
    assert legacy_query == _legacy_numeric_operator_query(project_id)


def test_invalid_persisted_dashboard_filter_error_is_sanitized():
    query = _trace_query(uuid.uuid4())
    query["filters"] = [{"operator": "equal_to", "value": "private-value"}]

    response = DashboardWidgetViewSet()._execute_ch_query_config(
        query,
        SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4()),
    )

    assert response.status_code == 400
    payload = json.dumps(response.data)
    assert "private-value" not in payload
    assert "ErrorDetail" not in payload
    assert "Missing filter item keys" not in payload
    assert "Dashboard query configuration is invalid" in payload


DIRECT_WRITE_ROUTING_CONFIGS = (
    pytest.param({}, id="routing-missing"),
    pytest.param(
        {"QUERY_TYPES_DISABLED": "dashboard"},
        id="routing-disabled",
    ),
    pytest.param(
        {
            "QUERY_TYPES_V2_ONLY": "trace_list",
            "QUERY_TYPES_SHADOW": "dashboard",
        },
        id="routing-misconfigured-shadow",
    ),
)


SKILL_EVIDENCE_KEY = "fi.skill.files_read.name"


def _skill_evidence_dashboard_query(project_id, shape):
    """A dashboard query that groups or filters on a skill file-read key."""

    query = _trace_query(project_id)
    if shape == "breakdown":
        query["breakdowns"] = [
            {
                "name": SKILL_EVIDENCE_KEY,
                "type": "custom_attribute",
                "attribute_type": "string",
                "source": "traces",
            }
        ]
    else:
        query["filters"] = [
            {
                "column_id": SKILL_EVIDENCE_KEY,
                "source": "traces",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "text",
                    "filter_op": shape,
                    "filter_value": "/Users/a",
                },
            }
        ]
    return query


SKILL_EVIDENCE_LABEL = "/Users/a/private/skills/SKILL.md"
SKILL_EVIDENCE_NEIGHBOUR_KEY = "fi.skill.files_read_count"


def _dashboard_query_naming_key(project_id, shape, key):
    """A dashboard query that groups, filters or measures on attribute ``key``."""

    query = _trace_query(project_id)
    attribute_filter = {
        "column_id": key,
        "source": "traces",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "starts_with",
            "filter_value": "/Users/a",
        },
    }
    if shape == "breakdown":
        query["breakdowns"] = [
            {
                "name": key,
                "type": "custom_attribute",
                "attribute_type": "string",
                "source": "traces",
            }
        ]
    elif shape == "filter":
        query["filters"] = [attribute_filter]
    elif shape == "metric_filter":
        query["metrics"][0]["filters"] = [attribute_filter]
    else:
        query["metrics"] = [
            {
                "id": "attribute",
                "name": key,
                "type": "custom_attribute",
                "attribute_key": key,
                "attribute_type": "number",
                "aggregation": "avg",
            }
        ]
    return query


def _completed_dashboard_snapshot(label):
    return {
        "metrics": [
            {
                "id": "latency",
                "series": [
                    {
                        "time": "2026-08-01T00:00:00+00:00",
                        "value": 123.0,
                        "label": label,
                    }
                ],
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
            }
        ],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        "query_exact": False,
        "query_provenance": "exact_snapshot",
        "query_cached": True,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "shape", ("breakdown", "filter", "metric_filter", "metric_attribute_key")
)
def test_warm_snapshot_for_skill_evidence_key_is_refused_not_served(
    shape,
    auth_client,
    observe_project,
):
    # A snapshot computed before the keys were refused still holds the stored
    # evidence values as series labels. It must not be answered, and nothing
    # may be read from or scheduled on the cache for the request.
    warm = _completed_dashboard_snapshot(SKILL_EVIDENCE_LABEL)
    with (
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            return_value=warm,
        ) as snapshot_read,
        patch("tracer.views.dashboard.DashboardQueryBuilder") as v2_builder,
    ):
        response = auth_client.post(
            "/tracer/dashboard/query/",
            _dashboard_query_naming_key(observe_project.id, shape, SKILL_EVIDENCE_KEY),
            format="json",
        )

    assert response.status_code == 400
    payload = json.dumps(response.json())
    assert RESERVED_KEY_MESSAGE in payload
    assert SKILL_EVIDENCE_LABEL not in payload
    snapshot_read.assert_not_called()
    v2_builder.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("shape", ("breakdown", "filter"))
def test_warm_snapshot_for_neighbour_of_skill_evidence_key_is_still_served(
    shape,
    auth_client,
    observe_project,
):
    warm = _completed_dashboard_snapshot("neighbour")
    with patch(
        "tracer.views.dashboard.read_or_schedule_exact_snapshot",
        return_value=warm,
    ) as snapshot_read:
        response = auth_client.post(
            "/tracer/dashboard/query/",
            _dashboard_query_naming_key(
                observe_project.id, shape, SKILL_EVIDENCE_NEIGHBOUR_KEY
            ),
            format="json",
        )

    assert response.status_code == 200
    assert response.json()["result"]["query_status"] == "complete"
    snapshot_read.assert_called_once()


@pytest.mark.parametrize(
    "query_config",
    [
        {"breakdowns": [{"name": "fi.skill.files_read.path"}]},
        {"breakdowns": [{"name": "x", "attribute_key": "fi.skill.files_read.name"}]},
        {"breakdowns": [{"name": "fi"}]},
        {"breakdowns": [{"name": "fi.skill"}]},
        {"filters": [{"column_id": "fi.skill.files_read.name"}]},
        {"filters": [{"columnId": "fi.skill.files_read.name"}]},
        {"filters": [{"metric_name": "fi.skill.files_read.name"}]},
        {"metrics": [{"attribute_key": "fi.skill.files_read.sha256"}]},
        {"metrics": [{"filters": [{"column_id": "fi.skill.files_read.name"}]}]},
        {"metrics": [{"filters": [{"metric_name": "fi.skill.files_read.name"}]}]},
        # An unknown system metric is read as the attribute it names.
        {"metrics": [{"name": "fi.skill.files_read.size"}]},
        {"metrics": [{"name": "fi", "type": "system_metric"}]},
        {"metrics": [{"id": "fi.skill.files_read.size", "type": "system_metric"}]},
        {"metrics": [{"name": "FI.Skill.Files_Read.size", "type": "system_metric"}]},
    ],
)
def test_dashboard_query_refusal_covers_every_key_position_and_filter_shape(
    query_config,
):
    with pytest.raises(ReservedDashboardQueryError):
        _refuse_reserved_dashboard_query(query_config)


@pytest.mark.parametrize(
    "query_config",
    [
        {},
        {"breakdowns": [{"name": SKILL_EVIDENCE_NEIGHBOUR_KEY}]},
        {"breakdowns": [{"name": "fi.skills.files_read.name"}]},
        {"filters": [{"column_id": "fi.skill.load.name"}]},
        {"metrics": [{"attribute_key": "fi.skill.files_reader"}]},
        {"metrics": [{"filters": [{"column_id": "latency"}]}]},
        {"metrics": [{"name": "latency", "type": "system_metric"}]},
        {"metrics": [{"name": SKILL_EVIDENCE_NEIGHBOUR_KEY}]},
        # Eval and annotation metric names are identifiers, not attribute keys.
        {"metrics": [{"name": "fi", "type": "eval_metric"}]},
        {"metrics": [{"name": "fi.skill", "type": "annotation_metric"}]},
    ],
)
def test_dashboard_query_refusal_leaves_neighbouring_keys_alone(query_config):
    _refuse_reserved_dashboard_query(query_config)


def test_metric_query_programming_defect_propagates():
    builder = MagicMock()
    metric = {"name": "latency"}
    builder.metrics = [metric]
    builder.metric_info.return_value = {"name": "latency"}
    builder.build_metric_query.return_value = ("SELECT broken", {})

    def fail(_sql, _params):
        raise RuntimeError("dashboard compiler invariant")

    with pytest.raises(RuntimeError, match="compiler invariant"):
        DashboardViewSet._run_metric_queries(builder, "traces", fail)


