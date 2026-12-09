"""Public API: custom model prices with an API key.

``GET/POST /tracer/public/v1/model-prices/`` and
``GET /tracer/public/v1/model-prices/<model_id>/`` expose the organization's
custom model prices, with the effective-dated history the app shows. A write
adds a history entry to an existing custom model through the same service the
app's ``custom_models/<id>/prices/`` route uses. Prices are USD per 1M tokens
and the field names say so. History is append-only: there is no price delete.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.personal_keys import personal_key_for, session_client_for
from model_hub.models.custom_models import CustomAIModel, CustomAIModelPrice
from tfc.constants.levels import Level
from tracer.tests.test_public_api_viewer_write import (  # noqa: F401
    _mint,
    _person,
    viewer,
)

PRICES_URL = "/tracer/public/v1/model-prices/"
APP_PRICES_URL = "/model-hub/custom_models/{id}/prices/"
NOT_FOUND_CODE = "not_found"

pytestmark = pytest.mark.django_db


def _detail_url(model_id):
    return f"{PRICES_URL}{model_id}/"


def _key_client(user, organization, workspace, **fields):
    secret = f"secret_{uuid.uuid4().hex}"
    key = personal_key_for(
        user,
        organization,
        workspace=workspace,
        name=f"key {uuid.uuid4().hex[:8]}",
        api_key=f"mp_{uuid.uuid4().hex}",
        secret_key=secret,
        **fields,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return client


@pytest.fixture
def full_client(user, organization, workspace):
    return _key_client(user, organization, workspace)


@pytest.fixture
def read_client(user, organization, workspace):
    return _key_client(user, organization, workspace, scope="observe:read")


def _model(organization, workspace, user, name="acme-chat", **kwargs):
    defaults = {"input_token_cost": 1.5, "output_token_cost": 2.5}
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


@pytest.fixture
def model(organization, workspace, user):
    return _model(organization, workspace, user)


@pytest.fixture
def foreign_model():
    other = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:8]}")
    return CustomAIModel.objects.create(
        user_model_id="foreign-chat",
        provider="openai",
        organization=other,
        key_config={"key": "sk-test-not-real"},
        input_token_cost=9.0,
        output_token_cost=9.5,
    )


def _later(hours=1):
    return (timezone.now() + timedelta(hours=hours)).isoformat()


def _body(name="acme-chat", **overrides):
    body = {
        "model_name": name,
        "input_price_per_million": 3.0,
        "output_price_per_million": 6.0,
        "effective_from": _later(),
    }
    body.update(overrides)
    return body


def _history(model):
    return list(model.price_history.order_by("effective_from"))


def _by_id(body, model_id):
    return next(row for row in body["data"] if row["id"] == str(model_id))


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


def test_read_key_lists_prices_with_the_apps_values_and_units(
    read_client, model, user, organization, workspace
):
    response = read_client.get(PRICES_URL)
    assert response.status_code == status.HTTP_200_OK, response.content
    row = _by_id(response.json(), model.id)

    app = session_client_for(user, organization, workspace).get(
        APP_PRICES_URL.format(id=model.id)
    )
    (app_price,) = app.json()["result"]
    assert row["model_name"] == "acme-chat"
    assert row["input_price_per_million"] == app_price["input_token_cost"] == 1.5
    assert row["output_price_per_million"] == app_price["output_token_cost"] == 2.5
    (entry,) = row["history"]
    assert entry["id"] == app_price["id"]
    assert entry["effective_from"] == app_price["effective_from"]
    assert entry["input_price_per_million"] == app_price["input_token_cost"]
    assert entry["output_price_per_million"] == app_price["output_token_cost"]
    # Units are in the names; the stored per-million numbers are not converted.
    assert "input_token_cost" not in row


def test_list_shows_only_the_callers_organization(read_client, model, foreign_model):
    ids = {row["id"] for row in read_client.get(PRICES_URL).json()["data"]}
    assert str(model.id) in ids
    assert str(foreign_model.id) not in ids


def test_detail_returns_one_model_with_history(read_client, model):
    response = read_client.get(_detail_url(model.id))
    assert response.status_code == status.HTTP_200_OK, response.content
    data = response.json()["data"]
    assert data["id"] == str(model.id)
    assert len(data["history"]) == 1


def test_another_organizations_price_is_404_on_read(read_client, foreign_model):
    response = read_client.get(_detail_url(foreign_model.id))
    missing = read_client.get(_detail_url(uuid.uuid4()))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == missing.json()
    assert NOT_FOUND_CODE in response.content.decode()


# ---------------------------------------------------------------------------
# write
# ---------------------------------------------------------------------------


def test_full_key_adds_a_history_entry_listed_in_effective_from_order(
    full_client, model, user, organization, workspace
):
    response = full_client.post(PRICES_URL, _body(), format="json")
    assert response.status_code == status.HTTP_201_CREATED, response.content

    row = _by_id(full_client.get(PRICES_URL).json(), model.id)
    history = row["history"]
    assert len(history) == 2
    assert [e["effective_from"] for e in history] == sorted(
        e["effective_from"] for e in history
    )
    assert history[-1]["input_price_per_million"] == 3.0
    assert history[-1]["output_price_per_million"] == 6.0
    # The scheduled price is not the one in effect yet.
    assert row["input_price_per_million"] == 1.5

    app = session_client_for(user, organization, workspace).get(
        APP_PRICES_URL.format(id=model.id)
    )
    assert [p["id"] for p in app.json()["result"]] == [e["id"] for e in history]


def test_write_without_effective_from_takes_effect_now(full_client, model):
    body = _body()
    del body["effective_from"]
    response = full_client.post(PRICES_URL, body, format="json")
    assert response.status_code == status.HTTP_201_CREATED, response.content

    model.refresh_from_db()
    assert model.input_token_cost == 3.0
    assert model.output_token_cost == 6.0
    row = _by_id(full_client.get(PRICES_URL).json(), model.id)
    assert row["input_price_per_million"] == 3.0
    assert row["output_price_per_million"] == 6.0


def test_key_pinned_to_another_workspace_sees_only_that_workspaces_models(
    organization, user, model
):
    elsewhere = Workspace.no_workspace_objects.create(
        name="Prices Elsewhere",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    person = _person(organization, elsewhere, Level.MEMBER, Level.WORKSPACE_MEMBER)
    key = _mint(person, organization, elsewhere, workspace_id=str(elsewhere.id))
    assert key.row.workspace_id == elsewhere.id
    own = _model(organization, elsewhere, user, name="elsewhere-chat")

    listed = key.client.get(PRICES_URL)
    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert _by_id(listed.json(), own.id) is not None
    assert str(model.id) not in str(listed.json())
    # The default workspace's model is out of the key's scope, on every route.
    detail = key.client.get(_detail_url(model.id))
    write = key.client.post(PRICES_URL, _body(), format="json")
    assert detail.status_code == status.HTTP_404_NOT_FOUND, detail.content
    assert write.status_code == status.HTTP_404_NOT_FOUND, write.content
    assert model.price_history.count() == 1
    allowed = key.client.post(PRICES_URL, _body("elsewhere-chat"), format="json")
    assert allowed.status_code == status.HTTP_201_CREATED, allowed.content


def test_write_records_the_key_owner_and_adds_exactly_one_row(full_client, model, user):
    before = model.price_history.count()
    response = full_client.post(PRICES_URL, _body(), format="json")
    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert model.price_history.count() == before + 1
    assert _history(model)[-1].created_by_id == user.id


def test_write_never_edits_an_existing_history_row(full_client, model):
    first = _history(model)[0]
    snapshot = (first.id, first.input_token_cost, first.output_token_cost)
    full_client.post(PRICES_URL, _body(), format="json")
    again = _history(model)[0]
    assert (again.id, again.input_token_cost, again.output_token_cost) == snapshot


def test_write_keeps_the_apps_backdate_rule(full_client, model):
    past = (timezone.now() - timedelta(days=2)).isoformat()
    refused = full_client.post(PRICES_URL, _body(effective_from=past), format="json")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert "effective_from is in the past" in refused.content.decode()
    assert model.price_history.count() == 1

    allowed = full_client.post(
        PRICES_URL, _body(effective_from=past, late_spans_only=True), format="json"
    )
    assert allowed.status_code == status.HTTP_201_CREATED, allowed.content


def test_write_refuses_a_duplicate_effective_from(full_client, model):
    when = _later(2)
    assert (
        full_client.post(
            PRICES_URL, _body(effective_from=when), format="json"
        ).status_code
        == status.HTTP_201_CREATED
    )
    again = full_client.post(PRICES_URL, _body(effective_from=when), format="json")
    assert again.status_code == status.HTTP_400_BAD_REQUEST
    assert "already exists" in again.content.decode()
    assert model.price_history.count() == 2


def test_read_only_key_is_refused_on_writes(read_client, model):
    response = read_client.post(PRICES_URL, _body(), format="json")
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert model.price_history.count() == 1


def test_key_of_a_workspace_viewer_is_refused_on_writes(
    viewer,  # noqa: F811
    organization,
    workspace,
    model,
):
    client = _mint(viewer, organization, workspace).client
    assert client.get(PRICES_URL).status_code == status.HTTP_200_OK
    response = client.post(PRICES_URL, _body(), format="json")
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert model.price_history.count() == 1


def test_unknown_model_name_is_404_like_another_organizations(
    full_client, model, foreign_model
):
    unknown = full_client.post(PRICES_URL, _body("no-such-model"), format="json")
    foreign = full_client.post(PRICES_URL, _body("foreign-chat"), format="json")
    assert unknown.status_code == foreign.status_code == status.HTTP_404_NOT_FOUND
    assert foreign.json() == unknown.json()
    assert foreign_model.price_history.count() == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"input_price_per_million": -1},
        {"output_price_per_million": -0.01},
        {"input_price_per_million": "abc"},
        {"output_price_per_million": None},
        {"cache_read_price_per_million": -2},
    ],
)
def test_invalid_prices_are_400_with_the_apps_message(full_client, model, overrides):
    response = full_client.post(PRICES_URL, _body(**overrides), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    text = response.content.decode()
    assert "Price must be a finite, non-negative number." in text or (
        "valid number" in text or "may not be null" in text
    )
    assert model.price_history.count() == 1


@pytest.mark.parametrize("missing", ["model_name", "input_price_per_million"])
def test_missing_required_fields_are_400(full_client, model, missing):
    body = _body()
    del body[missing]
    response = full_client.post(PRICES_URL, body, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert missing in response.content.decode()
    assert model.price_history.count() == 1


def test_unknown_body_fields_are_refused(full_client, model):
    response = full_client.post(PRICES_URL, _body(input_token_cost=1), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert model.price_history.count() == 1


def test_there_is_no_price_delete(full_client, model, foreign_model):
    assert (
        full_client.delete(_detail_url(model.id)).status_code
        == status.HTTP_405_METHOD_NOT_ALLOWED
    )
    assert CustomAIModel.objects.filter(pk=model.pk, deleted=False).exists()
    assert CustomAIModelPrice.objects.filter(custom_model=model).count() == 1
