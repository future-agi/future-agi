"""Tests for reported span cost precedence and nested/aliased detailed usage."""

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.ai_model import AIModel
from model_hub.models.custom_models import CustomAIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.utils.otel import (
    _resolve_converted_span_cost,
    calculate_cost_with_availability,
    convert_otel_span_to_observation_span,
)


@pytest.mark.parametrize(
    "attributes, expected",
    [
        ({"gen_ai.cost.total": 0.65}, 0.65),
        ({"gen_ai.cost.total": 0}, 0.0),
        ({"gen_ai.usage.total_cost": 0.42}, 0.42),
        ({"gen_ai.usage.total_cost": "0.42"}, 0.42),
        ({"gen_ai.usage.total_cost": 0}, 0.0),
        (
            {"gen_ai.usage.input_cost": 0.12, "gen_ai.usage.output_cost": 0.30},
            0.42,
        ),
        (
            {"gen_ai.cost.total": 0.90, "gen_ai.usage.total_cost": 0.42},
            0.90,
        ),
    ],
)
def test_resolve_converted_span_cost_honours_total_and_sender_cost_aliases(
    attributes, expected
):
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=9.0
    ) as estimate:
        resolved = _resolve_converted_span_cost(
            None,
            attributes,
            prompt_tokens=1_000,
            completion_tokens=500,
            model="gpt-4o",
            organization_id=None,
            project_type="observe",
            workspace=None,
        )
    assert resolved == pytest.approx(expected)
    estimate.assert_not_called()


@pytest.mark.parametrize(
    "detailed_attributes",
    [
        {"gen_ai.usage.cache_read_tokens": "120"},
        {"gen_ai": {"usage": {"cache_read_tokens": "120"}}},
        {"gen_ai": {"usage": {"cache_write_tokens": "80"}}},
        {"llm.token_count.prompt_tokens_details.cached": "120"},
        {"llm.token_count.prompt_tokens_details.cache_write": "80"},
        {"llm.token_count.prompt_details.cache_read": "120"},
        {"llm.token_count.prompt_details.cache_write": "80"},
        {"llm.token_count.completion_details.reasoning": "64"},
        {
            "llm": {
                "token_count": {
                    "prompt_details": {"cache_read": "120"},
                }
            }
        },
        {
            "llm": {
                "token_count": {
                    "completion_details": {"reasoning": "64"},
                }
            }
        },
    ],
)
def test_detailed_usage_recognizes_nested_and_openinference_string_cache_counts(
    detailed_attributes,
):
    attrs = {"fi.normalization.profile": "synthetic", **detailed_attributes}
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=9.0
    ) as estimate:
        cost, available = calculate_cost_with_availability(
            attrs,
            prompt_tokens=1_000,
            completion_tokens=200,
            model="gpt-4o",
            project_type="observe",
        )
    assert (cost, available) == (0, False)
    assert attrs["fi.cost.kind"] == "unknown"
    estimate.assert_not_called()

    reported_attrs = {
        "fi.normalization.profile": "synthetic",
        "gen_ai.usage.total_cost": 0.35,
        **detailed_attributes,
    }
    cost, available = calculate_cost_with_availability(
        reported_attrs,
        prompt_tokens=1_000,
        completion_tokens=200,
        model="gpt-4o",
        project_type="observe",
    )
    assert cost == pytest.approx(0.35)
    assert available is True
    assert reported_attrs["fi.cost.kind"] == "provider_reported"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "cost_attrs, expected",
    [
        ({"gen_ai.cost.total": 0.65}, 0.65),
        ({"gen_ai.cost.total": 0}, 0.0),
        ({"gen_ai.usage.total_cost": 0.42}, 0.42),
        ({"gen_ai.usage.total_cost": 0}, 0.0),
    ],
)
def test_convert_otel_span_preserves_reported_cost_attributes(
    organization, user, workspace, cost_attrs, expected
):
    suffix = uuid.uuid4().hex[:8]
    project = Project.objects.create(
        name=f"otel-cost-{suffix}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    otel_span = {
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex[:16],
        "name": "llm-call",
        "start_time": 1_750_000_000_000_000_000,
        "end_time": 1_750_000_001_000_000_000,
        "project_name": project.name,
        "project_type": "observe",
        "attributes": {
            "fi.normalization.profile": "synthetic",
            "fi.span.kind": "LLM",
            "llm.model_name": "gpt-4o",
            "llm.token_count.prompt": 1_000,
            "llm.token_count.completion": 200,
            **cost_attrs,
        },
        "events": [],
        "status": "OK",
    }
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=9.0
    ) as estimate:
        converted = convert_otel_span_to_observation_span(
            otel_span,
            organization_id=str(organization.id),
            user_id=str(user.id),
            workspace_id=str(workspace.id),
        )
    span_data = converted["observation_span"]
    assert span_data["cost"] == pytest.approx(expected)
    assert span_data["span_attributes"]["fi.cost.kind"] == "provider_reported"
    estimate.assert_not_called()


@pytest.mark.django_db
def test_bulk_create_honours_reported_cost_in_span_attributes(
    auth_client, organization, user, workspace
):
    suffix = uuid.uuid4().hex[:8]
    model = f"bulk-reported-cost-{suffix}"
    CustomAIModel.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        user_model_id=model,
        provider="openai",
        input_token_cost=2.5,
        output_token_cost=10.0,
    )
    project = Project.objects.create(
        name=f"bulk-cost-{suffix}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="bulk-cost-trace")

    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {
            "spans": [
                {
                    "name": "sender-usage-cost",
                    "project": str(project.pk),
                    "trace": str(trace.pk),
                    "observation_type": "llm",
                    "model": model,
                    "prompt_tokens": 1_000_000,
                    "span_attributes": {
                        "fi.normalization.profile": "synthetic",
                        "gen_ai.usage.total_cost": 0.42,
                    },
                },
                {
                    "name": "reported-zero-attr",
                    "project": str(project.pk),
                    "trace": str(trace.pk),
                    "observation_type": "llm",
                    "model": model,
                    "prompt_tokens": 1_000_000,
                    "span_attributes": {"gen_ai.cost.total": 0},
                },
                {
                    "name": "top-level-wins",
                    "project": str(project.pk),
                    "trace": str(trace.pk),
                    "observation_type": "llm",
                    "model": model,
                    "prompt_tokens": 1_000_000,
                    "cost": 0.15,
                    "span_attributes": {"gen_ai.usage.total_cost": 0.42},
                },
                {
                    "name": "negative-top-level-falls-back",
                    "project": str(project.pk),
                    "trace": str(trace.pk),
                    "observation_type": "llm",
                    "model": model,
                    "prompt_tokens": 1_000_000,
                    "cost": -1.0,
                    "span_attributes": {},
                },
                {
                    "name": "estimated-fallback",
                    "project": str(project.pk),
                    "trace": str(trace.pk),
                    "observation_type": "llm",
                    "model": model,
                    "prompt_tokens": 1_000_000,
                    "span_attributes": {},
                },
            ]
        },
        format="json",
    )
    assert response.status_code == 200
    spans = {span.name: span for span in ObservationSpan.objects.filter(trace=trace)}
    assert spans["sender-usage-cost"].cost == pytest.approx(0.42)
    assert (
        spans["sender-usage-cost"].span_attributes["fi.cost.kind"]
        == "provider_reported"
    )
    assert spans["reported-zero-attr"].cost == pytest.approx(0.0)
    assert spans["top-level-wins"].cost == pytest.approx(0.15)
    assert spans["negative-top-level-falls-back"].cost == pytest.approx(2.5)
    assert spans["estimated-fallback"].cost == pytest.approx(2.5)


@pytest.mark.django_db
@pytest.mark.parametrize("bad_cost", [True, False, "nan", "inf", "-inf"])
def test_bulk_create_rejects_nonfinite_and_bool_top_level_cost(
    auth_client, organization, workspace, bad_cost
):
    suffix = uuid.uuid4().hex[:8]
    project = Project.objects.create(
        name=f"bulk-bad-cost-{suffix}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="bulk-bad-cost-trace")

    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {
            "spans": [
                {
                    "name": "bad-cost",
                    "project": str(project.pk),
                    "trace": str(trace.pk),
                    "observation_type": "llm",
                    "cost": bad_cost,
                }
            ]
        },
        format="json",
    )
    assert response.status_code == 400
    assert not ObservationSpan.objects.filter(trace=trace).exists()


def test_detailed_usage_keys_match_collector_converter():
    import re
    from pathlib import Path

    from tracer.utils.otel import _DETAILED_USAGE_LOOKUP_KEYS

    converter_path = (
        Path(__file__).resolve().parents[3]
        / "fi-collector"
        / "exporter"
        / "clickhouse25exporter"
        / "converter.go"
    )
    converter_src = converter_path.read_text(encoding="utf-8")
    match = re.search(
        r"var detailedUsageKeys = \[\]string\{(.*?)\}",
        converter_src,
        re.DOTALL,
    )
    assert match is not None
    collector_keys = tuple(re.findall(r'"([^"]+)"', match.group(1)))
    assert collector_keys == _DETAILED_USAGE_LOOKUP_KEYS
