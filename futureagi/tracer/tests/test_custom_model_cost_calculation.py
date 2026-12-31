"""
Regression tests for calculate_cost_from_tokens with custom-model pricing.

The custom-model settings UI collects "Input/Output Token Cost Per Million
Tokens" and stores it unchanged (model_hub/views/custom_model.py). The cost
calculation must therefore divide by 1_000_000, not 1_000 — see
https://github.com/future-agi/future-agi/issues/2634.
"""

import inspect
import json
import os
import uuid
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.core.cache import cache
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.custom_models import (
    CustomAIModel,
    custom_model_pricing_cache_key,
    model_name_hash,
)
from model_hub.services.custom_model_prices import add_price
from tfc.settings.xdist_isolation import (
    BASE_CH_DATABASE_VARIABLE,
    worker_scoped_name,
)
from tracer.models.observation_span import ObservationSpan
from tracer.utils.otel import calculate_cost, calculate_cost_from_tokens
from tracer.views.observation_span import _matches_resolved_project


@pytest.mark.django_db
class TestCustomModelCostCalculation:
    def setup_method(self):
        cache.clear()
        self.organization = Organization.objects.create(name="Cost Test Org")
        self.user = User.objects.create_user(
            email="cost-test@example.com", password="password123"
        )
        self.workspace = Workspace.objects.create(
            name="Cost Test Workspace",
            organization=self.organization,
            created_by=self.user,
        )
        self.custom_model = CustomAIModel.objects.create(
            user_model_id="my-custom-llm",
            provider="openai",
            input_token_cost=2.50,
            output_token_cost=10.00,
            organization=self.organization,
            workspace=self.workspace,
            user=self.user,
            key_config={"key": "test-api-key"},
        )

    def teardown_method(self):
        cache.clear()

    def test_custom_model_cost_uses_per_million_token_pricing(self):
        """1M prompt tokens at $2.50/1M input must cost $2.50, not $2500."""
        cost = calculate_cost_from_tokens(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            model="my-custom-llm",
            organization_id=str(self.organization.id),
            project_type="observe",
            workspace=self.workspace,
        )
        assert cost == pytest.approx(2.50)

    def test_custom_model_cost_combines_prompt_and_completion(self):
        cost = calculate_cost_from_tokens(
            prompt_tokens=1_000_000,
            completion_tokens=1_000_000,
            model="my-custom-llm",
            organization_id=str(self.organization.id),
            project_type="observe",
            workspace=self.workspace,
        )
        assert cost == pytest.approx(2.50 + 10.00)

    def test_custom_model_cost_scales_linearly_below_a_million_tokens(self):
        """1,000 tokens at $2.50 per million cost $0.0025, not $2.50."""
        cost = calculate_cost_from_tokens(
            prompt_tokens=1_000,
            completion_tokens=0,
            model="my-custom-llm",
            organization_id=str(self.organization.id),
            project_type="observe",
            workspace=self.workspace,
        )
        assert cost == pytest.approx(2.50 * 1_000 / 1_000_000)

    @pytest.mark.parametrize("helper", [calculate_cost, calculate_cost_from_tokens])
    @pytest.mark.parametrize("is_observe, expected", [(False, 2500.0), (True, 2.5)])
    def test_project_type_controls_divisor(self, helper, is_observe, expected):
        kwargs = {"attributes": {}} if helper is calculate_cost else {}
        if is_observe:
            kwargs["project_type"] = "observe"
        assert helper(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            model=self.custom_model.user_model_id,
            organization_id=str(self.organization.pk),
            workspace=self.workspace,
            **kwargs,
        ) == pytest.approx(expected)

    def test_custom_rate_needs_the_spans_workspace(self):
        """Without a workspace in the organization no custom rate applies."""
        other = Organization.objects.create(name="Other Cost Org")
        foreign = Workspace.objects.create(
            name="Other Cost Workspace", organization=other, created_by=self.user
        )
        for workspace in (None, foreign):
            assert (
                calculate_cost_from_tokens(
                    prompt_tokens=1_000_000,
                    completion_tokens=0,
                    model="my-custom-llm",
                    organization_id=str(self.organization.id),
                    project_type="observe",
                    workspace=workspace,
                )
                == 0
            )


@pytest.mark.parametrize(
    "given, expected",
    [
        ({}, True),
        ({"project_id": "44CF7AEAE64D43EC86C04F8A1961AFDC"}, True),
        ({"project_id": "44cf7aea-e64d-43ec-86c0-4f8a1961afdc"}, True),
        ({"project_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}, False),
        ({"project_id": None}, False),
        ({"project_id": "not a UUID"}, False),
    ],
)
def test_resolved_project_comparison(given, expected):
    from uuid import UUID

    assert (
        _matches_resolved_project(given, UUID("44cf7aeae64d43ec86c04f8a1961afdc"))
        is expected
    )


@pytest.fixture
def custom_rate(observe_project, user):
    return CustomAIModel.objects.create(
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        user=user,
        user_model_id="parcel-cost-fixture",
        provider="openai",
        input_token_cost=2.50,
        output_token_cost=10,
    )


@pytest.mark.django_db
def test_observe_bulk_create_estimates_only_missing_cost(
    auth_client, observe_project, session_trace, project, trace, custom_rate
):
    span = {
        "project": str(observe_project.pk),
        "trace": str(session_trace.pk),
        "observation_type": "llm",
        "model": custom_rate.user_model_id,
        "prompt_tokens": 1_000_000,
    }
    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {
            "spans": [
                {**span, "name": "estimate"},
                {**span, "name": "reported zero", "cost": 0},
                {**span, "name": "reported nonzero", "cost": 0.75},
                {
                    **span,
                    "project": str(project.pk),
                    "trace": str(trace.pk),
                    "name": "experiment control",
                },
            ]
        },
        format="json",
    )
    assert response.status_code == 200
    assert dict(
        ObservationSpan.objects.filter(trace=session_trace).values_list("name", "cost")
    ) == {"estimate": 2.50, "reported zero": 0, "reported nonzero": 0.75}
    assert (
        ObservationSpan.objects.get(trace=trace, name="experiment control").cost == 2500
    )


@pytest.mark.django_db
@pytest.mark.parametrize("cost", [-1, -0.5, "-1"])
def test_observe_bulk_create_ignores_negative_reported_cost(
    auth_client, observe_project, session_trace, custom_rate, cost
):
    span = {
        "project": str(observe_project.pk),
        "trace": str(session_trace.pk),
        "observation_type": "llm",
        "model": custom_rate.user_model_id,
        "prompt_tokens": 1_000_000,
    }
    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {
            "spans": [
                {**span, "name": "reported negative", "cost": cost},
                {**span, "name": "reported zero", "cost": 0},
            ]
        },
        format="json",
    )
    assert response.status_code == 200
    assert dict(
        ObservationSpan.objects.filter(trace=session_trace).values_list("name", "cost")
    ) == {"reported negative": 2.50, "reported zero": 0}


@pytest.mark.django_db
def test_observe_bulk_prices_dotted_claude(
    auth_client, observe_project, session_trace, custom_rate, monkeypatch
):
    from tracer.utils import otel

    # Only the dashed Claude key is listed. A second key is also priced by the org.
    rates = {"claude-sonnet-5-5": (2e-6, 1e-5), custom_rate.user_model_id: (1e-6, 0)}
    monkeypatch.setattr(otel, "model_cost", rates)

    def token_cost(*, model, prompt_tokens, completion_tokens):
        input_rate, output_rate = rates[model]
        return prompt_tokens * input_rate, completion_tokens * output_rate

    monkeypatch.setattr(otel, "cost_per_token", token_cost)
    span = {
        "name": "dotted estimate",
        "project": str(observe_project.pk),
        "trace": str(session_trace.pk),
        "observation_type": "llm",
        "model": "claude-sonnet-5.5",
        "prompt_tokens": 1000,
        "completion_tokens": 500,
    }
    custom_span = {**span, "name": "org estimate", "model": custom_rate.user_model_id}
    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {"spans": [span, custom_span]},
        format="json",
    )
    assert response.status_code == 200
    stored = ObservationSpan.objects.get(trace=session_trace, name=span["name"])
    assert stored.model == span["model"]
    assert stored.cost == pytest.approx(0.007)
    custom = ObservationSpan.objects.get(trace=session_trace, name=custom_span["name"])
    assert custom.cost == pytest.approx(0.0075)


def _catalogue(monkeypatch, rates):
    from tracer.utils import otel

    monkeypatch.setattr(otel, "model_cost", rates)

    def token_cost(*, model, prompt_tokens, completion_tokens):
        rate = rates[model]
        return (
            prompt_tokens * rate["input_cost_per_token"],
            completion_tokens * rate.get("output_cost_per_token", 0),
        )

    monkeypatch.setattr(otel, "cost_per_token", token_cost)


@pytest.mark.django_db
def test_observe_bulk_prices_provider_prefixed_claude(
    auth_client, observe_project, session_trace, monkeypatch
):
    # Only Anthropic's bare dashed key is listed.
    _catalogue(
        monkeypatch,
        {
            "claude-sonnet-5-5": {
                "input_cost_per_token": 2e-6,
                "output_cost_per_token": 1e-5,
                "litellm_provider": "anthropic",
            },
        },
    )
    expected = {
        "anthropic/claude-sonnet-5.5": 0.007,
        "anthropic/claude-sonnet-5-5": 0.007,
        "other/claude-sonnet-5.5": 0,
    }
    span = {
        "project": str(observe_project.pk),
        "trace": str(session_trace.pk),
        "observation_type": "llm",
        "prompt_tokens": 1000,
        "completion_tokens": 500,
    }
    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {"spans": [{**span, "name": model, "model": model} for model in expected]},
        format="json",
    )
    assert response.status_code == 200
    stored = ObservationSpan.objects.filter(trace=session_trace)
    assert {row.name: (row.model, row.cost) for row in stored} == {
        model: (model, pytest.approx(cost)) for model, cost in expected.items()
    }


@pytest.mark.django_db
@pytest.mark.parametrize("first", ["rated", "sibling"])
def test_custom_rate_cache_is_scoped_to_workspace(
    organization, user, monkeypatch, first
):
    """A rate in workspace A never prices B, and B's miss never hides A's rate."""
    _catalogue(monkeypatch, {"catalogued-model": {"input_cost_per_token": 1e-6}})
    rated, sibling = (
        Workspace.objects.create(
            name=f"Pricing {name}", organization=organization, created_by=user
        )
        for name in ("A", "B")
    )
    CustomAIModel.objects.create(
        organization=organization,
        workspace=rated,
        user=user,
        user_model_id="catalogued-model",
        provider="openai",
        input_token_cost=100,
        output_token_cost=0,
    )
    order = [rated, sibling] if first == "rated" else [sibling, rated]
    costs = {
        workspace.pk: calculate_cost_from_tokens(
            prompt_tokens=1_000,
            completion_tokens=0,
            model="catalogued-model",
            organization_id=str(organization.pk),
            project_type="observe",
            workspace=workspace,
        )
        for workspace in order
    }
    assert costs == pytest.approx({rated.pk: 0.1, sibling.pk: 0.001})


@pytest.mark.django_db
@pytest.mark.parametrize("project_type", ["observe", "experiment"])
def test_catalogue_override_uses_configured_units(
    organization, workspace, user, monkeypatch, project_type
):
    """A rate overriding a catalogue key is per million in every project type."""
    _catalogue(monkeypatch, {"catalogued-model": {"input_cost_per_token": 1e-6}})
    CustomAIModel.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        user_model_id="catalogued-model",
        provider="openai",
        input_token_cost=2.5,
        output_token_cost=0,
    )
    cost = calculate_cost_from_tokens(
        prompt_tokens=1_000,
        completion_tokens=0,
        model="catalogued-model",
        organization_id=str(organization.pk),
        project_type=project_type,
        workspace=workspace,
    )
    assert cost == pytest.approx(0.0025)


@pytest.mark.django_db
@pytest.mark.parametrize("failing", ["get", "set"])
def test_observe_bulk_prices_through_cache_failure(
    auth_client, observe_project, session_trace, custom_rate, monkeypatch, failing
):
    from tracer.utils import otel

    stored = {}

    class FailingCache:
        def get(self, key):
            if failing == "get":
                raise ConnectionError("cache unavailable")
            return stored.get(key)

        def get_many(self, keys):
            if failing == "get":
                raise ConnectionError("cache unavailable")
            return {key: stored[key] for key in keys if key in stored}

        def add(self, key, value, timeout):
            stored.setdefault(key, value)

        def set(self, key, value, timeout):
            if failing == "set":
                raise ConnectionError("cache unavailable")
            stored[key] = value

    monkeypatch.setattr(otel, "cache", FailingCache())
    span = {
        "project": str(observe_project.pk),
        "trace": str(session_trace.pk),
        "observation_type": "llm",
        "model": custom_rate.user_model_id,
        "prompt_tokens": 1_000_000,
    }
    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {"spans": [{**span, "name": "first"}, {**span, "name": "second"}]},
        format="json",
    )
    assert response.status_code == 200
    assert dict(
        ObservationSpan.objects.filter(trace=session_trace).values_list("name", "cost")
    ) == {"first": 2.5, "second": 2.5}


@pytest.mark.django_db(transaction=True)
def test_observe_bulk_project_identity_over_http(
    live_server, user, workspace, observe_project, project, session_trace, custom_rate
):
    from contextlib import closing
    from unittest.mock import patch

    import requests
    from django.utils import timezone

    from accounts.authentication import generate_encrypted_message
    from accounts.models.auth_token import AuthToken, AuthTokenType
    from conftest import _open_ch_test_http_client
    from ee.usage.models.usage import UsageEventLog, UsageSummary
    from ee.usage.services.emitter import STREAM_KEY, get_redis
    from integrations.models.sync_log import SyncLog
    from tfc.utils.api_errors import build_error_envelope
    from tracer.models.trace_grouping import TraceGroupingOutbox

    token = AuthToken.objects.create(
        user=user, auth_type=AuthTokenType.ACCESS.value, last_used_at=timezone.now()
    )
    bearer = generate_encrypted_message({"user_id": str(user.pk), "id": str(token.pk)})
    headers = {
        "Authorization": f"Bearer {bearer}",
        "X-Workspace-Id": str(workspace.pk),
        "X-Organization-Id": str(workspace.organization_id),
    }
    url = f"{live_server.url}/tracer/observation-span/bulk_create/"
    span = {
        "name": "estimate",
        "project": str(observe_project.pk),
        "trace": str(session_trace.pk),
        "observation_type": "llm",
        "prompt_tokens": 1_000_000,
        "model": custom_rate.user_model_id,
    }

    def post(rows):
        return requests.post(
            url, json={"spans": rows}, headers=headers, timeout=(5, 90)
        )

    # Valid requests use the real insert path; check the three fields together.
    rows = [
        span,
        {
            **span,
            "project_id": observe_project.pk.hex.upper(),
            "name": "free",
            "cost": 0,
        },
        {
            **span,
            "project_id": str(observe_project.pk),
            "name": "reported",
            "cost": 0.75,
        },
    ]
    assert post(rows).status_code == 200
    stored = ObservationSpan._base_manager.filter(trace=session_trace).values_list(
        "name", "project_id", "trace_id", "cost"
    )
    assert set(stored) == {
        (name, observe_project.pk, session_trace.pk, cost)
        for name, cost in [("estimate", 2.5), ("free", 0), ("reported", 0.75)]
    }

    def snapshot(ch):
        tables = (
            ObservationSpan,
            UsageEventLog,
            UsageSummary,
            SyncLog,
            TraceGroupingOutbox,
        )
        redis = get_redis()
        return (
            [
                list(table._base_manager.order_by("pk").values_list("pk", flat=True))
                for table in tables
            ],
            sorted(redis.scan_iter(match="usage:*")),
            redis.xrange(STREAM_KEY),
            ch.query(
                "SELECT project_id, trace_id, id FROM spans ORDER BY project_id, trace_id, id"
            ).result_rows,
        )

    base = os.environ.get(BASE_CH_DATABASE_VARIABLE, "test_tfc")
    database = worker_scoped_name(base)
    with closing(_open_ch_test_http_client(database=database)) as ch:
        before = snapshot(ch)
        # Reject during validation: even attempting persistence is a failure.
        projects = type(project).objects
        with (
            patch.object(
                ObservationSpan.objects, "bulk_create", side_effect=AssertionError
            ) as insert,
            patch.object(projects, "get", wraps=projects.get) as lookup,
        ):
            conflict = {**span, "project_id": str(project.pk)}
            for batch in ([conflict], [span, conflict]):
                response = post(batch)
                assert response.status_code == 400
                assert response.json() == build_error_envelope(
                    "project_id must match project"
                )
                insert.assert_not_called()
                assert [call.kwargs["id"] for call in lookup.call_args_list] == [
                    str(observe_project.pk)
                ] * len(batch)
                lookup.reset_mock()
                assert snapshot(ch) == before


@pytest.mark.django_db
@pytest.mark.parametrize("cost", ["NaN", "Infinity", "-Infinity", "1e9999"])
def test_observe_bulk_rejects_nonfinite_cost(
    auth_client, observe_project, session_trace, cost
):
    span = {
        "project": str(observe_project.pk),
        "trace": str(session_trace.pk),
        "observation_type": "llm",
        "name": "finite cost check",
    }
    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {"spans": [{**span, "cost": 0}, {**span, "cost": cost}]},
        format="json",
    )
    assert response.status_code == 400
    assert not ObservationSpan.objects.filter(
        trace=session_trace, name=span["name"]
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("cost", [True, False])
def test_observe_bulk_rejects_boolean_cost_atomically(
    auth_client, observe_project, session_trace, cost
):
    span = {
        "project": str(observe_project.pk),
        "trace": str(session_trace.pk),
        "observation_type": "llm",
        "name": f"boolean cost check {cost}",
    }
    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {"spans": [{**span, "cost": 0.75}, {**span, "cost": cost}]},
        format="json",
    )
    assert response.status_code == 400
    assert not ObservationSpan.objects.filter(
        trace=session_trace, name=span["name"]
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "redact,rate_error", [(False, False), (True, False), (True, True)]
)
def test_otlp_bulk_activity_persists_cost_and_reports_usage(
    observe_project, session_trace, custom_rate, user, monkeypatch, redact, rate_error
):
    from tracer.utils import pii_scrubber, trace_ingestion

    model = "pricing@example.test"
    custom_rate.user_model_id = model
    custom_rate.save(update_fields=["user_model_id"])
    observe_project.metadata = {"pii_redaction_enabled": redact}
    observe_project.save(update_fields=["metadata"])

    def detect(*, text, **kwargs):
        return [object()] if text == model else []

    analyzer = Mock()
    analyzer.analyze.side_effect = detect
    anonymizer = Mock()
    anonymizer.anonymize.return_value.text = "<EMAIL_ADDRESS>"
    monkeypatch.setattr(pii_scrubber, "_INIT_FAILED", False)
    monkeypatch.setattr(pii_scrubber, "_analyzer", analyzer)
    monkeypatch.setattr(pii_scrubber, "_anonymizer", anonymizer)
    monkeypatch.setattr(pii_scrubber, "_get_operator_config", lambda: {})

    def attr(key, kind, value):
        return {"key": key, "value": {kind: value}}

    spans = []
    for i, cost in enumerate((None, 0, 0.75), start=1):
        attrs = [
            attr("gen_ai.operation.name", "string_value", "chat"),
            attr("gen_ai.request.model", "string_value", custom_rate.user_model_id),
            attr("gen_ai.usage.input_tokens", "int_value", 1_000_000),
        ]
        if cost is not None:
            attrs.append(attr("gen_ai.cost.total", "double_value", cost))
        spans.append(
            {
                "trace_id": session_trace.pk.hex,
                "span_id": f"{i:016x}",
                "name": f"span-{i}",
                "start_time_unix_nano": 1_750_000_000_000_000_000,
                "end_time_unix_nano": 1_750_000_000_001_000_000,
                "attributes": attrs,
            }
        )
    resource = {
        "attributes": [
            attr("project_name", "string_value", observe_project.name),
            attr("project_type", "string_value", "observe"),
        ]
    }
    payload = json.dumps(
        {"resource_spans": [{"resource": resource, "scope_spans": [{"spans": spans}]}]}
    ).encode()
    monkeypatch.setattr(
        trace_ingestion.payload_storage, "retrieve", lambda key: payload
    )
    emit = Mock()
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", emit)
    org = str(observe_project.organization_id)
    # Run the actual activity body inside the pytest-managed database transaction.
    run = inspect.unwrap(trace_ingestion.bulk_create_observation_span_task)
    args = ("rate-test", org, str(user.pk), str(observe_project.workspace_id))
    if rate_error:
        # The rate read pricing makes (otel._custom_model_pricing).
        monkeypatch.setattr(
            CustomAIModel.no_workspace_objects,
            "filter",
            Mock(side_effect=ValueError(model)),
        )
        with capture_logs() as logs, pytest.raises(ValueError) as caught:
            run(*args)
        assert model not in str(caught.value)
        assert model not in json.dumps(logs, default=str)
        assert not ObservationSpan.objects.filter(trace=session_trace).exists()
        emit.assert_not_called()
        return
    with capture_logs() as logs:
        run(*args)
    if redact:
        assert model not in json.dumps(logs, default=str)
    assert dict(
        ObservationSpan.objects.filter(trace=session_trace).values_list("name", "cost")
    ) == {"span-1": 2.5, "span-2": 0, "span-3": 0.75}
    expected = "<EMAIL_ADDRESS>" if redact else model
    for span in ObservationSpan.objects.filter(trace=session_trace):
        assert span.model == expected
        for attrs in (span.span_attributes, span.eval_attributes):
            assert expected in attrs.values()
            if redact:
                assert model not in json.dumps(attrs)
    emit.assert_called_once_with(
        organization_id=org,
        num_traces=1,
        num_spans=3,
        payload_bytes=len(payload),
        source="trace_span",
    )


@pytest.mark.django_db
def test_otlp_bulk_activity_stores_no_price_as_zero(
    observe_project, session_trace, custom_rate, user, monkeypatch
):
    """The batch writer stores what the synchronous one does: zero when no
    price was found, labelled unknown on a qualified span, and zero for a
    reported zero or a configured zero rate, under the label of its source."""
    from tracer.utils import trace_ingestion

    free_rate = CustomAIModel.objects.create(
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        user=user,
        user_model_id="parcel-free-fixture",
        provider="openai",
        input_token_cost=0,
        output_token_cost=0,
    )

    def attr(key, kind, value):
        return {"key": key, "value": {kind: value}}

    cases = {
        "rate": (custom_rate.user_model_id, None),
        "zero rate": (free_rate.user_model_id, None),
        "no rate": ("parcel-unpriced-fixture", None),
        "reported zero": ("parcel-unpriced-fixture", 0),
    }
    spans = []
    for i, (name, (model, reported)) in enumerate(cases.items(), start=1):
        attrs = [
            attr("fi.normalization.profile", "string_value", "synthetic"),
            attr("gen_ai.operation.name", "string_value", "chat"),
            attr("gen_ai.request.model", "string_value", model),
            attr("gen_ai.usage.input_tokens", "int_value", 1_000_000),
        ]
        if reported is not None:
            attrs.append(attr("gen_ai.cost.total", "double_value", reported))
        spans.append(
            {
                "trace_id": session_trace.pk.hex,
                "span_id": f"{i:016x}",
                "name": name,
                "start_time_unix_nano": 1_750_000_000_000_000_000,
                "end_time_unix_nano": 1_750_000_000_001_000_000,
                "attributes": attrs,
            }
        )
    resource = {
        "attributes": [
            attr("project_name", "string_value", observe_project.name),
            attr("project_type", "string_value", "observe"),
        ]
    }
    payload = json.dumps(
        {"resource_spans": [{"resource": resource, "scope_spans": [{"spans": spans}]}]}
    ).encode()
    monkeypatch.setattr(
        trace_ingestion.payload_storage, "retrieve", lambda key: payload
    )
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", Mock())
    inspect.unwrap(trace_ingestion.bulk_create_observation_span_task)(
        "no-price-cost-test",
        str(observe_project.organization_id),
        str(user.pk),
        str(observe_project.workspace_id),
    )
    stored = {
        span.name: (span.cost, span.span_attributes.get("fi.cost.kind"))
        for span in ObservationSpan.objects.filter(trace=session_trace)
    }
    assert stored == {
        "rate": (2.5, "estimated"),
        "zero rate": (0.0, "estimated"),
        "no rate": (0.0, "unknown"),
        "reported zero": (0.0, "provider_reported"),
    }


@pytest.mark.django_db
@pytest.mark.parametrize("owner", ["project", "viewer"])
def test_span_cost_uses_its_own_projects_workspace(
    auth_client, organization, user, workspace, monkeypatch, owner
):
    """A viewer in workspace A reads spans of a project stored in workspace B.

    Each span is priced with the custom models visible from its own project's
    workspace as stored: B's model prices it, and A's model never does. A
    project stored without a workspace gets no custom rate at all, not the
    viewer's or the request's default workspace.
    """
    from model_hub.models.ai_model import AIModel
    from tfc.middleware.workspace_context import set_workspace_context
    from tracer.models.project import Project
    from tracer.models.trace import Trace
    from tracer.utils import otel
    from tracer.utils.create_otel_span import create_single_otel_span

    _catalogue(monkeypatch, {})
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    suffix = uuid.uuid4().hex
    owner_workspace = Workspace.objects.create(
        name=f"Owner {suffix}", organization=organization, created_by=user
    )
    project = Project.objects.create(
        name=f"own-scope-{suffix}",
        organization=organization,
        workspace=owner_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    model = f"own-scope-model-{suffix}"
    # One live row per name in an organization: it is either B's or A's.
    CustomAIModel.objects.create(
        organization=organization,
        workspace=owner_workspace if owner == "project" else workspace,
        user=user,
        user_model_id=model,
        provider="openai",
        input_token_cost=2.5,
        output_token_cost=0,
    )
    seen = []
    pricing = otel._custom_model_pricing

    def recording_pricing(organization_id, scope, name, at=None):
        seen.append(getattr(scope, "pk", None))
        return pricing(organization_id, scope, name, at)

    monkeypatch.setattr(otel, "_custom_model_pricing", recording_pricing)

    def otel_span():
        return {
            "trace_id": uuid.uuid4().hex,
            "span_id": uuid.uuid4().hex,
            "parent_id": None,
            "name": "own scope",
            "start_time": 1_700_000_000_000_000_000,
            "end_time": 1_700_000_001_000_000_000,
            "attributes": {
                "fi.normalization.profile": "synthetic",
                "fi.span.kind": "LLM",
                "llm.model_name": model,
                "llm.token_count.prompt": 1_000_000,
            },
            "events": [],
            "status": "OK",
            "project_name": project.name,
            "project_type": "observe",
        }

    def check(cost, attributes):
        # Without a visible rate the span stores 0, labelled unknown.
        kind = attributes.get("fi.cost.kind")
        if owner == "project":
            assert cost == pytest.approx(2.5)
            assert kind == "estimated"
        else:
            assert cost == 0.0
            assert kind == "unknown"

    # The synchronous writer.
    span = create_single_otel_span(
        otel_span(),
        str(organization.id),
        user_id=None,
        workspace_id=str(owner_workspace.id),
    )
    span.refresh_from_db()
    assert span.project_id == project.id
    check(span.cost, span.span_attributes)

    # The batch converter.
    row = otel._convert_single_span(
        otel_span(),
        {(project.name, str(organization.id), "observe"): project},
        {},
        str(organization.id),
    )["observation_span"]
    check(row["cost"], row["span_attributes"])
    assert seen and set(seen) == {owner_workspace.pk}
    assert workspace.pk not in seen

    # The span endpoint, for a project stored without a workspace, with a
    # model of the viewer's workspace A.
    seen.clear()
    viewer_model = f"viewer-model-{suffix}"
    CustomAIModel.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        user_model_id=viewer_model,
        provider="openai",
        input_token_cost=2.5,
        output_token_cost=0,
    )
    unscoped = Project.objects.create(
        name=f"unscoped-{suffix}",
        organization=organization,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    # A save assigns the current workspace; clear it as a legacy row has none.
    Project.no_workspace_objects.filter(pk=unscoped.pk).update(workspace=None)
    unscoped_trace = Trace.objects.create(project=unscoped, name="unscoped trace")
    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {
            "spans": [
                {
                    "name": "unscoped",
                    "project": str(unscoped.pk),
                    "trace": str(unscoped_trace.pk),
                    "observation_type": "llm",
                    "model": viewer_model,
                    "prompt_tokens": 1_000_000,
                }
            ]
        },
        format="json",
    )
    assert response.status_code == 200
    stored = ObservationSpan.no_workspace_objects.get(
        trace=unscoped_trace, name="unscoped"
    )
    assert stored.cost == 0
    assert seen == [None]


@pytest.mark.django_db
def test_legacy_pricing_cache_entries_are_never_read(
    organization, user, workspace, monkeypatch
):
    """Older cache key shapes hold a rate for workspace A. A lookup for
    workspace B, or for A, misses: only the current key shape is read or
    written, and the older entries are left to expire untouched."""
    from tracer.utils import otel

    _catalogue(monkeypatch, {})
    model = f"legacy-{uuid.uuid4().hex}"
    other = Workspace.objects.create(
        name=f"Legacy {model}", organization=organization, created_by=user
    )
    rate = {"input_cost": 100.0, "output_cost": 0.0}
    from model_hub.models.custom_models import model_name_hash

    digest = model_name_hash(model, organization.id)
    old_keys = [
        f"custom_model_pricing:{organization.id}:{model}",
        f"custom_model_pricing:{organization.id}:{workspace.id}:{model}",
        # The v2 key names the model as sent; v3 held a single unversioned rate.
        f"custom_model_pricing:v2:{organization.id}:{workspace.id}:{model}",
        f"custom_model_pricing:v3:{organization.id}:{workspace.id}:{digest}",
    ]
    for key in old_keys:
        cache.set(key, rate, 86400)

    keys = []

    class RecordingCache:
        def get(self, key):
            keys.append(key)
            return cache.get(key)

        def get_many(self, many):
            keys.extend(many)
            return cache.get_many(many)

        def add(self, key, value, timeout):
            keys.append(key)
            return cache.add(key, value, timeout)

        def set(self, key, value, timeout):
            keys.append(key)
            cache.set(key, value, timeout)

    monkeypatch.setattr(otel, "cache", RecordingCache())
    for scope in (other, workspace):
        kwargs = {
            "prompt_tokens": 1_000,
            "completion_tokens": 0,
            "model": model,
            "organization_id": str(organization.id),
            "project_type": "observe",
            "workspace": scope,
        }
        assert calculate_cost_from_tokens(**kwargs) == 0
        assert calculate_cost_from_tokens(**kwargs, unavailable=None) is None
    assert keys
    assert all(key.startswith("custom_model_pricing:v4:") for key in keys), keys
    assert not any(model in key for key in keys), keys
    for key in old_keys:
        assert cache.get(key) == rate


@pytest.mark.django_db
def test_scheduled_custom_price_applies_from_its_effective_time(
    organization,
    user,
    workspace,
    monkeypatch,
    django_assert_num_queries,
    django_capture_on_commit_callbacks,
):
    from datetime import timedelta

    from django.utils import timezone

    from model_hub.services.custom_model_prices import add_price

    cache.clear()
    _catalogue(monkeypatch, {})
    now = timezone.now()
    with django_capture_on_commit_callbacks(execute=True):
        model = CustomAIModel.no_workspace_objects.create(
            organization=organization,
            user=user,
            workspace=workspace,
            user_model_id="acme-scheduled",
            provider="openai",
            input_token_cost=1.0,
            output_token_cost=2.0,
            key_config={"key": "test-key"},
        )
        add_price(
            model,
            {
                "input_token_cost": 100.0,
                "output_token_cost": 200.0,
                "effective_from": now + timedelta(minutes=2),
            },
            created_by=user,
        )

    before = calculate_cost_from_tokens(
        prompt_tokens=1_000_000,
        completion_tokens=0,
        model="acme-scheduled",
        organization_id=str(organization.id),
        project_type="observe",
        workspace=workspace,
        at=now + timedelta(minutes=1),
    )
    assert before == pytest.approx(1.0)

    # Warm cache already holds the future row; no DB query is needed.
    with django_assert_num_queries(0):
        after = calculate_cost_from_tokens(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            model="acme-scheduled",
            organization_id=str(organization.id),
            project_type="observe",
            workspace=workspace,
            at=now + timedelta(minutes=3),
        )
    assert after == pytest.approx(100.0)


@pytest.mark.django_db
def test_backdated_late_spans_only_price_prices_late_spans_in_window(
    organization,
    user,
    workspace,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    from datetime import timedelta

    from model_hub.services.custom_model_prices import add_price

    cache.clear()
    _catalogue(monkeypatch, {})
    with django_capture_on_commit_callbacks(execute=True):
        model = CustomAIModel.no_workspace_objects.create(
            organization=organization,
            user=user,
            workspace=workspace,
            user_model_id="acme-backdated",
            provider="openai",
            input_token_cost=1.0,
            output_token_cost=2.0,
            key_config={"key": "test-key"},
        )
        created = model.created_at
        add_price(
            model,
            {
                "input_token_cost": 100.0,
                "output_token_cost": 200.0,
                "effective_from": created - timedelta(hours=1),
                "late_spans_only": True,
            },
            created_by=user,
        )

    late = calculate_cost_from_tokens(
        prompt_tokens=1_000_000,
        completion_tokens=0,
        model="acme-backdated",
        organization_id=str(organization.id),
        project_type="observe",
        workspace=workspace,
        at=created - timedelta(minutes=30),
    )
    current = calculate_cost_from_tokens(
        prompt_tokens=1_000_000,
        completion_tokens=0,
        model="acme-backdated",
        organization_id=str(organization.id),
        project_type="observe",
        workspace=workspace,
        at=created + timedelta(minutes=1),
    )
    assert late == pytest.approx(100.0)
    assert current == pytest.approx(1.0)


@pytest.mark.django_db
def test_custom_price_without_history_uses_columns(
    organization, user, workspace, monkeypatch, django_assert_num_queries
):
    cache.clear()
    _catalogue(monkeypatch, {})
    model = CustomAIModel.no_workspace_objects.create(
        organization=organization,
        user=user,
        workspace=workspace,
        user_model_id="acme-no-history",
        provider="openai",
        input_token_cost=4.0,
        output_token_cost=8.0,
        key_config={"key": "test-key"},
    )
    model.price_history.all().delete()
    cache.clear()

    cold = calculate_cost_from_tokens(
        prompt_tokens=1_000_000,
        completion_tokens=0,
        model="acme-no-history",
        organization_id=str(organization.id),
        project_type="observe",
        workspace=workspace,
    )
    assert cold == pytest.approx(4.0)
    with django_assert_num_queries(0):
        warm = calculate_cost_from_tokens(
            prompt_tokens=1_000_000,
            completion_tokens=0,
            model="acme-no-history",
            organization_id=str(organization.id),
            project_type="observe",
            workspace=workspace,
        )
    assert warm == pytest.approx(4.0)


@pytest.mark.django_db
def test_cold_custom_model_pricing_does_not_decrypt_credentials(monkeypatch):
    cache.clear()
    org = Organization.objects.create(name="No Decrypt Pricing Org")
    user = User.objects.create_user(
        email=f"no-decrypt-{uuid.uuid4().hex[:8]}@example.com",
        password="password123",
    )
    workspace = Workspace.objects.create(
        name="No Decrypt Pricing Workspace",
        organization=org,
        created_by=user,
    )
    CustomAIModel.objects.create(
        user_model_id="no-decrypt-custom-llm",
        provider="openai",
        input_token_cost=4.00,
        output_token_cost=12.00,
        organization=org,
        workspace=workspace,
        user=user,
        key_config={"key": "synthetic-cred-value"},
    )
    cache.clear()

    def _fail_decrypt(*args, **kwargs):
        raise AssertionError("custom model pricing must not decrypt credentials")

    monkeypatch.setattr(
        "model_hub.models.custom_models.decrypt_credential_json", _fail_decrypt
    )

    cost = calculate_cost_from_tokens(
        prompt_tokens=1_000_000,
        completion_tokens=500_000,
        model="no-decrypt-custom-llm",
        organization_id=org.id,
        workspace=workspace,
        project_type="observe",
    )

    assert cost == pytest.approx(10.00)


@pytest.mark.django_db
def test_custom_rate_is_the_price_in_effect_at_the_span_start(
    organization,
    user,
    workspace,
    monkeypatch,
    django_assert_num_queries,
    django_capture_on_commit_callbacks,
):
    """A price saved with a later start applies to spans from that start on,
    and one saved for late spans to spans of that window, from one lookup."""
    from tracer.utils import otel

    _catalogue(monkeypatch, {})
    now = timezone.now()
    name = f"dated-{uuid.uuid4().hex}"
    custom = CustomAIModel.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        user_model_id=name,
        provider="openai",
        input_token_cost=1.0,
        output_token_cost=2.0,
    )

    def cost(at, prompt=1_000_000, completion=1_000_000):
        return calculate_cost_from_tokens(
            prompt_tokens=prompt,
            completion_tokens=completion,
            model=name,
            organization_id=str(organization.id),
            project_type="observe",
            workspace=workspace,
            at=at,
        )

    assert cost(now) == pytest.approx(3.0)
    later = now + timedelta(hours=1)
    earlier = custom.created_at - timedelta(hours=1)
    with django_capture_on_commit_callbacks(execute=True):
        for start, rate, late_only in ((later, 100.0, False), (earlier, 10.0, True)):
            add_price(
                custom,
                {
                    "effective_from": start,
                    "input_token_cost": rate,
                    "output_token_cost": 2 * rate,
                    "late_spans_only": late_only,
                },
                created_by=user,
            )
    # The clock, for a span without a time, is before the later price.
    assert cost(None) == pytest.approx(3.0)
    with django_assert_num_queries(0):
        assert cost(later - timedelta(microseconds=1)) == pytest.approx(3.0)
        assert cost(later) == pytest.approx(300.0)
        assert cost(later + timedelta(days=1), completion=0) == pytest.approx(100.0)
        assert cost(earlier) == pytest.approx(30.0)
        # Before every price, the earliest one applies.
        assert cost(earlier - timedelta(days=1)) == pytest.approx(30.0)

    # Through the span's own start time, as the span writers read it.
    for start, expected in ((now, 1.0), (later, 100.0)):
        attributes = {"fi.normalization.profile": "synthetic"}
        otel_span = {"start_time": (int(start.timestamp()) + 60) * 1_000_000_000}
        assert calculate_cost(
            attributes,
            1_000_000,
            0,
            name,
            str(organization.id),
            project_type="observe",
            workspace=workspace,
            at=otel._span_priced_at(otel_span),
        ) == pytest.approx(expected)
        assert attributes["fi.cost.kind"] == "estimated"


@pytest.mark.django_db
def test_custom_rate_without_dated_prices_is_the_models_own(
    organization, user, workspace, monkeypatch
):
    """A model without price history, and a cached rate that lists none, are
    priced at the model's own rates; every cached rate still names them."""
    _catalogue(monkeypatch, {})
    name = f"undated-{uuid.uuid4().hex}"
    custom = CustomAIModel.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        user_model_id=name,
        provider="openai",
        input_token_cost=4.0,
        output_token_cost=8.0,
    )
    custom.price_history.all().delete()
    kwargs = {
        "prompt_tokens": 1_000_000,
        "completion_tokens": 0,
        "model": name,
        "organization_id": str(organization.id),
        "project_type": "observe",
        "workspace": workspace,
    }
    key = custom_model_pricing_cache_key(
        organization.id, workspace.pk, model_name_hash(name, str(organization.id))
    )
    assert calculate_cost_from_tokens(**kwargs) == pytest.approx(4.0)
    cached = cache.get(key)
    assert (cached["input_cost"], cached["output_cost"]) == (4.0, 8.0)
    cache.set(key, {**cached, "input_cost": 5.0, "output_cost": 0.0}, 60)
    assert calculate_cost_from_tokens(**kwargs) == pytest.approx(5.0)


PATTERN_CASES = json.loads(
    open(
        os.path.join(os.path.dirname(__file__), "fixtures", "custom_pattern_cases.json")
    ).read()
)
# One pattern row: acme-* priced at 1 per million input tokens.
ACME_ROW = {
    "user_model_id": "acme-1",
    "match_pattern": "acme-*",
    "match_priority": 0,
    "input": 1,
}


def _pattern_rows(organization, workspace, user, rows):
    """Create *rows* in order, each one older than the next."""
    from datetime import timedelta

    from django.utils import timezone

    start = timezone.now() - timedelta(days=1)
    for index, row in enumerate(rows):
        model = CustomAIModel.objects.create(
            organization=organization,
            workspace=workspace,
            user=user,
            user_model_id=row["user_model_id"],
            match_pattern=row["match_pattern"],
            match_priority=row["match_priority"],
            provider="openai",
            input_token_cost=row["input"],
            output_token_cost=0,
        )
        CustomAIModel.all_objects.filter(pk=model.pk).update(
            created_at=start + timedelta(minutes=index)
        )


@pytest.mark.django_db
@pytest.mark.parametrize("case", PATTERN_CASES, ids=[c["name"] for c in PATTERN_CASES])
def test_pattern_cases(organization, workspace, user, case):
    """The shared case table, also run against fi-collector's query."""
    from tracer.utils.otel import _custom_model_pricing

    cache.clear()
    _pattern_rows(organization, workspace, user, case["rows"])
    pricing = _custom_model_pricing(organization.pk, workspace, case["model"])
    assert (pricing and pricing["input_cost"]) == case["expected"]


@pytest.mark.django_db
def test_pattern_row_in_another_workspace_is_not_used(organization, workspace, user):
    from tracer.utils.otel import _custom_model_pricing

    cache.clear()
    first, second = (
        Workspace.objects.create(
            name=f"Pattern {name}", organization=organization, created_by=user
        )
        for name in ("A", "B")
    )
    _pattern_rows(
        organization,
        first,
        user,
        [ACME_ROW],
    )
    assert _custom_model_pricing(organization.pk, first, "acme-2")["input_cost"] == 1
    assert _custom_model_pricing(organization.pk, second, "acme-2") is None


@pytest.mark.django_db
def test_entry_cached_under_an_older_generation_is_a_miss(
    organization, workspace, user
):
    from model_hub.models.custom_models import (
        custom_model_pattern_generation_key,
        custom_model_pricing_cache_key,
        model_name_hash,
    )
    from tracer.utils.otel import _custom_model_pricing

    cache.clear()
    generation_key = custom_model_pattern_generation_key(organization.pk)
    cache.set(generation_key, "current", None)
    cache.set(
        custom_model_pricing_cache_key(
            organization.pk, workspace.pk, model_name_hash("acme-2", organization.pk)
        ),
        {"not_found": True, "gen": "older"},
        86400,
    )
    _pattern_rows(
        organization,
        workspace,
        user,
        [ACME_ROW],
    )
    pricing = _custom_model_pricing(organization.pk, workspace, "acme-2")
    assert pricing["input_cost"] == 1


@pytest.mark.django_db
def test_evicted_generation_never_serves_older_entries(organization, workspace, user):
    from model_hub.models.custom_models import custom_model_pattern_generation_key
    from tracer.utils.otel import _custom_model_pricing

    cache.clear()
    assert _custom_model_pricing(organization.pk, workspace, "acme-2") is None
    # A pattern row lands without its bump reaching the cache (evicted key).
    _pattern_rows(
        organization,
        workspace,
        user,
        [ACME_ROW],
    )
    generation_key = custom_model_pattern_generation_key(organization.pk)
    cache.delete(generation_key)

    pricing = _custom_model_pricing(organization.pk, workspace, "acme-2")
    assert pricing["input_cost"] == 1
    assert cache.get(generation_key)


@pytest.mark.django_db
def test_pattern_pricing_through_a_cache_outage(
    organization, workspace, user, monkeypatch
):
    from tracer.utils import otel

    writes = []

    class DownCache:
        def get_many(self, keys):
            raise ConnectionError("cache unavailable")

        def add(self, key, value, timeout):
            raise ConnectionError("cache unavailable")

        def get(self, key):
            raise ConnectionError("cache unavailable")

        def set(self, key, value, timeout):
            writes.append(key)

    _pattern_rows(
        organization,
        workspace,
        user,
        [ACME_ROW],
    )
    monkeypatch.setattr(otel, "cache", DownCache())
    assert otel._custom_model_pricing(organization.pk, workspace, "acme-2") == {
        "input_cost": 1.0,
        "output_cost": 0.0,
    }
    assert writes == []
