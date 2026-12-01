"""A file append must not block unrelated FK writes to its dataset."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections, transaction

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row


@pytest.mark.django_db(transaction=True)
def test_eval_cell_can_commit_while_file_import_holds_lock(
    auth_client, user, workspace, monkeypatch
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row lock modes")
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request", None
    )
    dataset = Dataset.objects.create(
        name="Concurrent import",
        user=user,
        workspace=workspace,
        organization=user.organization,
        column_order=[],
        column_config={},
    )
    row = Row.objects.create(dataset=dataset, order=0)
    column = Column.objects.create(
        dataset=dataset,
        name="score",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
    )

    def commit_eval_cell():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '2s'")
                Cell.objects.bulk_create(
                    [Cell(dataset=dataset, column=column, row=row, value="pass")]
                )
            # Deferred FK constraints have now been checked at COMMIT.
        finally:
            connections.close_all()

    def after_dataset_lock(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if f'FROM "{Dataset._meta.db_table}"' in sql and " FOR " in sql:
            # The import has taken its dataset lock. Don't let it continue to
            # its own commit until the separate connection has committed.
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(commit_eval_cell).result(timeout=10)
        return result

    with connection.execute_wrapper(after_dataset_lock):
        response = auth_client.post(
            "/model-hub/develops/add_rows_from_file/",
            {
                "dataset_id": str(dataset.pk),
                "file": SimpleUploadedFile("data.csv", b"value\nimported\n"),
            },
            format="multipart",
        )
    assert response.status_code == 200, response.data
    assert Cell.objects.get(dataset=dataset, row=row, column=column).value == "pass"
    assert Cell.objects.filter(dataset=dataset, value="imported").exists()
