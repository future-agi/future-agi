"""Language classification retains the reader's wall and projection fences."""

from types import SimpleNamespace
from uuid import UUID

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.dataset_translation_support import url
from model_hub.tests.test_dataset_failed_filters import read_row, read_table

pytest_plugins = ["model_hub.tests.dataset_translation_support"]
pytestmark = pytest.mark.django_db
FILTERS = [
    {
        "column_id": "system:language",
        "filter_config": {
            "filter_type": "categorical",
            "filter_op": "in",
            "filter_value": ["__other__"],
        },
    }
]


def read(client, actor, reader):
    if reader == "row":
        return read_row(client, actor["dataset"].id, actor["rows"][0].id, FILTERS)
    if reader == "table":
        return read_table(client, actor["dataset"].id, FILTERS)
    return client.get(url(actor["dataset"]))


@pytest.mark.parametrize("reader", ["row", "table", "summary"])
def test_language_detection_stops_before_next_cell_at_request_deadline(
    actors,
    monkeypatch,
    reader,
):
    a, _, client, _, provider = actors
    from model_hub.services import bounded_dataset_read as bounded
    from model_hub.services import dataset_collab_translate as service

    clock = [100.0]
    monkeypatch.setattr(bounded.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bounded, "DATASET_TABLE_SERVER_WALL_SECONDS", 1.0)
    original = service.detect
    original_start = bounded.BoundedDatasetReadDeadline.start
    seen, started = [], []

    def start():
        deadline = original_start()
        started.append(deadline)
        return deadline

    monkeypatch.setattr(bounded.BoundedDatasetReadDeadline, "start", start)

    def detect(text, *, deadline=None):
        assert deadline is started[0]
        assert deadline.expires_at == 101.0
        seen.append(text)
        answer = original(text, deadline=deadline)
        clock[0] = 102.0
        return answer

    monkeypatch.setattr(service, "detect", detect)
    response = read(client, a, reader)
    assert response.status_code == 503, response.content
    assert len(started) == 1
    assert seen == ["Hola, mi pedido no está aquí."]
    if reader != "summary":
        assert response.json()["code"] == "dataset_read_unavailable"
    else:
        assert response.json() == {
            "status": False,
            "result": "Language statistics exceeded the read deadline.",
        }
    provider.assert_not_called()


def test_language_detection_checkpoints_inside_one_complete_value(actors, monkeypatch):
    from model_hub.services import bounded_dataset_read as bounded
    from model_hub.services import dataset_collab_translate as service

    clock = [0.0]
    monkeypatch.setattr(bounded.time, "monotonic", lambda: clock[0])
    deadline = bounded.BoundedDatasetReadDeadline(expires_at=1.0)
    original = service.re.finditer
    consumed = []

    def words(pattern, text):
        for match in original(pattern, text):
            consumed.append(match.group())
            clock[0] = 2.0
            yield match

    monkeypatch.setattr(service.re, "finditer", words)
    with pytest.raises(bounded.BoundedDatasetReadDeadlineExceeded):
        service.detect("hello " * 2000, deadline=deadline)
    assert consumed == ["hello"]


@pytest.mark.parametrize("reader", ["row", "table", "summary"])
def test_unrequested_oversized_input_never_reaches_language_detector(
    actors,
    monkeypatch,
    reader,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    # Multi-byte data must be checked by bytes, not just character length.
    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 128)
    Cell.no_workspace_objects.filter(pk=a["cells"][1].pk).update(value="界" * 43)
    original = service.detect
    seen = []

    def detect(text, **kwargs):
        seen.append(text)
        return original(text, **kwargs)

    monkeypatch.setattr(service, "detect", detect)
    with CaptureQueriesContext(connection) as queries:
        response = read(client, a, reader)
    assert response.status_code == 413, response.content
    assert seen == ["Hola, mi pedido no está aquí."]
    assert any("CASE WHEN" in item["sql"] for item in queries)
    message = "A language input exceeds the dataset cell value limit."
    if reader == "summary":
        assert response.json() == {"status": False, "result": message}
    else:
        assert response.json()["code"] == "dataset_read_limit_exceeded"
    # Independent selected-row targets remain usable despite the other row.
    response = client.get(
        url(a["dataset"]),
        {
            "row_id": str(a["rows"][0].id),
            "include_statistics": "false",
        },
    )
    assert response.status_code == 200
    assert response.json()["result"]["fields"][0]["available"][0] == "en"
    provider.assert_not_called()


def test_language_plan_bounds_each_projection_without_omitting_rows(
    actors,
    monkeypatch,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 128)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 256)
    extra = Row.no_workspace_objects.bulk_create(
        [Row(dataset=a["dataset"], order=index + 2) for index in range(7)]
    )
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(dataset=a["dataset"], row=row, column=a["column"], value=text)
            for row, text in zip(extra, ["hello"] * 6 + ["注文です"], strict=True)
        ]
    )
    # Latest-cell semantics still apply; an older oversized duplicate is not read.
    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(value="x" * 129)
    Cell.no_workspace_objects.create(
        dataset=a["dataset"],
        row=a["rows"][0],
        column=a["column"],
        value="hola",
    )
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["dataset_language"] == "en"
    assert result["other_language_rows"] == {
        "count": 2,
        "row_ids": [str(a["rows"][0].id), str(extra[-1].id)],
    }
    projections = [item["sql"] for item in queries if "CASE WHEN" in item["sql"]]
    assert len(projections) == 5
    assert all("LIMIT 2" in sql for sql in projections)
    assert all('"value_infos"' not in sql for sql in projections)
    assert all('"feedback_info"' not in sql for sql in projections)
    provider.assert_not_called()


def test_language_plan_preserves_input_precedence_across_projection_batches(
    actors,
    monkeypatch,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 128)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 128)
    alternate = Column.no_workspace_objects.create(
        dataset=a["dataset"],
        name="alternate",
        source="OTHERS",
        data_type="text",
    )
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
        column_config={
            str(column.id): {"role": "input"} for column in [a["column"], alternate]
        },
        column_order=[str(a["column"].id), str(alternate.id)],
    )
    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(value="")
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(dataset=a["dataset"], row=row, column=alternate, value="注文です")
            for row in a["rows"]
        ]
    )
    response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    assert response.json()["result"]["dataset_language"] == "en"
    assert response.json()["result"]["other_language_rows"] == {
        "count": 1,
        "row_ids": [str(a["rows"][0].id)],
    }
    provider.assert_not_called()


def test_language_plan_batches_small_values_without_maximum_sized_slots(
    actors,
    monkeypatch,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 16384)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 32768)
    extra = Row.no_workspace_objects.bulk_create(
        [Row(dataset=a["dataset"], order=index + 2) for index in range(7)]
    )
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(dataset=a["dataset"], row=row, column=a["column"], value=text)
            for row, text in zip(extra, ["hello"] * 6 + ["注文です"], strict=True)
        ]
    )
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["dataset_language"] == "en"
    assert result["other_language_rows"] == {
        "count": 2,
        "row_ids": [str(a["rows"][0].id), str(extra[-1].id)],
    }
    projections = [item["sql"] for item in queries if "CASE WHEN" in item["sql"]]
    assert len(projections) == 2
    assert all("LIMIT 8" in sql for sql in projections)
    assert all('"value_infos"' not in sql for sql in projections)
    assert all('"feedback_info"' not in sql for sql in projections)
    provider.assert_not_called()


def test_large_language_input_is_fetched_whole_in_a_single_value_projection(
    actors,
    monkeypatch,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 8192)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 8192)
    text = " " * 4097 + "注文"
    Cell.no_workspace_objects.filter(pk=a["cells"][1].pk).update(value=text)
    seen = []
    original = service.detect

    def detect(value, **kwargs):
        seen.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(service, "detect", detect)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["dataset_language"] == "es"
    assert result["other_language_rows"] == {
        "count": 1,
        "row_ids": [str(a["rows"][1].id)],
    }
    assert seen == ["Hola, mi pedido no está aquí.", text]
    projections = [item["sql"] for item in queries if "CASE WHEN" in item["sql"]]
    assert len(projections) == 2
    assert "LIMIT 2" in projections[0]
    assert "LIMIT 1" in projections[1]
    provider.assert_not_called()


@pytest.mark.parametrize("interleaved", [False, True])
def test_large_language_inputs_share_byte_bounded_projections(
    actors,
    monkeypatch,
    interleaved,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 16384)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 32768)
    extra = Row.no_workspace_objects.bulk_create(
        [Row(dataset=a["dataset"], order=index + 2) for index in range(11)]
    )
    texts = [" " * 10000 + "hello"] * 10 + [" " * 10000 + "注文です"]
    if interleaved:
        texts[1::2] = ["hello"] * 5
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(dataset=a["dataset"], row=row, column=a["column"], value=text)
            for row, text in zip(extra, texts, strict=True)
        ]
    )
    seen = []
    original = service.detect

    def detect(value, **kwargs):
        seen.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(service, "detect", detect)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["dataset_language"] == "en"
    assert result["other_language_rows"] == {
        "count": 2,
        "row_ids": [str(a["rows"][0].id), str(extra[-1].id)],
    }
    # Identical complete texts are classified once per read, including across pages.
    expected = [" " * 10000 + "hello"]
    if interleaved:
        expected.append("hello")
    assert seen == [
        "Hola, mi pedido no está aquí.",
        "Hello, where is my order?",
        *expected,
        " " * 10000 + "注文です",
    ]
    # Two small-value pages; each overflow group holds at most three whole values.
    # BASE needs seven projections; individual fallbacks need thirteen or eight.
    projections = [item["sql"] for item in queries if "CASE WHEN" in item["sql"]]
    limits = [8, 3, 8, 3] if interleaved else [8, 3, 3, 8, 3, 2]
    assert len(projections) == len(limits)
    for sql, limit in zip(projections, limits, strict=True):
        assert f"LIMIT {limit}" in sql
        assert sql.count("SELECT ") == 1
        assert " JOIN " not in sql
        if connection.vendor == "postgresql":
            assert 'DISTINCT ON ("model_hub_cell"."row_id", ' in sql
        assert '"value_infos"' not in sql
        assert '"feedback_info"' not in sql
    provider.assert_not_called()


def test_classified_rows_do_not_fetch_later_large_inputs(actors, monkeypatch):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 16384)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 32768)
    alternate = Column.no_workspace_objects.create(
        dataset=a["dataset"],
        name="alternate",
        source="OTHERS",
        data_type="text",
    )
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
        column_config={
            str(column.id): {"role": "input"} for column in [a["column"], alternate]
        },
        column_order=[str(a["column"].id), str(alternate.id)],
    )
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(
                dataset=a["dataset"],
                row=row,
                column=alternate,
                value=" " * 4097 + "注文",
            )
            for row in a["rows"]
        ]
    )
    seen = []
    original = service.detect

    def detect(value, **kwargs):
        seen.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(service, "detect", detect)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["dataset_language"] == "en"
    assert result["other_language_rows"] == {
        "count": 1,
        "row_ids": [str(a["rows"][0].id)],
    }
    assert seen == ["Hola, mi pedido no está aquí.", "Hello, where is my order?"]
    projections = [item["sql"] for item in queries if "CASE WHEN" in item["sql"]]
    assert len(projections) == 1
    assert "LIMIT 8" in projections[0]
    provider.assert_not_called()


@pytest.mark.parametrize(
    "replacement, status, message",
    [
        ("界" * 2000, 503, "Language statistics exceeded the read deadline."),
        ("界" * 3000, 413, "A language input exceeds the dataset cell value limit."),
    ],
)
def test_changed_overflow_size_cannot_exceed_its_projection_slot(
    actors,
    monkeypatch,
    replacement,
    status,
    message,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 8192)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 16384)
    cell = Cell.no_workspace_objects.filter(pk=a["cells"][1].pk)
    text = " " * 4097 + "注文"
    cell.update(value=text)
    seen = []
    original = service.detect

    def detect(value, **kwargs):
        seen.append(value)
        # The metadata page has already reserved the original byte count.
        cell.update(value=replacement)
        return original(value, **kwargs)

    monkeypatch.setattr(service, "detect", detect)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url(a["dataset"]))
    assert response.status_code == status, response.content
    assert response.json() == {"status": False, "result": message}
    assert seen == ["Hola, mi pedido no está aquí."]
    projections = [item["sql"] for item in queries if "CASE WHEN" in item["sql"]]
    assert len(projections) == 2
    assert f" = {len(text.encode())}" in projections[1]
    provider.assert_not_called()


def test_latest_language_probe_keeps_cell_scope_without_repeating_batch_joins(actors):
    a, b, client, _, provider = actors
    # Neither a tombstone nor an inconsistent foreign-dataset cell may win.
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(
                dataset=a["dataset"],
                row=a["rows"][0],
                column=a["column"],
                value="hello",
                deleted=True,
            ),
            Cell(
                dataset=b["dataset"],
                row=a["rows"][0],
                column=a["column"],
                value="hello",
            ),
        ]
    )
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["dataset_language"] == "en"
    assert result["other_language_rows"] == {
        "count": 1,
        "row_ids": [str(a["rows"][0].id)],
    }
    projections = [item["sql"] for item in queries if "CASE WHEN" in item["sql"]]
    assert len(projections) == 1
    # No estimate-sensitive per-cell lookup remains, even inside the scan.
    assert projections[0].count("SELECT ") == 1
    assert " JOIN " not in projections[0]
    if connection.vendor == "postgresql":
        assert 'DISTINCT ON ("model_hub_cell"."row_id", ' in projections[0]
    provider.assert_not_called()


@pytest.mark.parametrize("reader", ["row", "table", "summary"])
def test_language_read_restores_outer_transaction_timeout(actors, reader):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL statement timeouts are required")
    a, _, client, _, provider = actors
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('statement_timeout', '37s', true)")
            cursor.execute("SHOW statement_timeout")
            assert cursor.fetchone() == ("37s",)
        response = read(client, a, reader)
        assert response.status_code == 200, response.content
        # This is still the same enclosing transaction, not a new connection.
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            assert cursor.fetchone() == ("37s",)
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)
    provider.assert_not_called()


@pytest.mark.parametrize("failure", ["python", "sql"])
def test_failed_language_read_restores_outer_transaction_timeout(
    actors,
    monkeypatch,
    failure,
):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL statement timeouts are required")
    a, _, client, _, provider = actors
    from model_hub.services import bounded_dataset_read as bounded
    from model_hub.services import dataset_collab_translate as service

    def fail(text, *, deadline=None):
        if failure == "sql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")
        raise bounded.BoundedDatasetReadDeadlineExceeded("Read stopped.")

    monkeypatch.setattr(service, "detect", fail)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('statement_timeout', '37s', true)")
        response = client.get(url(a["dataset"]))
        assert response.status_code == 503, response.content
        assert response.json() == {
            "status": False,
            "result": "Language statistics exceeded the read deadline.",
        }
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            assert cursor.fetchone() == ("37s",)
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)
    provider.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_language_read_bounds_sql_and_restores_autocommit(actors):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL statement timeouts are required")
    a, _, client, _, provider = actors
    assert connection.get_autocommit() is True
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        initial = cursor.fetchone()
    timeouts = []

    def observe(execute, sql, params, many, context):
        if 'FROM "model_hub_cell"' in sql or 'FROM "model_hub_row"' in sql:
            assert connection.in_atomic_block is True
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT setting::int FROM pg_settings "
                    "WHERE name = 'statement_timeout'"
                )
                timeouts.append(cursor.fetchone()[0])
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe):
        response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    assert response.json()["result"]["other_language_rows"] == {
        "count": 1,
        "row_ids": [str(a["rows"][0].id)],
    }
    assert len(timeouts) == 3
    assert all(value > 0 for value in timeouts)
    assert timeouts == sorted(timeouts, reverse=True)
    assert connection.get_autocommit() is True
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        assert cursor.fetchone() == initial
    provider.assert_not_called()


@pytest.mark.parametrize("row_count, pages", [(32, 1), (1001, 2), (2000, 2)])
def test_language_statistics_queries_follow_literal_key_pages(
    actors,
    monkeypatch,
    row_count,
    pages,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 16384)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 6 * 1024 * 1024)
    monkeypatch.setattr(service, "DATASET_TABLE_EXACT_MAX_CELLS", 1000)
    added = Row.no_workspace_objects.bulk_create(
        [
            # Reverse UUID order makes restoring row display order observable.
            Row(id=UUID(int=10000 - index), dataset=a["dataset"], order=index)
            for index in range(2, row_count)
        ],
        batch_size=500,
    )
    tail = added[-1]
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(
                dataset=a["dataset"],
                row=row,
                column=a["column"],
                value="注文です" if row.id == tail.id else "hello",
            )
            for row in added
        ],
        batch_size=500,
    )
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["statistics_included"] is True
    assert result["dataset_language"] == "en"
    assert result["other_language_rows"] == {
        "count": 2,
        "row_ids": [str(a["rows"][0].id), str(tail.id)],
    }
    cells = [q["sql"] for q in queries if 'FROM "model_hub_cell"' in q["sql"]]
    rows = [q["sql"] for q in queries if 'FROM "model_hub_row"' in q["sql"]]
    columns = [q["sql"] for q in queries if 'FROM "model_hub_column"' in q["sql"]]
    # Statistics: one live-column check, two SELECTs per page, one empty page.
    # The complete info read also loads the caller's text-column objects once.
    # Authorization and timeout-control queries are outside this data count.
    assert len(cells) == pages
    assert len(rows) == pages + 1
    assert len(columns) == 2
    assert len(cells) + len(rows) == 2 * pages + 1
    assert len(cells) + len(rows) + len(columns) == 2 * pages + 3
    for sql in cells:
        assert sql.count("SELECT ") == 1
        assert " JOIN " not in sql
        assert '"model_hub_cell"."row_id" IN (' in sql
        assert '"model_hub_cell"."column_id" IN (' in sql
        assert '"model_hub_cell"."dataset_id" =' in sql
        assert 'NOT "model_hub_cell"."deleted"' in sql
        assert "CASE WHEN" in sql
        assert '"value_infos"' not in sql
        assert '"feedback_info"' not in sql
        if connection.vendor == "postgresql":
            assert (
                'DISTINCT ON ("model_hub_cell"."row_id", "model_hub_cell"."column_id")'
            ) in sql
            assert sql.endswith("LIMIT 1000")
    assert all(sql.endswith("LIMIT 1000") for sql in rows)
    provider.assert_not_called()


@pytest.mark.parametrize("python_dedupe", [False, True])
def test_language_pages_keep_latest_cell_with_tied_timestamps(
    actors,
    monkeypatch,
    python_dedupe,
):
    a, _, _, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 128)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 256)
    if python_dedupe:
        # Exercise the portable branch without changing the real DB backend.
        monkeypatch.setattr(service, "connection", SimpleNamespace(vendor="sqlite"))
    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(deleted=True)
    duplicates = Cell.no_workspace_objects.bulk_create(
        [
            Cell(
                id=UUID(int=index),
                dataset=a["dataset"],
                row=a["rows"][0],
                column=a["column"],
                value="hola" if index == 6 else "x" * 129,
            )
            for index in range(1, 7)
        ]
    )
    Cell.no_workspace_objects.filter(pk__in=[cell.pk for cell in duplicates]).update(
        created_at=a["cells"][0].created_at,
    )
    tail = Row.no_workspace_objects.create(dataset=a["dataset"], order=2)
    Cell.no_workspace_objects.create(
        dataset=a["dataset"],
        row=tail,
        column=a["column"],
        value="注文です",
    )
    result = service.language_statistics(
        a["dataset"],
        [a["column"]],
        Row.no_workspace_objects.filter(
            dataset=a["dataset"],
            deleted=False,
        ),
    )
    assert result == ("en", [str(a["rows"][0].id), str(tail.id)])
    provider.assert_not_called()


def test_language_statistics_memoizes_exact_text_only_within_one_read(
    actors,
    monkeypatch,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    texts = ["hello", "123", "hello", "123", "注文です"]
    added = Row.no_workspace_objects.bulk_create(
        [Row(dataset=a["dataset"], order=index + 2) for index in range(len(texts))]
    )
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(dataset=a["dataset"], row=row, column=a["column"], value=text)
            for row, text in zip(added, texts, strict=True)
        ]
    )
    seen = []
    original = service.detect

    def detect(text, **kwargs):
        seen.append(text)
        return original(text, **kwargs)

    monkeypatch.setattr(service, "detect", detect)
    for _ in range(2):
        response = client.get(url(a["dataset"]))
        assert response.status_code == 200, response.content
        assert response.json()["result"]["dataset_language"] == "en"
        assert response.json()["result"]["other_language_rows"] == {
            "count": 2,
            "row_ids": [str(a["rows"][0].id), str(added[-1].id)],
        }
    assert (
        seen
        == [
            "Hola, mi pedido no está aquí.",
            "Hello, where is my order?",
            "hello",
            "123",
            "注文です",
        ]
        * 2
    )
    provider.assert_not_called()


@pytest.mark.parametrize(
    "replacement, status, message",
    [
        ("界" * 2000, 503, "Language statistics exceeded the read deadline."),
        ("界" * 3000, 413, "A language input exceeds the dataset cell value limit."),
    ],
)
def test_reserved_language_projection_guards_value_growth(
    actors,
    monkeypatch,
    replacement,
    status,
    message,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 8192)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 16384)
    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(
        value=" " * 4097 + "hola",
    )
    # The small whole-input preflight is gone. The remaining two-phase read
    # reserves an overflow value's bytes, then fetches only that reservation.
    measured, changed, seen = [], [], []
    original = service.detect

    def detect(text, **kwargs):
        seen.append(text)
        return original(text, **kwargs)

    def grow(execute, sql, params, many, context):
        if 'FROM "model_hub_cell"' in sql:
            if not measured:
                measured.append(True)
            elif not changed:
                changed.append(True)
                Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(
                    value=replacement,
                )
        return execute(sql, params, many, context)

    monkeypatch.setattr(service, "detect", detect)
    with connection.execute_wrapper(grow):
        response = client.get(url(a["dataset"]))
    assert response.status_code == status, response.content
    assert response.json() == {"status": False, "result": message}
    assert measured == [True]
    assert changed == [True]
    assert seen == []
    provider.assert_not_called()


@pytest.mark.parametrize("change", ["insert", "delete"])
def test_reserved_language_projection_rejects_changed_cells(
    actors,
    monkeypatch,
    change,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 8192)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 16384)
    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(
        value=" " * 4097 + "hola",
    )
    # The small whole-input preflight is gone. The remaining two-phase read
    # reserves an overflow value's bytes, then fetches only that reservation.
    measured, changed, seen = [], [], []
    original = service.detect

    def detect(text, **kwargs):
        seen.append(text)
        return original(text, **kwargs)

    def mutate(execute, sql, params, many, context):
        if 'FROM "model_hub_cell"' in sql:
            if not measured:
                measured.append(True)
            elif not changed:
                changed.append(True)
                if change == "insert":
                    # A replacement latest cell invalidates the reserved identity.
                    Cell.no_workspace_objects.create(
                        dataset=a["dataset"],
                        row=a["rows"][0],
                        column=a["column"],
                        value="注文です",
                    )
                else:
                    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(
                        deleted=True,
                    )
        return execute(sql, params, many, context)

    monkeypatch.setattr(service, "detect", detect)
    with connection.execute_wrapper(mutate):
        response = client.get(url(a["dataset"]))
    assert response.status_code == 503, response.content
    assert response.json() == {
        "status": False,
        "result": "Language statistics exceeded the read deadline.",
    }
    assert measured == [True]
    assert changed == [True]
    assert seen == []
    provider.assert_not_called()


@pytest.mark.parametrize("narrowed", [False, True])
def test_language_queries_use_live_literal_cell_scope(
    actors,
    monkeypatch,
    narrowed,
):
    a, b, _, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    monkeypatch.setattr(service, "MAX_LANGUAGE_VALUE_BYTES", 128)
    monkeypatch.setattr(service, "MAX_LANGUAGE_BATCH_BYTES", 6 * 1024 * 1024)
    early, last, deleted = Row.no_workspace_objects.bulk_create(
        [
            Row(dataset=a["dataset"], order=-1),
            Row(dataset=a["dataset"], order=2),
            Row(dataset=a["dataset"], order=3, deleted=True),
        ]
    )
    removed = Column.no_workspace_objects.create(
        dataset=a["dataset"],
        name="removed",
        source="OTHERS",
        data_type="text",
    )
    # The Python column objects may predate a soft deletion. Recheck membership
    # in SQL, without bringing either scope table into the outer cell scan.
    Column.no_workspace_objects.filter(pk=removed.pk).update(deleted=True)
    columns = [a["column"], removed, b["column"]]
    a["dataset"].column_config = {
        str(column.id): {"role": "input"} for column in columns
    }
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(dataset=a["dataset"], row=early, column=a["column"], value="注文です"),
            Cell(dataset=a["dataset"], row=last, column=a["column"], value="hello"),
            *[
                Cell(dataset=a["dataset"], row=row, column=column, value="x" * 129)
                for row, column in [
                    (deleted, a["column"]),
                    (b["rows"][0], a["column"]),
                    (a["rows"][0], removed),
                    (a["rows"][0], b["column"]),
                ]
            ],
        ]
    )
    rows = Row.all_objects.filter(
        pk__in=[row.pk for row in [*a["rows"], early, last, deleted, b["rows"][0]]]
    )
    expected = [str(early.id), str(a["rows"][0].id)]
    if narrowed:
        rows = rows.filter(pk__in=[row.pk for row in a["rows"]])
        expected = [str(a["rows"][0].id)]
    with CaptureQueriesContext(connection) as queries:
        result = service.language_statistics(a["dataset"], columns, rows)
    assert result == ("en", expected)
    scans = [item["sql"] for item in queries if 'FROM "model_hub_cell"' in item["sql"]]
    assert len(scans) == 1
    assert "CASE WHEN" in scans[0]
    for sql in scans:
        assert 'JOIN "model_hub_column"' not in sql
        assert 'JOIN "model_hub_row"' not in sql
        assert '"model_hub_cell"."dataset_id" =' in sql
        assert '"model_hub_cell"."column_id" IN (' in sql
        assert '"model_hub_cell"."row_id" IN (' in sql
        assert sql.count("SELECT ") == 1
        if connection.vendor == "postgresql":
            assert 'DISTINCT ON ("model_hub_cell"."row_id", ' in sql
        assert '"value_infos"' not in sql
        assert '"feedback_info"' not in sql
    provider.assert_not_called()
