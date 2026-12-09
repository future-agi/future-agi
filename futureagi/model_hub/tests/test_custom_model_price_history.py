"""Effective-dated custom model prices (row 59): selection, writes and the
custom_models/<id>/prices/ endpoint.

Selection is checked against the Go/Django shared fixture
fi-collector/pkg/pricing/testdata/custom_price_history.json.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from model_hub.models.custom_models import CustomAIModel, CustomAIModelPrice

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = json.loads(
    (ROOT / "fi-collector/pkg/pricing/testdata/custom_price_history.json").read_text()
)
BASE_URL = "/model-hub"
DETAIL_FIELDS = (
    "cache_read_token_cost",
    "cache_write_token_cost",
    "reasoning_token_cost",
)


def _dt(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _model(organization, workspace, user, name="history-model", **kwargs):
    defaults = {"input_token_cost": 1.0, "output_token_cost": 2.0}
    defaults.update(kwargs)
    return CustomAIModel.objects.create(
        user_model_id=name,
        provider="openai",
        organization=organization,
        workspace=workspace,
        user=user,
        key_config={"key": "sk-test-not-real"},
        **defaults,
    )


def _fixture_model(organization, workspace, user):
    model = _model(organization, workspace, user)
    model.price_history.all().delete()
    for price in FIXTURE["prices"]:
        CustomAIModelPrice.objects.create(
            custom_model=model,
            effective_from=_dt(price["effective_from"]),
            input_token_cost=price["input_token_cost"],
            output_token_cost=price["output_token_cost"],
            **{field: price[field] for field in DETAIL_FIELDS},
        )
    return model


def _snapshot(model):
    return [
        (
            p.id,
            p.effective_from,
            p.input_token_cost,
            p.output_token_cost,
            *(getattr(p, f) for f in DETAIL_FIELDS),
        )
        for p in model.price_history.order_by("effective_from")
    ]


# --- selection ---------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda c: c["name"])
def test_price_at_selects_fixture_effective_price(organization, workspace, user, case):
    model = _fixture_model(organization, workspace, user)
    price = model.price_at(_dt(case["span_time"]))
    assert price.effective_from == _dt(case["want_effective_from"])


@pytest.mark.django_db
def test_price_at_without_history_uses_model_columns(organization, workspace, user):
    model = _model(
        organization, workspace, user, input_token_cost=4.0, output_token_cost=8.0
    )
    model.price_history.all().delete()
    price = model.price_at(timezone.now())
    assert (price.input_token_cost, price.output_token_cost) == (4.0, 8.0)
    assert all(getattr(price, f) is None for f in DETAIL_FIELDS)


@pytest.mark.django_db
def test_price_at_uses_at_most_two_queries(
    organization, workspace, user, django_assert_max_num_queries
):
    model = _fixture_model(organization, workspace, user)
    with django_assert_max_num_queries(2):
        model.price_at(_dt("2025-01-01T00:00:00Z"))


@pytest.mark.django_db
def test_creating_a_model_records_initial_price(organization, workspace, user):
    model = _model(
        organization, workspace, user, input_token_cost=1.5, output_token_cost=2.5
    )
    rows = list(model.price_history.all())
    assert len(rows) == 1
    assert rows[0].effective_from == model.created_at
    assert (rows[0].input_token_cost, rows[0].output_token_cost) == (1.5, 2.5)
    assert all(getattr(rows[0], f) is None for f in DETAIL_FIELDS)


# --- create / edit write paths ----------------------------------------------


@pytest.mark.django_db
@patch("model_hub.views.custom_model.validate_model_working", return_value=True)
def test_create_endpoint_records_initial_price_with_detail_rates(
    _validate, auth_client
):
    response = auth_client.post(
        f"{BASE_URL}/custom_models/create/",
        {
            "model_provider": "openai",
            "model_name": "history-create",
            "input_token_cost": 3,
            "output_token_cost": 6,
            "cache_read_token_cost": 0.3,
            "cache_write_token_cost": 0,
            "config_json": {"key": "sk-test-not-real"},
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    model = CustomAIModel.objects.get(id=response.data["result"]["data"]["id"])
    (row,) = model.price_history.all()
    assert row.effective_from == model.created_at
    assert (row.input_token_cost, row.output_token_cost) == (3, 6)
    assert row.cache_read_token_cost == 0.3
    assert row.cache_write_token_cost == 0
    assert row.reasoning_token_cost is None


@pytest.mark.django_db
def test_details_edit_appends_history_and_keeps_past_rows(
    auth_client, organization, workspace, user
):
    model = _fixture_model(organization, workspace, user)
    before = _snapshot(model)
    response = auth_client.post(
        f"{BASE_URL}/custom-models/{model.id}/",
        {"input_token_cost": 7, "output_token_cost": 14},
        format="json",
    )
    assert response.status_code == 200, response.data
    after = _snapshot(model)
    assert after[: len(before)] == before
    assert len(after) == len(before) + 1
    new = model.price_history.order_by("-effective_from").first()
    assert (new.input_token_cost, new.output_token_cost) == (7, 14)
    # Detail rates are copied from the price effective before the edit.
    assert new.cache_read_token_cost == 0.5
    assert new.cache_write_token_cost is None
    assert new.effective_from > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_patch_edit_appends_history_and_keeps_past_rows(
    auth_client, organization, workspace, user
):
    model = _model(organization, workspace, user)
    before = _snapshot(model)
    response = auth_client.patch(
        f"{BASE_URL}/custom_models/edit/",
        {"id": str(model.id), "input_token_cost": 0, "output_token_cost": 4.125},
        format="json",
    )
    assert response.status_code == 200, response.data
    after = _snapshot(model)
    assert after[:1] == before
    assert len(after) == 2
    assert (after[-1][2], after[-1][3]) == (0, 4.125)


@pytest.mark.django_db
def test_edit_without_cost_change_appends_nothing(
    auth_client, organization, workspace, user
):
    model = _model(organization, workspace, user)
    response = auth_client.post(
        f"{BASE_URL}/custom-models/{model.id}/",
        {"match_priority": 3},
        format="json",
    )
    assert response.status_code == 200, response.data
    assert model.price_history.count() == 1


# --- prices endpoint ----------------------------------------------------------


def _prices_url(model_id):
    return f"{BASE_URL}/custom_models/{model_id}/prices/"


@pytest.mark.django_db
def test_get_lists_prices_ascending(auth_client, organization, workspace, user):
    model = _fixture_model(organization, workspace, user)
    response = auth_client.get(_prices_url(model.id))
    assert response.status_code == 200, response.data
    items = response.data["result"]
    assert [_dt(i["effective_from"]) for i in items] == [
        _dt(p["effective_from"]) for p in FIXTURE["prices"]
    ]
    assert set(items[0]) == {
        "id",
        "effective_from",
        "input_token_cost",
        "output_token_cost",
        *DETAIL_FIELDS,
        "created_at",
    }
    assert items[1]["cache_write_token_cost"] == 3.75


@pytest.mark.django_db
def test_post_creates_price_and_updates_current_columns(
    auth_client, organization, workspace, user
):
    model = _model(organization, workspace, user)
    # The seeded first price starts before the backdated one below.
    model.price_history.update(effective_from=timezone.now() - timedelta(days=2))
    past = (timezone.now() - timedelta(days=1)).isoformat()
    response = auth_client.post(
        _prices_url(model.id),
        {
            "effective_from": past,
            "input_token_cost": 9,
            "output_token_cost": 18,
            "reasoning_token_cost": 0,
            "late_spans_only": True,
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    item = response.data["result"]
    assert item["input_token_cost"] == 9
    assert item["reasoning_token_cost"] == 0
    assert item["cache_read_token_cost"] is None
    assert model.price_history.count() == 2
    model.refresh_from_db()
    assert (model.input_token_cost, model.output_token_cost) == (9, 18)

    future = (timezone.now() + timedelta(days=30)).isoformat()
    response = auth_client.post(
        _prices_url(model.id),
        {"effective_from": future, "input_token_cost": 11, "output_token_cost": 22},
        format="json",
    )
    assert response.status_code == 200, response.data
    model.refresh_from_db()
    # A future price does not change the price effective now.
    assert (model.input_token_cost, model.output_token_cost) == (9, 18)
    assert model.price_history.count() == 3


@pytest.mark.django_db
@pytest.mark.parametrize(
    "payload",
    [
        {"input_token_cost": 1, "output_token_cost": 2},
        {"effective_from": "2026-01-01T00:00:00Z", "output_token_cost": 2},
        {"effective_from": "2026-01-01T00:00:00Z", "input_token_cost": 1},
        {"effective_from": "not-a-date", "input_token_cost": 1, "output_token_cost": 2},
        {
            "effective_from": "2026-01-01T00:00:00Z",
            "input_token_cost": -1,
            "output_token_cost": 2,
        },
        {
            "effective_from": "2026-01-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": "NaN",
        },
        {
            "effective_from": "2026-01-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
            "cache_read_token_cost": "Infinity",
        },
        {
            "effective_from": "2026-01-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
            "reasoning_token_cost": -0.5,
        },
    ],
)
def test_post_rejects_invalid_payloads(
    auth_client, organization, workspace, user, payload
):
    model = _model(organization, workspace, user)
    response = auth_client.post(_prices_url(model.id), payload, format="json")
    assert response.status_code == 400, response.data
    assert model.price_history.count() == 1


@pytest.mark.django_db
def test_post_rejects_duplicate_effective_from(
    auth_client, organization, workspace, user
):
    model = _fixture_model(organization, workspace, user)
    response = auth_client.post(
        _prices_url(model.id),
        {
            "effective_from": "2026-03-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    assert model.price_history.count() == len(FIXTURE["prices"])


@pytest.mark.django_db
def test_other_organization_model_is_not_found(auth_client, user):
    other_org = Organization.objects.create(name="Other price org")
    other = CustomAIModel.no_workspace_objects.create(
        user_model_id="foreign-model",
        provider="openai",
        input_token_cost=1,
        output_token_cost=2,
        organization=other_org,
        key_config={"key": "sk-test-not-real"},
    )
    assert auth_client.get(_prices_url(other.id)).status_code == 404
    response = auth_client.post(
        _prices_url(other.id),
        {
            "effective_from": "2026-05-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
        },
        format="json",
    )
    assert response.status_code == 404
    assert other.price_history.count() == 1


@pytest.mark.django_db
def test_unrelated_save_does_not_revert_a_scheduled_price(
    organization, workspace, user
):
    model = _model(organization, workspace, user)
    model.price_history.update(effective_from=timezone.now() - timedelta(days=2))
    # A price scheduled earlier that has since taken effect; the model's
    # columns still hold the previous price.
    CustomAIModelPrice.objects.create(
        custom_model=model,
        effective_from=timezone.now() - timedelta(days=1),
        input_token_cost=5,
        output_token_cost=6,
    )
    model.user_model_id = "renamed-history-model"
    model.save()
    assert model.price_history.count() == 2
    assert model.price_at().input_token_cost == 5
