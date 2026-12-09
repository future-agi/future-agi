"""PostgreSQL deadlines must work on the live, autocommit table request path."""

import itertools
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection

from model_hub.tests.test_dataset_saved_views import scopes as _access_scopes
from model_hub.tests.test_expression_columns import post, result, table

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def scopes(transactional_db):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL statement timeouts are required")
    assert connection.get_autocommit() is True
    assert connection.in_atomic_block is False
    yield from _access_scopes.__wrapped__(transactional_db)


def timeout_setting():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT setting::int FROM pg_settings WHERE name = 'statement_timeout'"
        )
        return cursor.fetchone()[0]


def start_in_autocommit(factory):
    # Assert the request itself has no outer transaction before the scan starts.
    assert connection.get_autocommit() is True
    assert connection.in_atomic_block is False
    return factory()


def test_live_table_scan_keeps_one_deadline_and_restores_autocommit(
    scopes, monkeypatch
):
    a, _, clients = scopes
    result(post(clients["member"], a, dry_run=True))
    from model_hub.services import bounded_dataset_read, expression_rows

    # Only this deadline's clock advances deterministically; PostgreSQL is real.
    monkeypatch.setattr(
        bounded_dataset_read,
        "time",
        SimpleNamespace(
            monotonic=itertools.count(100.0, 0.001).__next__,
        ),
    )
    initial = timeout_setting()
    configured, scanned = [], set()
    set_timeout = "SELECT set_config('statement_timeout', %s, true)"

    def observe(execute, sql, params, many, context):
        if sql == set_timeout:
            assert connection.in_atomic_block is True
            assert connection.get_autocommit() is False
            value = execute(sql, params, many, context)
            configured.append(int(params[0]))
            assert timeout_setting() == configured[-1]
            return value
        for name in ("model_hub_row", "model_hub_cell"):
            if configured and connection.in_atomic_block and f'FROM "{name}"' in sql:
                assert timeout_setting() == configured[-1]
                scanned.add(name)
        return execute(sql, params, many, context)

    deadline_type = expression_rows.BoundedDatasetReadDeadline
    assert connection.get_autocommit() is True
    assert connection.in_atomic_block is False
    start_deadline = deadline_type.start
    with patch.object(
        deadline_type,
        "start",
        side_effect=lambda: start_in_autocommit(start_deadline),
    ) as start:
        with connection.execute_wrapper(observe):
            response = table(clients["member"], a, "len(question) = 15 and row = 2")
    assert start.call_count == 1
    filtered = result(response)
    assert filtered["metadata"]["is_exact"] is False
    assert filtered["metadata"]["total_rows"] == 1
    assert [r["row_id"] for r in filtered["table"]] == [str(a["rows"][1].id)]
    assert scanned == {"model_hub_row", "model_hub_cell"}
    assert len(configured) >= 4
    assert all(value > 0 for value in configured)
    # Adjacent comparisons omit the unmatched final timeout.
    assert all(
        later < earlier
        for earlier, later in zip(configured, configured[1:], strict=False)
    )
    assert connection.get_autocommit() is True
    assert connection.in_atomic_block is False
    assert timeout_setting() == initial


@pytest.mark.parametrize("slow_table", ["model_hub_row", "model_hub_cell"])
def test_live_table_scan_cancels_slow_sql_and_recovers(scopes, slow_table):
    a, _, clients = scopes
    result(post(clients["member"], a, dry_run=True))
    from model_hub.services import expression_rows

    initial = timeout_setting()
    configured, canceled = [], []
    set_timeout = "SELECT set_config('statement_timeout', %s, true)"

    def slow_scan(execute, sql, params, many, context):
        if sql == set_timeout:
            configured.append(int(params[0]))
        if configured and not canceled and f'FROM "{slow_table}"' in sql:
            assert connection.in_atomic_block is True
            assert connection.get_autocommit() is False
            assert 0 < timeout_setting() <= 1000
            # Run actual PostgreSQL work at the row/cell scan query boundary.
            # Without the scan transaction SET LOCAL has expired here.
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_sleep(1.5)")
            except Exception as exc:
                cause = exc.__cause__ or exc
                canceled.append(
                    getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
                )
                raise
            pytest.fail("PostgreSQL did not cancel the expression scan")
        return execute(sql, params, many, context)

    deadline_type = expression_rows.BoundedDatasetReadDeadline
    assert connection.get_autocommit() is True
    assert connection.in_atomic_block is False
    with patch.object(
        deadline_type,
        "start",
        side_effect=lambda: start_in_autocommit(
            lambda: deadline_type(time.monotonic() + 1.0)
        ),
    ) as start:
        with connection.execute_wrapper(slow_scan):
            response = table(clients["member"], a, "len(question) = 15")
    assert start.call_count == 1
    assert canceled == ["57014"]
    assert response.status_code == 503, response.content
    assert response.json() == {
        "status": False,
        "code": "dataset_read_unavailable",
        "detail": "The dataset read could not finish within the server deadline.",
    }
    assert connection.get_autocommit() is True
    assert connection.in_atomic_block is False
    assert timeout_setting() == initial
    recovered = result(table(clients["member"], a, "row = 2"))
    assert recovered["metadata"]["total_rows"] == 1
    assert [r["row_id"] for r in recovered["table"]] == [str(a["rows"][1].id)]


@pytest.mark.parametrize("reader", ["table", "row"])
def test_language_and_expression_filters_share_the_request_deadline(scopes, reader):
    a, _, clients = scopes
    result(post(clients["member"], a, dry_run=True))
    from model_hub.models.develop_dataset import Cell, Dataset
    from model_hub.services import dataset_collab_translate, expression_rows
    from model_hub.tests.test_dataset_failed_filters import read_row
    from model_hub.tests.test_expression_columns import expression_filter

    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
        column_config={str(a["column"].id): {"role": "input"}}
    )
    for cell, value in zip(a["cells"], ["hola", "hello"], strict=True):
        Cell.no_workspace_objects.filter(pk=cell.pk).update(value=value)
    filters = [
        {
            "column_id": "system:language",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": ["__other__"],
            },
        },
        expression_filter("len(question) = 4"),
        expression_filter("row = 1"),
    ]
    deadline_type = expression_rows.BoundedDatasetReadDeadline
    start_deadline = deadline_type.start
    initial = timeout_setting()
    with (
        patch.object(
            deadline_type,
            "start",
            side_effect=lambda: start_in_autocommit(start_deadline),
        ) as start,
        patch.object(
            dataset_collab_translate,
            "language_statistics",
            wraps=dataset_collab_translate.language_statistics,
        ) as statistics,
        patch.object(
            expression_rows,
            "_filter_expression_rows",
            wraps=expression_rows._filter_expression_rows,
        ) as scan,
    ):
        if reader == "table":
            response = table(clients["member"], a, "true", filters=json.dumps(filters))
        else:
            response = read_row(
                clients["member"], a["dataset"].id, a["rows"][0].id, filters
            )
    start.assert_called_once_with()
    assert statistics.call_count == 1
    assert scan.call_count == 2
    deadline = statistics.call_args.kwargs["deadline"]
    assert scan.call_args_list[0].args[-1] is deadline
    assert scan.call_args_list[1].args[-1] is deadline
    filtered = result(response)
    row_id = str(a["rows"][0].id)
    if reader == "table":
        assert filtered["metadata"]["total_rows"] == 1
        assert [row["row_id"] for row in filtered["table"]] == [row_id]
    else:
        assert filtered["current"]["row_id"] == row_id
        assert filtered["next"]["row_id"] == []
    assert connection.get_autocommit() is True
    assert connection.in_atomic_block is False
    assert timeout_setting() == initial
