"""ClickHouse integration checks for the list eval readers' not-assessed
routing: the span and trace list eval queries execute on a real ClickHouse and
carry the not_assessed_count column.

Needs a real ClickHouse (isolated owned database, same harness as
test_eval_quality_routing_exact_ch.py); skipped/NOT RUN without one.
"""

from contextlib import contextmanager

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
)
from tracer.services.clickhouse.query_builders.span_list import SpanListQueryBuilder
from tracer.services.clickhouse.query_builders.trace_list import (
    TraceListQueryBuilder,
)
from tracer.services.clickhouse.schema import CDC_EVAL_LOGGER, _to_single_node_engine

pytestmark = pytest.mark.integration

PROJECT = "00000000-0000-4000-8000-000000000001"
# Valid ids that match no row: the eval table's trace_id is a UUID column.
NO_TRACE = "00000000-0000-4000-8000-0000000000aa"
NO_SPAN = "nope"


@contextmanager
def _store():
    with _ch_test_owned_database("test_add110_lists_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as native:
            native.execute(_to_single_node_engine(CDC_EVAL_LOGGER))
            yield native


@pytest.fixture(scope="module")
def native():
    with _store() as client:
        yield client


@pytest.fixture(autouse=True)
def _legacy_eval_table(settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"


def _run(native, sql, params):
    rows, columns = native.execute(sql, params, with_column_types=True)
    return rows, [name for name, _type in columns]


@pytest.mark.parametrize("count_mode", [False, True])
def test_span_eval_query_executes_with_not_assessed_column(native, count_mode):
    b = SpanListQueryBuilder(project_id=PROJECT, eval_config_ids=[PROJECT])
    sql, params = b.build_eval_query(
        [NO_SPAN], span_entities=[(NO_TRACE, NO_SPAN)], count_mode=count_mode
    )
    rows, names = _run(native, sql, params)
    assert "not_assessed_count" in names
    assert rows == []


@pytest.mark.parametrize("count_mode", [False, True])
def test_trace_eval_query_executes_with_not_assessed_column(native, count_mode):
    b = TraceListQueryBuilder(project_id=PROJECT, eval_config_ids=[PROJECT])
    sql, params = b.build_eval_query([NO_TRACE], count_mode=count_mode)
    rows, names = _run(native, sql, params)
    assert "not_assessed_count" in names
    assert rows == []
