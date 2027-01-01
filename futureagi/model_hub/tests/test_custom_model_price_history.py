"""Effective-dated custom model prices: selection, the write paths that append
history, the seed migration, and the custom_models/<id>/prices/ endpoint."""

import importlib
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from django.apps import apps as django_apps
from django.db import connection
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.custom_models import CustomAIModel, CustomAIModelPrice

BASE_URL = "/model-hub"
DETAIL_FIELDS = (
    "cache_read_token_cost",
    "cache_write_token_cost",
    "reasoning_token_cost",
)
PRICES = [
    {
        "effective_from": "2026-01-01T00:00:00Z",
        "input_token_cost": 1.0,
        "output_token_cost": 2.0,
        "cache_read_token_cost": None,
        "cache_write_token_cost": None,
        "reasoning_token_cost": None,
    },
    {
        "effective_from": "2026-03-01T00:00:00Z",
        "input_token_cost": 2.0,
        "output_token_cost": 4.0,
        "cache_read_token_cost": 0.25,
        "cache_write_token_cost": 3.75,
        "reasoning_token_cost": None,
    },
    {
        "effective_from": "2026-06-01T00:00:00Z",
        "input_token_cost": 3.0,
        "output_token_cost": 6.0,
        "cache_read_token_cost": 0.5,
        "cache_write_token_cost": None,
        "reasoning_token_cost": 1.5,
    },
]
# (span start, the effective_from of the price that applies)
SELECTION = [
    ("2025-06-01T00:00:00Z", "2026-01-01T00:00:00Z"),  # before all: earliest
    ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    ("2026-02-28T23:59:59Z", "2026-01-01T00:00:00Z"),
    ("2026-03-01T00:00:00Z", "2026-03-01T00:00:00Z"),
    ("2026-05-31T12:00:00Z", "2026-03-01T00:00:00Z"),
    ("2026-09-01T00:00:00Z", "2026-06-01T00:00:00Z"),
]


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
    for price in PRICES:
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


def _prices_url(model_id):
    return f"{BASE_URL}/custom_models/{model_id}/prices/"


# --- selection ---------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("span_time,effective_from", SELECTION)
def test_price_at_selects_the_effective_price(
    organization, workspace, user, span_time, effective_from
):
    model = _fixture_model(organization, workspace, user)
    assert model.price_at(_dt(span_time)).effective_from == _dt(effective_from)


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


@pytest.mark.parametrize(
    "when,expected",
    [
        ("2024-01-01T00:00:00Z", 0),
        ("2025-01-01T00:00:00Z", 0),
        ("2025-01-15T00:00:00Z", 0),
        ("2025-02-01T00:00:00Z", 1),
        ("2025-06-01T00:00:00Z", 2),
    ],
)
def test_effective_index_selects_latest_lte_or_earliest(when, expected):
    from model_hub.models.custom_models import effective_index

    froms = [
        _dt("2025-01-01T00:00:00Z"),
        _dt("2025-02-01T00:00:00Z"),
        _dt("2025-03-01T00:00:00Z"),
    ]
    assert effective_index(froms, _dt(when)) == expected
    assert effective_index([], _dt(when)) is None


@pytest.mark.django_db
def test_effective_index_matches_price_at_across_instants(
    organization, workspace, user
):
    from model_hub.models.custom_models import effective_index

    model = _fixture_model(organization, workspace, user)
    history = list(model.price_history.order_by("effective_from"))
    froms = [row.effective_from for row in history]
    for span_time, _ in SELECTION:
        when = _dt(span_time)
        idx = effective_index(froms, when)
        assert idx is not None
        assert history[idx].pk == model.price_at(when).pk


def _collector_query(name):
    """A price statement of the collector, read from its source and written
    for psycopg: it is the constant's own text, then the shared FROM."""
    source = (
        Path(__file__).resolve().parents[3] / "fi-collector/pkg/pricing/custom.go"
    ).read_text()
    parts = [
        re.search(rf"const {const} = `(.*?)`{end}\n", source, re.DOTALL)
        for const, end in ((name, r" \+ customPricingFrom"), ("customPricingFrom", ""))
    ]
    assert all(parts), name
    sql = "".join(part.group(1) for part in parts).replace("%", "%%")
    sql = re.sub(r"\$([123])\b", lambda ref: f"%(p{ref.group(1)})s", sql)
    assert "$" not in sql
    return sql


@pytest.mark.django_db
def test_collector_reads_the_same_prices(organization, workspace, user):
    """The collector's statements run on the migrated schema: the model's own
    rates, then its dated prices, oldest first, as price_at orders them."""

    def read(const, model):
        with connection.cursor() as cursor:
            cursor.execute(
                _collector_query(const),
                {
                    "p1": organization.pk,
                    "p2": model.user_model_id,
                    "p3": workspace.pk,
                },
            )
            rows = cursor.fetchall()
        assert len(rows) == 1
        return rows[0]

    dated = _fixture_model(organization, workspace, user)
    assert read("customPricingQuery", dated) == (
        1.0,
        2.0,
        [_dt(price["effective_from"]) for price in PRICES],
        [price["input_token_cost"] for price in PRICES],
        [price["output_token_cost"] for price in PRICES],
    )
    assert read("customPricingOwnRatesQuery", dated) == (1.0, 2.0)
    undated = _model(organization, workspace, user, name="undated-model")
    undated.price_history.all().delete()
    assert read("customPricingQuery", undated) == (1.0, 2.0, [], [], [])


# --- write paths -------------------------------------------------------------


@pytest.mark.django_db
def test_creating_a_model_records_initial_price(organization, workspace, user):
    model = _model(
        organization, workspace, user, input_token_cost=1.5, output_token_cost=2.5
    )
    rows = list(model.price_history.all())
    assert len(rows) == 1
    assert rows[0].effective_from == model.created_at
    assert (rows[0].input_token_cost, rows[0].output_token_cost) == (1.5, 2.5)
    assert rows[0].created_by_id == user.id
    assert all(getattr(rows[0], f) is None for f in DETAIL_FIELDS)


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
    # Detail rates carry over from the price effective before the edit.
    assert new.cache_read_token_cost == 0.5
    assert new.cache_write_token_cost is None
    assert new.reasoning_token_cost == 1.5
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
def test_save_without_cost_change_appends_nothing(organization, workspace, user):
    model = _model(organization, workspace, user)
    model.baseline_model_version = "v2"
    model.save()
    model.deleted = True
    model.save(update_fields=["deleted"])
    assert model.price_history.count() == 1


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
    model.baseline_model_version = "v3"
    model.save()
    assert model.price_history.count() == 2
    assert model.price_at().input_token_cost == 5


@pytest.mark.django_db
def test_edit_form_shows_the_price_in_effect_now(
    auth_client, organization, workspace, user
):
    model = _model(organization, workspace, user)
    model.price_history.update(effective_from=timezone.now() - timedelta(days=2))
    CustomAIModelPrice.objects.create(
        custom_model=model,
        effective_from=timezone.now() - timedelta(days=1),
        input_token_cost=5,
        output_token_cost=6,
    )
    response = auth_client.get(f"{BASE_URL}/custom_models/edit/", {"id": model.id})
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert (result["input_token_cost"], result["output_token_cost"]) == (5, 6)


@pytest.mark.django_db
def test_seed_migration_adds_one_row_per_model_and_is_rerunnable(
    organization, workspace, user
):
    seed = importlib.import_module(
        "model_hub.migrations.0138_custom_model_price_history_seed"
    )
    live = _model(organization, workspace, user, name="seed-live")
    gone = _model(organization, workspace, user, name="seed-gone", deleted=True)
    CustomAIModelPrice.objects.all().delete()

    seed.seed_price_history(django_apps, None)
    seed.seed_price_history(django_apps, None)

    for model in (live, gone):
        (price,) = CustomAIModelPrice.objects.filter(custom_model_id=model.id)
        assert price.effective_from == model.created_at
        assert (price.input_token_cost, price.output_token_cost) == (
            model.input_token_cost,
            model.output_token_cost,
        )
        assert price.created_by_id == user.id
        assert all(getattr(price, f) is None for f in DETAIL_FIELDS)


# --- prices endpoint ----------------------------------------------------------


@pytest.mark.django_db
def test_get_lists_prices_ascending(auth_client, organization, workspace, user):
    model = _fixture_model(organization, workspace, user)
    response = auth_client.get(_prices_url(model.id))
    assert response.status_code == 200, response.data
    items = response.data["result"]
    assert [_dt(i["effective_from"]) for i in items] == [
        _dt(p["effective_from"]) for p in PRICES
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
    # The first price starts before the backdated one below.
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
    assert model.price_history.get(id=item["id"]).created_by_id == user.id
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
def test_post_refuses_an_unflagged_backdated_price(
    auth_client, organization, workspace, user
):
    model = _model(organization, workspace, user)
    past = (timezone.now() - timedelta(days=1)).isoformat()
    response = auth_client.post(
        _prices_url(model.id),
        {"effective_from": past, "input_token_cost": 9, "output_token_cost": 18},
        format="json",
    )
    assert response.status_code == 400, response.data
    assert "late_spans_only" in str(response.data)
    assert model.price_history.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "payload",
    [
        {"input_token_cost": 1, "output_token_cost": 2},
        {"effective_from": "2027-01-01T00:00:00Z", "output_token_cost": 2},
        {"effective_from": "2027-01-01T00:00:00Z", "input_token_cost": 1},
        {"effective_from": "not-a-date", "input_token_cost": 1, "output_token_cost": 2},
        {
            "effective_from": "2027-01-01T00:00:00Z",
            "input_token_cost": -1,
            "output_token_cost": 2,
        },
        {
            "effective_from": "2027-01-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": "NaN",
        },
        {
            "effective_from": "2027-01-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
            "cache_read_token_cost": "Infinity",
        },
        {
            "effective_from": "2027-01-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
            "reasoning_token_cost": -0.5,
        },
        {
            "effective_from": "2027-01-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
            "unknown_field": 1,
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
    assert model.price_history.count() == len(PRICES)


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
            "effective_from": "2027-05-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
        },
        format="json",
    )
    assert response.status_code == 404
    assert other.price_history.count() == 1
    assert other.price_history.get().input_token_cost == 1


@pytest.mark.django_db
def test_other_workspace_model_is_not_found(auth_client, organization, user):
    other_workspace = Workspace.objects.create(
        name="Other price workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other = _model(organization, other_workspace, user, name="other-ws-model")
    assert auth_client.get(_prices_url(other.id)).status_code == 404
    response = auth_client.post(
        _prices_url(other.id),
        {
            "effective_from": "2027-05-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
        },
        format="json",
    )
    assert response.status_code == 404
    assert other.price_history.count() == 1


@pytest.mark.django_db
def test_organization_level_model_is_read_only_in_a_workspace(
    auth_client, organization, user
):
    org_model = _model(organization, None, user, name="org-level-model")
    # Saving inside a workspace context assigns that workspace; an
    # organization-level row has none.
    CustomAIModel.all_objects.filter(pk=org_model.pk).update(workspace=None)
    response = auth_client.get(_prices_url(org_model.id))
    assert response.status_code == 200, response.data
    assert len(response.data["result"]) == 1
    response = auth_client.post(
        _prices_url(org_model.id),
        {
            "effective_from": "2027-05-01T00:00:00Z",
            "input_token_cost": 1,
            "output_token_cost": 2,
        },
        format="json",
    )
    assert response.status_code == 403
    assert org_model.price_history.count() == 1


@pytest.mark.django_db
def test_prices_need_authentication(api_client, organization, workspace, user):
    model = _model(organization, workspace, user)
    assert api_client.get(_prices_url(model.id)).status_code in (401, 403)
