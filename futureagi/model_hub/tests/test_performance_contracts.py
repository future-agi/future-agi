import re
import uuid

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models import DatasetProperties
from model_hub.models.ai_model import AIModel
from model_hub.models.metric import Metric
from model_hub.models.performance_report import PerformanceReport
from model_hub.serializers.contracts import (
    PerformanceExportRequestSerializer,
    PerformanceQueryRequestSerializer,
    PerformanceTagDistributionRequestSerializer,
)
from model_hub.utils import performance_ch
from model_hub.utils.performance_ch import PerformanceFilterError
from tfc.utils.types import Environments


def _performance_filter():
    return {
        "type": "property",
        "datatype": "string",
        "operator": "equal",
        "values": ["vip"],
        "key": "customer_tier",
        "key_id": "",
    }


def _performance_dataset(metric_id=None):
    return {
        "environment": "Production",
        "version": "v1",
        "metric_id": str(metric_id or uuid.uuid4()),
        "filters": [_performance_filter()],
    }


def _performance_query_payload(metric_id):
    return {
        "datasets": [_performance_dataset(metric_id)],
        "filters": [_performance_filter()],
        "breakdown": [],
        "agg_by": "daily",
        "start_date": "2026-01-01 00:00:00",
        "end_date": "2026-01-02 00:00:00",
    }


def _performance_detail_payload(metric_id):
    return {
        "dataset": _performance_dataset(metric_id),
        "filters": [_performance_filter()],
        "page": 1,
        "start_date": "2026-01-01 00:00:00",
        "end_date": "2026-01-02 00:00:00",
    }


def _performance_tag_payload(metric_id):
    return {
        "dataset": _performance_dataset(metric_id),
        "filters": [_performance_filter()],
        "agg_by": "daily",
        "start_date": "2026-01-01 00:00:00",
        "end_date": "2026-01-02 00:00:00",
        "graph_type": "all",
    }


def _performance_report_payload(metric_id, name="Daily quality"):
    return {
        "name": name,
        "datasets": [_performance_dataset(metric_id)],
        "filters": [_performance_filter()],
        "breakdown": [],
        "aggregation": "daily",
        "start_date": "2026-01-01 00:00:00",
        "end_date": "2026-01-02 00:00:00",
    }


def _create_model(organization, workspace, name):
    return AIModel.objects.create(
        user_model_id=name,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=organization,
        workspace=workspace,
    )


def _create_metric(model, name="API quality"):
    return Metric.objects.create(
        name=name,
        text_prompt="Score the response.",
        criteria_breakdown=["Score the response."],
        model=model,
        metric_type=Metric.MetricTypes.WHOLE_USER_OUTPUT,
        evaluation_type=Metric.EvalMetricTypes.EVAL_PROMPT_TEMPLATE,
        tags=["quality:good", "quality:bad"],
    )


def _create_property(model, organization, workspace):
    return DatasetProperties.objects.create(
        model=model,
        environment="Production",
        version="v1",
        name="customer_tier",
        datatype="string",
        values=["vip", "standard"],
        explanation="Customer tier",
        organization=organization,
        workspace=workspace,
    )


def _create_report(model, organization, workspace, metric, name="Daily quality"):
    return PerformanceReport.no_workspace_objects.create(
        model=model,
        organization=organization,
        workspace=workspace,
        **_performance_report_payload(metric.id, name=name),
    )


def _other_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name=f"Performance other workspace {uuid.uuid4()}",
        organization=organization,
        is_active=True,
        created_by=user,
    )


def _stub_performance_clickhouse(monkeypatch):
    monkeypatch.setattr(
        "model_hub.views.performance.get_performance_details_query",
        lambda *args, **kwargs: [["2026-01-01 00:00:00", 1]],
    )
    monkeypatch.setattr(
        "model_hub.views.performance.calculate_performance_details",
        lambda *args, **kwargs: [],
    )
    monkeypatch.setattr(
        "model_hub.views.performance.get_all_tags_distribution",
        lambda *args, **kwargs: [["quality:good", 1]],
    )
    monkeypatch.setattr(
        "model_hub.views.performance.get_top_tags_distribution",
        lambda *args, **kwargs: [["quality:good", 1]],
    )


class TestPerformanceContracts:
    def test_performance_query_accepts_canonical_payload(self):
        serializer = PerformanceQueryRequestSerializer(
            data={
                "datasets": [_performance_dataset()],
                "filters": [_performance_filter()],
                "breakdown": [{"key": "customer_tier", "key_id": "prop-1"}],
                "agg_by": "daily",
                "start_date": "2026-01-01 00:00:00",
                "end_date": "2026-01-31 23:59:59",
            }
        )

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["datasets"][0]["metric_id"]

    def test_performance_query_rejects_top_level_camel_case_contract(self):
        serializer = PerformanceQueryRequestSerializer(
            data={
                "datasets": [_performance_dataset()],
                "filters": [],
                "breakdown": [],
                "aggBy": "daily",
                "startDate": "2026-01-01 00:00:00",
                "endDate": "2026-01-31 23:59:59",
            }
        )

        assert not serializer.is_valid()
        assert "aggBy" in serializer.errors
        assert "startDate" in serializer.errors
        assert "endDate" in serializer.errors

    def test_performance_query_rejects_nested_camel_case_contract(self):
        serializer = PerformanceQueryRequestSerializer(
            data={
                "datasets": [
                    {
                        "environment": "Production",
                        "version": "v1",
                        "metricId": str(uuid.uuid4()),
                        "filters": [
                            {
                                **_performance_filter(),
                                "keyId": "legacy",
                            }
                        ],
                    }
                ],
                "filters": [],
                "breakdown": [{"key": "customer_tier", "keyId": "prop-1"}],
                "agg_by": "daily",
                "start_date": "2026-01-01 00:00:00",
                "end_date": "2026-01-31 23:59:59",
            }
        )

        assert not serializer.is_valid()
        assert "datasets" in serializer.errors
        assert "breakdown" in serializer.errors

    def test_performance_tag_distribution_rejects_legacy_graph_type_alias(self):
        serializer = PerformanceTagDistributionRequestSerializer(
            data={
                "dataset": _performance_dataset(),
                "filters": [],
                "agg_by": "daily",
                "start_date": "2026-01-01 00:00:00",
                "end_date": "2026-01-31 23:59:59",
                "graphType": "all",
            }
        )

        assert not serializer.is_valid()
        assert "graphType" in serializer.errors

    def test_performance_export_accepts_canonical_payload(self):
        serializer = PerformanceExportRequestSerializer(
            data={
                "dataset": _performance_dataset(),
                "filters": [_performance_filter()],
                "start_date": "2026-01-01 00:00:00",
                "end_date": "2026-01-31 23:59:59",
            }
        )

        assert serializer.is_valid(), serializer.errors

    def test_performance_export_rejects_legacy_date_aliases(self):
        serializer = PerformanceExportRequestSerializer(
            data={
                "dataset": _performance_dataset(),
                "filters": [],
                "startDate": "2026-01-01 00:00:00",
                "endDate": "2026-01-31 23:59:59",
            }
        )

        assert not serializer.is_valid()
        assert "startDate" in serializer.errors
        assert "endDate" in serializer.errors


@pytest.mark.integration
@pytest.mark.api
class TestPerformanceApiContracts:
    def test_model_performance_and_report_lifecycle_are_workspace_scoped(
        self, auth_client, organization, workspace, monkeypatch
    ):
        _stub_performance_clickhouse(monkeypatch)
        model = _create_model(organization, workspace, "performance-active-model")
        metric = _create_metric(model)
        _create_property(model, organization, workspace)

        options_response = auth_client.get(
            f"/model-hub/performance/options/{model.id}/",
            {"metric_id": str(metric.id)},
        )
        assert options_response.status_code == status.HTTP_200_OK
        options_result = options_response.json()["result"]
        assert options_result["performance_metric"][0]["id"] == str(metric.id)
        assert options_result["properties"][0]["name"] == "customer_tier"
        assert options_result["performance_tags"] == ["quality:bad", "quality:good"]

        graph_response = auth_client.post(
            f"/model-hub/performance/{model.id}/",
            _performance_query_payload(metric.id),
            format="json",
        )
        assert graph_response.status_code == status.HTTP_200_OK
        assert graph_response.json()["Dataset 1"] == [["2026-01-01 00:00:00", 1]]

        detail_response = auth_client.post(
            f"/model-hub/performance/detail/{model.id}/",
            _performance_detail_payload(metric.id),
            format="json",
        )
        assert detail_response.status_code == status.HTTP_200_OK
        assert detail_response.json()["result"] == []

        export_response = auth_client.post(
            f"/model-hub/performance/export/{model.id}/",
            _performance_detail_payload(metric.id),
            format="json",
        )
        assert export_response.status_code == status.HTTP_200_OK
        assert "Model Input" in export_response.content.decode()

        tag_response = auth_client.post(
            f"/model-hub/performance/tag-distribution/{model.id}/",
            _performance_tag_payload(metric.id),
            format="json",
        )
        assert tag_response.status_code == status.HTTP_200_OK
        assert tag_response.json()["result"]["good"] == [["quality:good", 1]]

        create_response = auth_client.post(
            f"/model-hub/performance/report/{model.id}/",
            _performance_report_payload(metric.id),
            format="json",
        )
        assert create_response.status_code == status.HTTP_201_CREATED
        report_id = create_response.json()["result"]["id"]

        report = PerformanceReport.no_workspace_objects.get(id=report_id)
        assert report.model_id == model.id
        assert report.organization_id == organization.id
        assert report.workspace_id == workspace.id

        list_response = auth_client.get(f"/model-hub/performance/report/{model.id}/")
        assert list_response.status_code == status.HTTP_200_OK
        assert any(row["id"] == report_id for row in list_response.json()["results"])

        delete_response = auth_client.delete(
            f"/model-hub/performance/report/{model.id}/{report_id}/"
        )
        assert delete_response.status_code == status.HTTP_200_OK
        deleted_report = PerformanceReport.all_objects.get(id=report_id)
        assert deleted_report.deleted is True
        assert deleted_report.deleted_at is not None

    def test_model_performance_hidden_workspace_rows_return_not_found(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        _stub_performance_clickhouse(monkeypatch)
        other_workspace = _other_workspace(organization, user)
        other_model = _create_model(
            organization,
            other_workspace,
            "performance-other-workspace-model",
        )
        other_metric = _create_metric(other_model, name="Other API quality")
        _create_property(other_model, organization, other_workspace)
        other_report = _create_report(
            other_model,
            organization,
            other_workspace,
            other_metric,
            name="Other daily quality",
        )

        probes = [
            lambda: auth_client.get(
                f"/model-hub/performance/options/{other_model.id}/"
            ),
            lambda: auth_client.post(
                f"/model-hub/performance/{other_model.id}/",
                _performance_query_payload(other_metric.id),
                format="json",
            ),
            lambda: auth_client.post(
                f"/model-hub/performance/detail/{other_model.id}/",
                _performance_detail_payload(other_metric.id),
                format="json",
            ),
            lambda: auth_client.post(
                f"/model-hub/performance/export/{other_model.id}/",
                _performance_detail_payload(other_metric.id),
                format="json",
            ),
            lambda: auth_client.post(
                f"/model-hub/performance/tag-distribution/{other_model.id}/",
                _performance_tag_payload(other_metric.id),
                format="json",
            ),
            lambda: auth_client.get(f"/model-hub/performance/report/{other_model.id}/"),
            lambda: auth_client.post(
                f"/model-hub/performance/report/{other_model.id}/",
                _performance_report_payload(other_metric.id, name="Hidden report"),
                format="json",
            ),
            lambda: auth_client.delete(
                f"/model-hub/performance/report/{other_model.id}/{other_report.id}/"
            ),
        ]

        for probe in probes:
            response = probe()
            assert response.status_code == status.HTTP_404_NOT_FOUND

        other_report.refresh_from_db()
        assert other_report.deleted is False
        assert other_report.deleted_at is None

    def test_performance_graph_rejects_legacy_body_aliases(
        self, auth_client, organization, workspace
    ):
        model = AIModel.objects.create(
            user_model_id="performance-contract-model",
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.post(
            f"/model-hub/performance/{model.id}/",
            {
                "datasets": [],
                "filters": [],
                "breakdown": [],
                "aggBy": "daily",
                "startDate": "2026-01-01 00:00:00",
                "endDate": "2026-01-31 23:59:59",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_performance_export_rejects_legacy_body_aliases(
        self, auth_client, organization, workspace
    ):
        model = AIModel.objects.create(
            user_model_id="performance-export-contract-model",
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.post(
            f"/model-hub/performance/export/{model.id}/",
            {
                "dataset": _performance_dataset(),
                "filters": [],
                "startDate": "2026-01-01 00:00:00",
                "endDate": "2026-01-31 23:59:59",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


# Query builders: request values are passed as bound parameters.

_PARAM_PATTERN = re.compile(r"%\((\w+)\)s")
_ORG_ID = uuid.UUID("0b6c2f1a-4d3e-4a5b-8c7d-9e0f1a2b3c4d")
_MODEL_ID = uuid.UUID("1c7d3a2b-5e4f-4b6c-9d8e-0f1a2b3c4d5e")
_METRIC_ID = "2d8e4b3c-6f5a-4c7d-8e9f-1a2b3c4d5e6f"
_START = "2026-01-01 00:00:00"
_END = "2026-01-02 00:00:00"
# Synthetic text with quotes and SQL keywords.
_QUOTED_TEXT = "vip') OR '1'='1' --"
_QUOTED_FRAGMENTS = ("OR '1'='1'", "vip')")


def _builder_dataset(version="v1"):
    return {
        "environment": "Production",
        "version": version,
        "metric_id": uuid.UUID(_METRIC_ID),
        "filters": [],
    }


def _property_string_filter(key="customer_tier", values=None):
    return {
        "type": "property",
        "datatype": "string",
        "operator": "equal",
        "values": ["vip"] if values is None else values,
        "key": key,
        "key_id": "",
    }


def _property_number_filter(value=3):
    return {
        "type": "property",
        "datatype": "number",
        "operator": "greaterThan",
        "values": [value],
        "key": "latency",
        "key_id": "",
    }


def _metric_filter(key_id=_METRIC_ID, value="7"):
    return {
        "type": "performanceMetric",
        "datatype": "number",
        "operator": "greaterThanEqualTo",
        "values": [value],
        "key": "API quality",
        "key_id": key_id,
    }


def _tag_filter(values=None):
    return {
        "type": "performanceTag",
        "datatype": "string",
        "operator": "equal",
        "values": ["POSITIVE:clear"] if values is None else values,
        "key": "quality",
        "key_id": "",
    }


def _run_details(dataset, filters, start_date=_START):
    return performance_ch.calculate_performance_details(
        _ORG_ID, _MODEL_ID, dataset, filters, start_date, _END, offset=0, limit=30
    )


def _run_graph(dataset, filters, start_date=_START):
    return performance_ch.get_performance_details_query(
        _ORG_ID, _MODEL_ID, dataset, filters, "daily", start_date, _END
    )


def _run_all_tags(dataset, filters, start_date=_START):
    return performance_ch.get_all_tags_distribution(
        _ORG_ID, _MODEL_ID, dataset, filters, "daily", start_date, _END, "good"
    )


def _run_top_tags(dataset, filters, start_date=_START):
    return performance_ch.get_top_tags_distribution(
        _ORG_ID, _MODEL_ID, dataset, filters, start_date, _END, "bad"
    )


_BUILDERS = {
    "details": (
        _run_details,
        {
            "end_date": _END,
            "metric_score_key": f"metric_{_METRIC_ID}_score",
            "metric_explanation_key": f"metric_{_METRIC_ID}_explanation",
            "metric_tags_key": f"metric_{_METRIC_ID}_tags",
        },
    ),
    "graph": (
        _run_graph,
        {
            "end_date": _END,
            "agg_by": "daily",
            "metric_score_key": f"metric_{_METRIC_ID}_score",
        },
    ),
    "all_tags": (
        _run_all_tags,
        {
            "end_date": _END,
            "agg_by": "daily",
            "metric_tags_key": f"metric_{_METRIC_ID}_tags",
        },
    ),
    "top_tags": (
        _run_top_tags,
        {"metric_tags_key": f"metric_{_METRIC_ID}_tags"},
    ),
}


@pytest.fixture
def clickhouse_calls(monkeypatch):
    calls = []

    class _RecordingClickHouse:
        def execute_read(self, query, params=None, **kwargs):
            calls.append((query, params))
            return []

    monkeypatch.setattr(
        performance_ch, "ClickHouseClientSingleton", _RecordingClickHouse
    )
    return calls


@pytest.mark.parametrize("builder_name", sorted(_BUILDERS))
class TestPerformanceQueryParameters:
    def test_request_values_are_passed_as_parameters(
        self, builder_name, clickhouse_calls
    ):
        run, _extra = _BUILDERS[builder_name]
        filters = [
            _property_string_filter(key=_QUOTED_TEXT, values=[_QUOTED_TEXT]),
            _tag_filter(values=[_QUOTED_TEXT]),
        ]

        run(_builder_dataset(version=_QUOTED_TEXT), filters, start_date=_QUOTED_TEXT)

        assert len(clickhouse_calls) == 1
        query, params = clickhouse_calls[0]
        for fragment in _QUOTED_FRAGMENTS:
            assert fragment not in query
        assert params is not None
        assert params["version"] == _QUOTED_TEXT
        assert params["start_date"] == _QUOTED_TEXT
        assert params["filter_0_key"] == _QUOTED_TEXT
        assert params["filter_0_value"] == [_QUOTED_TEXT]
        assert params["filter_1_value"] == [_QUOTED_TEXT]
        assert "%(filter_0_key)s" in query
        assert "%(filter_0_value)s" in query
        assert "%(filter_1_value)s" in query

    def test_placeholders_match_parameters(self, builder_name, clickhouse_calls):
        run, _extra = _BUILDERS[builder_name]
        filters = [
            _property_string_filter(),
            _property_number_filter(),
            _metric_filter(),
            _tag_filter(),
        ]

        run(_builder_dataset(), filters)

        query, params = clickhouse_calls[0]
        assert set(_PARAM_PATTERN.findall(query)) == set(params)
        # The driver applies %-formatting to the whole query when params are
        # given, so no other percent sign may remain.
        assert "%" not in _PARAM_PATTERN.sub("", query)

    def test_normal_filters_keep_their_shape(self, builder_name, clickhouse_calls):
        run, extra = _BUILDERS[builder_name]
        metric_filter = _metric_filter()
        filters = [
            _property_string_filter(),
            _property_number_filter(),
            metric_filter,
            _tag_filter(),
        ]

        run(_builder_dataset(), filters)

        query, params = clickhouse_calls[0]
        assert params == {
            "model_id": str(_MODEL_ID),
            "org_id": str(_ORG_ID),
            "version": "v1",
            "environment": Environments.PRODUCTION.value,
            "start_date": _START,
            "filter_end_date": "2026-01-03 00:00:00",
            "filter_0_key": "customer_tier",
            "filter_0_value": ["vip"],
            "filter_1_key": "latency",
            "filter_1_value": 3.0,
            "filter_2_key": f"metric_{_METRIC_ID}_score",
            "filter_2_value": 0.7,
            "filter_3_key": f"metric_{_METRIC_ID}_tags",
            "filter_3_value": ["POSITIVE:clear"],
            **extra,
        }
        date_clause = " EventDateTime BETWEEN %(start_date)s AND %(filter_end_date)s "
        assert date_clause in query
        assert (
            "hasAll(splitByString(';',arrayElement(EvalResults.Value,"
            " indexOf(EvalResults.Key, %(filter_0_key)s))),%(filter_0_value)s)"
        ) in query
        assert (
            "toFloat32(arrayElement(EvalResults.Value,"
            " indexOf(EvalResults.Key, %(filter_1_key)s))) > %(filter_1_value)s"
        ) in query
        assert (
            "if(isNotNull(arrayElement(EvalResults.Value,"
            " indexOf(EvalResults.Key, %(filter_2_key)s)))"
        ) in query
        assert "), 0) >= %(filter_2_value)s" in query
        assert (
            "hasAll(splitByString(';',arrayElement(EvalResults.Value,"
            " indexOf(EvalResults.Key, %(filter_3_key)s))),%(filter_3_value)s)"
        ) in query
        # The scaled metric value is still written back into the filter.
        assert metric_filter["values"] == ["0.7"]

    @pytest.mark.parametrize(
        "key_id",
        ["", "metric-1", f"{_METRIC_ID}\n", f"{_METRIC_ID}') OR '1'='1"],
    )
    def test_malformed_metric_key_id_is_refused(
        self, builder_name, key_id, clickhouse_calls
    ):
        run, _extra = _BUILDERS[builder_name]

        with pytest.raises(PerformanceFilterError):
            run(_builder_dataset(), [_metric_filter(key_id=key_id)])

        assert clickhouse_calls == []

    def test_non_numeric_operand_is_refused(self, builder_name, clickhouse_calls):
        run, _extra = _BUILDERS[builder_name]

        with pytest.raises(PerformanceFilterError):
            run(_builder_dataset(), [_property_number_filter(value="1 OR 1=1")])

        assert clickhouse_calls == []

    def test_oversized_number_operand_is_refused(
        self, builder_name, clickhouse_calls
    ):
        run, _extra = _BUILDERS[builder_name]

        with pytest.raises(PerformanceFilterError):
            run(_builder_dataset(), [_property_number_filter(value=10**400)])

        assert clickhouse_calls == []

    @pytest.mark.parametrize("value", ["1e400", "inf", "-inf", "nan", "9" * 400])
    def test_non_finite_number_operand_is_refused(
        self, builder_name, clickhouse_calls, value
    ):
        run, _extra = _BUILDERS[builder_name]

        with pytest.raises(PerformanceFilterError):
            run(_builder_dataset(), [_property_number_filter(value=value)])

        assert clickhouse_calls == []

    def test_non_scalar_values_are_refused(self, builder_name, clickhouse_calls):
        run, _extra = _BUILDERS[builder_name]
        filters = [_property_string_filter(values=[{"tier": "vip"}])]

        with pytest.raises(PerformanceFilterError):
            run(_builder_dataset(), filters)

        assert clickhouse_calls == []


def test_details_pagination_is_integer_only(clickhouse_calls):
    performance_ch.calculate_performance_details(
        _ORG_ID, _MODEL_ID, _builder_dataset(), [], _START, _END, offset=60, limit=30
    )

    query, _params = clickhouse_calls[0]
    assert "LIMIT 31" in query
    assert "OFFSET 60" in query


@pytest.mark.integration
@pytest.mark.api
class TestPerformanceFilterRefusal:
    def test_malformed_metric_key_id_returns_bad_request(
        self, auth_client, organization, workspace, clickhouse_calls
    ):
        model = _create_model(organization, workspace, "performance-refusal-model")
        metric = _create_metric(model)
        refused_filter = _metric_filter(key_id="not-a-metric-id", value=5)

        detail_payload = _performance_detail_payload(metric.id)
        detail_payload["filters"] = [refused_filter]
        query_payload = _performance_query_payload(metric.id)
        query_payload["filters"] = [refused_filter]
        tag_payload = _performance_tag_payload(metric.id)
        tag_payload["filters"] = [refused_filter]

        responses = [
            auth_client.post(
                f"/model-hub/performance/detail/{model.id}/",
                detail_payload,
                format="json",
            ),
            auth_client.post(
                f"/model-hub/performance/export/{model.id}/",
                detail_payload,
                format="json",
            ),
            auth_client.post(
                f"/model-hub/performance/{model.id}/",
                query_payload,
                format="json",
            ),
            auth_client.post(
                f"/model-hub/performance/tag-distribution/{model.id}/",
                tag_payload,
                format="json",
            ),
        ]

        for response in responses:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert clickhouse_calls == []
