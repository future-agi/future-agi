"""Cell text search must not block or break another search running at once."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection, transaction

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.utils.SQL_queries import SQLQueryHandler


@pytest.mark.django_db(transaction=True)
def test_search_runs_while_another_search_transaction_is_open(organization, workspace):
    dataset = Dataset.objects.create(
        name="Concurrent search", organization=organization, workspace=workspace
    )
    column = Column.objects.create(
        name="text",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    cell = Cell.objects.create(
        dataset=dataset, row=row, column=column, value="AaAa b aA", status="pass"
    )
    # Overlapping matches, regardless of letter case.
    expected = [(cell.id, True, [[0, 2], [1, 3], [2, 4], [7, 9]])]

    def search():
        return SQLQueryHandler.search_cells_by_text("aa", dataset.id)

    def search_on_another_connection():
        try:
            with connection.cursor() as cursor:
                # Fail instead of hanging if the first search holds a lock.
                cursor.execute("SET lock_timeout = '2s'")
            return search()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            assert search() == expected
            assert pool.submit(search_on_another_connection).result() == expected
