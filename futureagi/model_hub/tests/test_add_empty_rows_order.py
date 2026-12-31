"""Row appends must derive the next order from MAX(order), one append at a time."""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import timedelta

import pytest
from django.db import close_old_connections, connections, transaction
from django.utils import timezone

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = pytest.mark.django_db


def _create_dataset(user, workspace, monkeypatch, name="Empty rows order"):
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        None,
    )
    dataset = Dataset.objects.create(
        name=name,
        user=user,
        workspace=workspace,
        organization=user.organization,
        column_order=[],
        column_config={},
    )
    Column.objects.create(
        dataset=dataset,
        name="prompt",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    Column.objects.create(
        dataset=dataset,
        name="experiment_output",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT.value,
    )
    return dataset


def test_add_empty_rows_uses_max_order_when_created_at_is_inverted(
    auth_client, user, workspace, monkeypatch
):
    dataset = _create_dataset(user, workspace, monkeypatch)
    now = timezone.now()

    high_order_row = Row.objects.create(dataset=dataset, order=10)
    low_order_row = Row.objects.create(dataset=dataset, order=3)
    Row.all_objects.filter(pk=high_order_row.pk).update(
        created_at=now - timedelta(hours=2)
    )
    Row.all_objects.filter(pk=low_order_row.pk).update(
        created_at=now - timedelta(hours=1)
    )

    url = f"/model-hub/develops/{dataset.pk}/add_empty_rows/"

    first_response = auth_client.post(url, {"num_rows": 5}, format="json")
    assert first_response.status_code == 200, first_response.data

    first_orders = list(
        Row.objects.filter(dataset=dataset)
        .order_by("order")
        .values_list("order", flat=True)
    )
    assert first_orders == [3, 10, 11, 12, 13, 14, 15]

    # Non-experiment columns receive empty cells for each appended row.
    assert (
        Cell.objects.filter(
            dataset=dataset,
            column__name="prompt",
            row__order__in=[11, 12, 13, 14, 15],
        ).count()
        == 5
    )
    assert not Cell.objects.filter(
        dataset=dataset, column__name="experiment_output"
    ).exists()

    second_response = auth_client.post(url, {"num_rows": 5}, format="json")
    assert second_response.status_code == 200, second_response.data

    second_orders = list(
        Row.objects.filter(dataset=dataset)
        .order_by("order")
        .values_list("order", flat=True)
    )
    assert second_orders == [3, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]


def test_add_empty_rows_respects_soft_deleted_max_order(
    auth_client, user, workspace, monkeypatch
):
    dataset = _create_dataset(user, workspace, monkeypatch, name="Soft deleted max")
    now = timezone.now()

    deleted_high_row = Row.objects.create(dataset=dataset, order=10, deleted=True)
    live_low_row = Row.objects.create(dataset=dataset, order=2, deleted=False)
    Row.all_objects.filter(pk=deleted_high_row.pk).update(
        created_at=now - timedelta(hours=2)
    )
    Row.all_objects.filter(pk=live_low_row.pk).update(
        created_at=now - timedelta(hours=1)
    )

    url = f"/model-hub/develops/{dataset.pk}/add_empty_rows/"
    response = auth_client.post(url, {"num_rows": 2}, format="json")
    assert response.status_code == 200, response.data

    live_orders = list(
        Row.objects.filter(dataset=dataset, deleted=False)
        .order_by("order")
        .values_list("order", flat=True)
    )
    assert live_orders == [2, 11, 12]


def test_add_empty_rows_handles_empty_dataset_and_zero_order(
    auth_client, user, workspace, monkeypatch
):
    empty_dataset = _create_dataset(user, workspace, monkeypatch, name="Empty ds")
    empty_url = f"/model-hub/develops/{empty_dataset.pk}/add_empty_rows/"
    response = auth_client.post(empty_url, {"num_rows": 3}, format="json")
    assert response.status_code == 200, response.data
    assert list(
        Row.objects.filter(dataset=empty_dataset)
        .order_by("order")
        .values_list("order", flat=True)
    ) == [0, 1, 2]

    zero_dataset = _create_dataset(user, workspace, monkeypatch, name="Zero order")
    Row.objects.create(dataset=zero_dataset, order=0)
    zero_url = f"/model-hub/develops/{zero_dataset.pk}/add_empty_rows/"
    response = auth_client.post(zero_url, {"num_rows": 2}, format="json")
    assert response.status_code == 200, response.data
    assert list(
        Row.objects.filter(dataset=zero_dataset)
        .order_by("order")
        .values_list("order", flat=True)
    ) == [0, 1, 2]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("endpoint", "payload"),
    [
        ("add_empty_rows", {"num_rows": 2}),
        (
            "add_rows",
            {
                "rows": [
                    {"cells": [{"column_name": "prompt", "value": "first"}]},
                    {"cells": [{"column_name": "prompt", "value": "second"}]},
                ]
            },
        ),
    ],
)
def test_appends_wait_for_another_append_to_the_same_dataset(
    auth_client, user, workspace, monkeypatch, endpoint, payload
):
    dataset = _create_dataset(user, workspace, monkeypatch, name="Concurrent appends")
    Row.objects.create(dataset=dataset, order=0)
    url = f"/model-hub/develops/{dataset.pk}/{endpoint}/"

    def add_two_rows():
        close_old_connections()
        try:
            return auth_client.post(url, payload, format="json").status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Dataset.objects.select_for_update(of=("self",), no_key=True).get(
                pk=dataset.pk
            )
            Row.objects.create(dataset=dataset, order=1)
            request = pool.submit(add_two_rows)
            with pytest.raises(FutureTimeoutError):
                request.result(timeout=3)
        assert request.result(timeout=30) == 200

    assert list(
        Row.objects.filter(dataset=dataset)
        .order_by("order")
        .values_list("order", flat=True)
    ) == [0, 1, 2, 3]


def test_duplicate_rows_uses_max_order_when_created_at_is_inverted(
    auth_client, user, workspace, monkeypatch
):
    dataset = _create_dataset(user, workspace, monkeypatch, name="Duplicate rows order")
    now = timezone.now()

    high_order_row = Row.objects.create(dataset=dataset, order=10)
    low_order_row = Row.objects.create(dataset=dataset, order=3)
    Row.all_objects.filter(pk=high_order_row.pk).update(
        created_at=now - timedelta(hours=2)
    )
    Row.all_objects.filter(pk=low_order_row.pk).update(
        created_at=now - timedelta(hours=1)
    )

    url = f"/model-hub/datasets/{dataset.pk}/duplicate-rows/"
    response = auth_client.post(
        url,
        {"row_ids": [str(low_order_row.pk)], "num_copies": 2},
        format="json",
    )
    assert response.status_code == 200, response.data

    orders = list(
        Row.objects.filter(dataset=dataset, deleted=False)
        .order_by("order")
        .values_list("order", flat=True)
    )
    assert orders == [3, 10, 11, 12]


def test_duplicate_rows_respects_soft_deleted_max_order(
    auth_client, user, workspace, monkeypatch
):
    dataset = _create_dataset(
        user, workspace, monkeypatch, name="Duplicate rows soft deleted max"
    )
    now = timezone.now()

    deleted_high_row = Row.objects.create(dataset=dataset, order=10, deleted=True)
    live_low_row = Row.objects.create(dataset=dataset, order=2, deleted=False)
    Row.all_objects.filter(pk=deleted_high_row.pk).update(
        created_at=now - timedelta(hours=2)
    )
    Row.all_objects.filter(pk=live_low_row.pk).update(
        created_at=now - timedelta(hours=1)
    )

    url = f"/model-hub/datasets/{dataset.pk}/duplicate-rows/"
    response = auth_client.post(
        url,
        {"row_ids": [str(live_low_row.pk)], "num_copies": 2},
        format="json",
    )
    assert response.status_code == 200, response.data

    live_orders = list(
        Row.objects.filter(dataset=dataset, deleted=False)
        .order_by("order")
        .values_list("order", flat=True)
    )
    assert live_orders == [2, 11, 12]
