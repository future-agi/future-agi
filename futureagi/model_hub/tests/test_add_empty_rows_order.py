"""Row appends must derive the next order from MAX(order), one append at a time."""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import timedelta

import pytest
from django.db import close_old_connections, connection, connections, transaction
from django.utils import timezone

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.dataset_append_lock import live_rows_in_batches
from model_hub.services.dataset_row_delete import delete_dataset_rows

pytestmark = pytest.mark.django_db


def _create_dataset(user, workspace, monkeypatch, name="Empty rows order"):
    for module in (
        "develop_dataset",
        "datasets.add_rows.existing_dataset",
        "datasets.add_rows.huggingface",
    ):
        monkeypatch.setattr(
            f"model_hub.views.{module}.log_and_deduct_cost_for_resource_request",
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


def _add_answer_column(dataset):
    column = Column.objects.create(
        dataset=dataset,
        name="answer",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    Dataset.objects.filter(pk=dataset.pk).update(column_order=[str(column.pk)])
    return column


def _post_while_an_append_is_open(auth_client, dataset, url, payload, while_open):
    def send():
        close_old_connections()
        try:
            response = auth_client.post(url, payload, format="json")
            return response.status_code, response.data
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Dataset.objects.select_for_update(of=("self",), no_key=True).get(
                pk=dataset.pk
            )
            request = pool.submit(send)
            with pytest.raises(FutureTimeoutError):
                request.result(timeout=3)
            while_open()
        status_code, data = request.result(timeout=30)
    assert status_code == 200, data
    return data["result"]


def _assert_waits_for_an_open_append(
    auth_client, dataset, url, payload, while_open=lambda: None
):
    Row.objects.create(dataset=dataset, order=0)

    def append_a_row():
        Row.objects.create(dataset=dataset, order=1)
        while_open()

    _post_while_an_append_is_open(auth_client, dataset, url, payload, append_a_row)

    assert list(
        Row.objects.filter(dataset=dataset)
        .order_by("order")
        .values_list("order", flat=True)
    ) == [0, 1, 2, 3]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("endpoint", "payload"),
    [
        ("develops/{}/add_empty_rows", {"num_rows": 2}),
        (
            "datasets/{}/duplicate-rows",
            {"selected_all_rows": True, "num_copies": 2},
        ),
        (
            "develops/{}/add_rows",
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
    _assert_waits_for_an_open_append(
        auth_client, dataset, f"/model-hub/{endpoint.format(dataset.pk)}/", payload
    )


@pytest.mark.django_db(transaction=True)
def test_copy_from_a_dataset_waits_for_another_append(
    auth_client, user, workspace, monkeypatch
):
    source = _create_dataset(user, workspace, monkeypatch, name="Copy source")
    target = _create_dataset(user, workspace, monkeypatch, name="Copy target")
    source_column = Column.objects.get(dataset=source, name="prompt")
    target_column = Column.objects.get(dataset=target, name="prompt")
    for order in range(2):
        row = Row.objects.create(dataset=source, order=order)
        Cell.objects.create(
            dataset=source, column=source_column, row=row, value=f"copied {order}"
        )

    _assert_waits_for_an_open_append(
        auth_client,
        target,
        f"/model-hub/develops/{target.pk}/add_rows_from_existing_dataset/",
        {
            "source_dataset_id": str(source.pk),
            "column_mapping": {str(source_column.pk): str(target_column.pk)},
        },
    )

    assert list(
        Cell.objects.filter(column=target_column, row__order__gte=2)
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == ["copied 0", "copied 1"]


@pytest.mark.django_db(transaction=True)
def test_merge_waits_and_uses_a_column_added_while_it_waited(
    auth_client, user, workspace, monkeypatch
):
    source = _create_dataset(user, workspace, monkeypatch, name="Merge source")
    target = _create_dataset(user, workspace, monkeypatch, name="Merge target")
    source_answer = _add_answer_column(source)
    for order in range(2):
        row = Row.objects.create(dataset=source, order=order)
        Cell.objects.create(
            dataset=source, column=source_answer, row=row, value="merged"
        )

    _assert_waits_for_an_open_append(
        auth_client,
        target,
        f"/model-hub/datasets/{source.pk}/merge/",
        {"target_dataset_id": str(target.pk), "selected_all_rows": True},
        while_open=lambda: _add_answer_column(target),
    )

    target_answer = Column.objects.get(dataset=target, name="answer")
    assert list(
        Cell.objects.filter(column=target_answer)
        .order_by("row__order")
        .values_list("row__order", "value")
    ) == [(2, "merged"), (3, "merged")]


def _add_rows_with_prompts(dataset, prompts):
    column = Column.objects.get(dataset=dataset, name="prompt")
    rows = []
    for order, prompt in enumerate(prompts):
        row = Row.objects.create(dataset=dataset, order=order)
        Cell.objects.create(dataset=dataset, column=column, row=row, value=prompt)
        rows.append(row)
    return rows


def _prompts_by_order(dataset):
    values = {
        cell.row_id: cell.value
        for cell in Cell.objects.filter(dataset=dataset, column__name="prompt")
    }
    return [
        (row.order, values.get(row.id))
        for row in Row.objects.filter(dataset=dataset).order_by("order")
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("endpoint", ["add_rows", "duplicate-rows"])
def test_waiting_append_fills_a_column_added_while_it_waited(
    auth_client, user, workspace, monkeypatch, endpoint
):
    dataset = _create_dataset(user, workspace, monkeypatch, name="Column meanwhile")
    [first] = _add_rows_with_prompts(dataset, ["one"])
    if endpoint == "add_rows":
        url = f"/model-hub/develops/{dataset.pk}/add_rows/"
        payload = {"rows": [{"cells": [{"column_name": "prompt", "value": "two"}]}]}
        expected = [(0, "filled"), (1, "")]
    else:
        url = f"/model-hub/datasets/{dataset.pk}/duplicate-rows/"
        payload = {"row_ids": [str(first.pk)], "num_copies": 1}
        expected = [(0, "filled"), (1, "filled")]

    def add_a_filled_column():
        Cell.objects.create(
            dataset=dataset,
            column=_add_answer_column(dataset),
            row=first,
            value="filled",
        )

    _post_while_an_append_is_open(
        auth_client, dataset, url, payload, add_a_filled_column
    )

    assert (
        list(
            Cell.objects.filter(dataset=dataset, column__name="answer")
            .order_by("row__order")
            .values_list("row__order", "value")
        )
        == expected
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["merge", "copy"])
@pytest.mark.parametrize("removal", ["deleted", "archived"])
def test_waiting_import_leaves_out_a_source_row_removed_meanwhile(
    auth_client, user, workspace, monkeypatch, kind, removal
):
    source = _create_dataset(user, workspace, monkeypatch, name="Shrinking source")
    target = _create_dataset(user, workspace, monkeypatch, name="Busy target")
    rows = _add_rows_with_prompts(source, ["first", "removed", "last"])
    if kind == "merge":
        url = f"/model-hub/datasets/{source.pk}/merge/"
        payload = {"target_dataset_id": str(target.pk), "selected_all_rows": True}
    else:
        source_column = Column.objects.get(dataset=source, name="prompt")
        target_column = Column.objects.get(dataset=target, name="prompt")
        url = f"/model-hub/develops/{target.pk}/add_rows_from_existing_dataset/"
        payload = {
            "source_dataset_id": str(source.pk),
            "column_mapping": {str(source_column.pk): str(target_column.pk)},
        }

    def remove_a_row():
        if removal == "deleted":
            delete_dataset_rows(source, row_ids=[rows[1].pk])
        else:
            Row.objects.filter(pk=rows[1].pk).update(metadata={"status": "archived"})

    result = _post_while_an_append_is_open(
        auth_client, target, url, payload, remove_a_row
    )

    assert _prompts_by_order(target) == [(0, "first"), (1, "last")]
    assert result["rows_added"] == 2


@pytest.mark.django_db(transaction=True)
def test_waiting_duplicate_leaves_out_a_row_deleted_meanwhile(
    auth_client, user, workspace, monkeypatch
):
    dataset = _create_dataset(user, workspace, monkeypatch, name="Shrinking dataset")
    rows = _add_rows_with_prompts(dataset, ["first", "deleted"])

    result = _post_while_an_append_is_open(
        auth_client,
        dataset,
        f"/model-hub/datasets/{dataset.pk}/duplicate-rows/",
        {"row_ids": [str(row.pk) for row in rows], "num_copies": 1},
        lambda: delete_dataset_rows(dataset, row_ids=[rows[1].pk]),
    )

    assert _prompts_by_order(dataset) == [(0, "first"), (2, "first")]
    assert (result["source_rows"], result["total_new_rows"]) == (1, 1)


@pytest.mark.django_db(transaction=True)
def test_waiting_duplicate_of_all_rows_leaves_out_a_row_archived_meanwhile(
    auth_client, user, workspace, monkeypatch
):
    dataset = _create_dataset(user, workspace, monkeypatch, name="Archived dup")
    rows = _add_rows_with_prompts(dataset, ["first", "archived"])

    result = _post_while_an_append_is_open(
        auth_client,
        dataset,
        f"/model-hub/datasets/{dataset.pk}/duplicate-rows/",
        {"selected_all_rows": True, "num_copies": 1},
        lambda: Row.objects.filter(pk=rows[1].pk).update(
            metadata={"status": "archived"}
        ),
    )

    assert _prompts_by_order(dataset) == [
        (0, "first"),
        (1, "archived"),
        (2, "first"),
    ]
    assert (result["source_rows"], result["total_new_rows"]) == (1, 1)


def test_a_row_deleted_after_its_cells_are_read_is_left_out(
    user, workspace, monkeypatch
):
    dataset = _create_dataset(user, workspace, monkeypatch, name="Deleted between")
    rows = _add_rows_with_prompts(dataset, ["first", "deleted", "last"])
    row_ids = [row.pk for row in rows]
    to_delete = [row_ids[1]]

    def delete_once_cells_are_read(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if to_delete and sql.startswith("SELECT") and 'FROM "model_hub_cell"' in sql:
            delete_dataset_rows(dataset, row_ids=[to_delete.pop()])
        return result

    with connection.execute_wrapper(delete_once_cells_are_read):
        batches = [
            live_row_ids
            for live_row_ids, _cells in live_rows_in_batches(
                Row.objects.filter(dataset=dataset, deleted=False), row_ids, 2
            )
        ]

    assert not to_delete
    assert batches == [[row_ids[0]], [row_ids[2]]]


@pytest.mark.django_db(transaction=True)
def test_hugging_face_import_waits_and_starts_after_its_rows_are_saved(
    auth_client, user, workspace, monkeypatch
):
    dataset = _create_dataset(user, workspace, monkeypatch, name="Hub import")
    monkeypatch.setattr(
        "model_hub.views.datasets.add_rows.huggingface.load_hf_dataset_with_retries",
        lambda *args, **kwargs: {
            "features": [
                {"name": "prompt", "type": {"dtype": "string"}},
                {"name": "answer", "type": {"dtype": "string"}},
            ]
        },
    )
    started = []

    def start_activity(name, args, queue):
        started.append((transaction.get_connection().in_atomic_block, *args[6:8]))

    monkeypatch.setattr("tfc.temporal.drop_in.start_activity", start_activity)

    _assert_waits_for_an_open_append(
        auth_client,
        dataset,
        f"/model-hub/develops/{dataset.pk}/add_rows_from_huggingface/",
        {
            "num_rows": 2,
            "huggingface_dataset_name": "future-agi/example",
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
        },
        while_open=lambda: _add_answer_column(dataset),
    )

    [(in_transaction, queued_columns, queued_rows)] = started
    assert not in_transaction
    answer = Column.objects.get(dataset=dataset, name="answer")
    assert queued_columns == [str(answer.pk)]
    assert {
        index: Row.objects.get(pk=row_id).order for index, row_id in queued_rows.items()
    } == {0: 2, 1: 3}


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
