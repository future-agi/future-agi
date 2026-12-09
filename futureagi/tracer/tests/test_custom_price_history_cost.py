"""Custom model pricing honours effective-dated prices and cache/reasoning
rates (row 59), asserted against the shared Go/Django fixture."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from django.utils import timezone

from model_hub.models.custom_models import CustomAIModel, CustomAIModelPrice
from tracer.utils.otel import (
    SpanAttributes,
    calculate_cost,
    calculate_cost_from_tokens,
)

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = json.loads(
    (ROOT / "fi-collector/pkg/pricing/testdata/custom_price_history.json").read_text()
)
USAGE = FIXTURE["usage"]
PROMPT = USAGE["input"] + USAGE["cache_read"] + USAGE["cache_write"]
COMPLETION = USAGE["output"] + USAGE["reasoning"]
MODEL = "acme-history-model"
DETAIL_FIELDS = (
    "cache_read_token_cost",
    "cache_write_token_cost",
    "reasoning_token_cost",
)


def _dt(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _attrs():
    return {
        "gen_ai.usage.cache_read_tokens": USAGE["cache_read"],
        "gen_ai.usage.cache_write_tokens": USAGE["cache_write"],
        "gen_ai.usage.reasoning_tokens": USAGE["reasoning"],
    }


@pytest.fixture
def custom_model(organization, workspace, user):
    model = CustomAIModel.objects.create(
        user_model_id=MODEL,
        provider="openai",
        input_token_cost=99.0,
        output_token_cost=99.0,
        organization=organization,
        workspace=workspace,
        user=user,
        key_config={"key": "sk-test-not-real"},
    )
    model.price_history.all().delete()
    return model


def _load_fixture_prices(model):
    for price in FIXTURE["prices"]:
        CustomAIModelPrice.objects.create(
            custom_model=model,
            effective_from=_dt(price["effective_from"]),
            input_token_cost=price["input_token_cost"],
            output_token_cost=price["output_token_cost"],
            **{field: price[field] for field in DETAIL_FIELDS},
        )


@pytest.mark.django_db
@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda c: c["name"])
def test_detailed_cost_matches_fixture(custom_model, organization, case):
    _load_fixture_prices(custom_model)
    attrs = _attrs()
    cost = calculate_cost(
        attrs,
        PROMPT,
        COMPLETION,
        MODEL,
        str(organization.id),
        span_time=_dt(case["span_time"]),
    )
    assert cost == pytest.approx(case["want_total"], abs=1e-12)
    # Custom path writes no per-bucket cost attributes.
    for key in (
        SpanAttributes.COST_CACHE_READ,
        SpanAttributes.COST_CACHE_WRITE,
        SpanAttributes.COST_REASONING,
    ):
        assert key not in attrs


@pytest.mark.django_db
@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda c: c["name"])
def test_two_count_cost_matches_fixture(custom_model, organization, case):
    _load_fixture_prices(custom_model)
    span_time = _dt(case["span_time"])
    cost = calculate_cost_from_tokens(
        PROMPT, COMPLETION, MODEL, str(organization.id), span_time=span_time
    )
    assert cost == pytest.approx(case["want_two_count_total"], abs=1e-12)
    # calculate_cost without detail counts takes the two-count path too.
    cost = calculate_cost(
        {}, PROMPT, COMPLETION, MODEL, str(organization.id), span_time=span_time
    )
    assert cost == pytest.approx(case["want_two_count_total"], abs=1e-12)


@pytest.mark.django_db
def test_explicit_zero_detail_rates_are_free(custom_model, organization):
    CustomAIModelPrice.objects.create(
        custom_model=custom_model,
        effective_from=_dt("2026-01-01T00:00:00Z"),
        input_token_cost=1.0,
        output_token_cost=2.0,
        cache_read_token_cost=0.0,
        cache_write_token_cost=0.0,
        reasoning_token_cost=0.0,
    )
    cost = calculate_cost(
        _attrs(),
        PROMPT,
        COMPLETION,
        MODEL,
        str(organization.id),
        span_time=_dt("2026-02-01T00:00:00Z"),
    )
    want = USAGE["input"] * 1.0 / 1e6 + USAGE["output"] * 2.0 / 1e6
    assert cost == pytest.approx(want, abs=1e-12)


@pytest.mark.django_db
def test_model_without_history_uses_columns_with_fallback_rates(
    custom_model, organization
):
    CustomAIModel.objects.filter(pk=custom_model.pk).update(
        input_token_cost=1.0, output_token_cost=2.0
    )
    cost = calculate_cost(_attrs(), PROMPT, COMPLETION, MODEL, str(organization.id))
    assert cost == pytest.approx(0.0042, abs=1e-12)
    assert calculate_cost_from_tokens(
        PROMPT, COMPLETION, MODEL, str(organization.id)
    ) == pytest.approx(0.0042, abs=1e-12)


@pytest.mark.django_db
def test_default_span_time_is_now(custom_model, organization):
    now = timezone.now()
    CustomAIModelPrice.objects.create(
        custom_model=custom_model,
        effective_from=now - timedelta(days=10),
        input_token_cost=1.0,
        output_token_cost=1.0,
    )
    CustomAIModelPrice.objects.create(
        custom_model=custom_model,
        effective_from=now - timedelta(days=1),
        input_token_cost=5.0,
        output_token_cost=5.0,
    )
    CustomAIModelPrice.objects.create(
        custom_model=custom_model,
        effective_from=now + timedelta(days=10),
        input_token_cost=50.0,
        output_token_cost=50.0,
    )
    org = str(organization.id)
    assert calculate_cost_from_tokens(1_000_000, 0, MODEL, org) == pytest.approx(5.0)
    assert calculate_cost_from_tokens(
        1_000_000, 0, MODEL, org, span_time=now - timedelta(days=5)
    ) == pytest.approx(1.0)
    assert calculate_cost(
        {}, 1_000_000, 0, MODEL, org, span_time=now + timedelta(days=11)
    ) == pytest.approx(50.0)
