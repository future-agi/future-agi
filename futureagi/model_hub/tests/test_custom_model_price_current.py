"""A custom model's price is the one effective now, never a stale column."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from agentic_eval.core_evals.fi_utils.token_count_helper import custom_model_pricing
from model_hub.models.custom_models import CustomAIModel, CustomAIModelPrice
from model_hub.tests.test_custom_model_saved_price import (
    COMPLETION_TOKENS,
    CUSTOM_MODEL,
    PROMPT_TOKENS,
    run_cell,
    save_custom_model,
)

pytestmark = pytest.mark.django_db

BASE = "/model-hub/custom_models"


def _model_with_price_in_effect(organization, workspace, user, name="current-model"):
    """Columns hold 1/2; a price 3/6 took effect an hour ago without touching them."""
    model = save_custom_model(organization, workspace, user, name, 1.0, 2.0)
    model.price_history.update(effective_from=timezone.now() - timedelta(days=2))
    CustomAIModelPrice.objects.create(
        custom_model=model,
        effective_from=timezone.now() - timedelta(hours=1),
        input_token_cost=3.0,
        output_token_cost=6.0,
    )
    model.refresh_from_db()
    assert (model.input_token_cost, model.output_token_cost) == (1.0, 2.0)
    return model


def test_an_edit_of_one_price_keeps_the_other_from_the_price_in_effect(
    organization, workspace, user
):
    model = _model_with_price_in_effect(organization, workspace, user)

    # The old form sends the stale output column back with the new input.
    model.input_token_cost = 4.0
    model.save()

    latest = model.price_history.order_by("-effective_from").first()
    assert (latest.input_token_cost, latest.output_token_cost) == (4.0, 6.0)
    now = model.price_at()
    assert (now.input_token_cost, now.output_token_cost) == (4.0, 6.0)


def test_the_columns_follow_the_price_after_an_edit(organization, workspace, user):
    model = _model_with_price_in_effect(organization, workspace, user, "column-model")
    model.input_token_cost = 4.0
    model.save()

    model.refresh_from_db()
    assert (model.input_token_cost, model.output_token_cost) == (4.0, 6.0)


def test_saved_price_reads_the_price_in_effect(organization, workspace, user):
    _model_with_price_in_effect(organization, workspace, user, "saved-price-model")

    assert custom_model_pricing("saved-price-model", organization.id) == {
        "input_per_1M_tokens": 3.0,
        "output_per_1M_tokens": 6.0,
    }


def test_a_prompt_cell_is_priced_at_the_price_in_effect(organization, workspace, user):
    save_custom_model(organization, workspace, user, CUSTOM_MODEL, 1000.0, 2000.0)
    model = CustomAIModel.objects.get(user_model_id=CUSTOM_MODEL)
    model.price_history.update(effective_from=timezone.now() - timedelta(days=2))
    CustomAIModelPrice.objects.create(
        custom_model=model,
        effective_from=timezone.now() - timedelta(hours=1),
        input_token_cost=3000.0,
        output_token_cost=4000.0,
    )

    cost = run_cell(organization.id, CUSTOM_MODEL, "support-tuned-deployment")

    assert cost["pricing_source"] == "custom_model"
    assert cost["total_cost"] == pytest.approx(
        (PROMPT_TOKENS * 3000.0 + COMPLETION_TOKENS * 4000.0) / 1e6
    )


def test_a_custom_endpoint_handler_loads_the_price_in_effect(
    organization, workspace, user
):
    from agentic_eval.core_evals.run_prompt.runprompt_handlers import (
        ModelHandlerContext,
    )
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.custom_model_handler import (
        CustomModelHandler,
    )

    model = _model_with_price_in_effect(organization, workspace, user, "handler-model")
    model.key_config = {"endpoint_url": "https://example.invalid/v1", "headers": {}}
    model.save(update_fields=["key_config"])
    context = ModelHandlerContext(
        model="handler-model",
        messages=[{"role": "user", "content": "hi"}],
        organization_id=str(organization.id),
        provider="custom",
    )
    handler = CustomModelHandler.__new__(CustomModelHandler)
    handler.context = context
    with patch(
        "model_hub.utils.model_endpoints.custom_endpoint_from_config",
        return_value=("https://example.invalid/v1", {}),
    ):
        handler._load_custom_model_config()

    assert handler._custom_model_config["input_token_cost"] == 3.0
    assert handler._custom_model_config["output_token_cost"] == 6.0


# --- backdated prices --------------------------------------------------------


def _post(auth_client, model, effective_from, **extra):
    return auth_client.post(
        f"{BASE}/{model.id}/prices/",
        {
            "effective_from": effective_from.isoformat(),
            "input_token_cost": 10,
            "output_token_cost": 20,
            **extra,
        },
        format="json",
    )


def test_a_price_dated_in_the_past_is_refused(
    auth_client, organization, workspace, user
):
    model = save_custom_model(organization, workspace, user, "backdate-a", 1.0, 2.0)

    response = _post(auth_client, model, timezone.now() - timedelta(days=30))

    assert response.status_code == 400, response.data
    assert model.price_history.count() == 1


def test_a_price_within_the_clock_skew_is_accepted(
    auth_client, organization, workspace, user
):
    model = save_custom_model(organization, workspace, user, "backdate-b", 1.0, 2.0)
    model.price_history.update(effective_from=timezone.now() - timedelta(days=2))

    response = _post(auth_client, model, timezone.now() - timedelta(minutes=1))

    assert response.status_code == 200, response.data
    assert model.price_history.count() == 2


def test_a_past_price_needs_the_late_spans_only_flag(
    auth_client, organization, workspace, user
):
    model = save_custom_model(organization, workspace, user, "backdate-c", 1.0, 2.0)
    model.price_history.update(effective_from=timezone.now() - timedelta(days=40))
    when = timezone.now() - timedelta(days=30)

    assert _post(auth_client, model, when).status_code == 400
    response = _post(auth_client, model, when, late_spans_only=True)

    assert response.status_code == 200, response.data
    assert model.price_history.count() == 2


def test_a_future_price_does_not_need_the_flag(
    auth_client, organization, workspace, user
):
    model = save_custom_model(organization, workspace, user, "backdate-d", 1.0, 2.0)

    response = _post(auth_client, model, timezone.now() + timedelta(days=3))

    assert response.status_code == 200, response.data


# --- the edit form's read ----------------------------------------------------


def test_the_detail_view_shows_the_price_in_effect_without_a_save(
    auth_client, organization, workspace, user
):
    model = _model_with_price_in_effect(organization, workspace, user, "detail-model")

    response = auth_client.get(f"{BASE}/edit/", {"id": str(model.id)})

    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert (result["input_token_cost"], result["output_token_cost"]) == (3.0, 6.0)
