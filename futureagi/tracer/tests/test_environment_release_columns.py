"""``environment`` and ``release`` are readable with and without their columns.

028_environment_release.sql adds the two columns to ``spans``. Until it is
applied, every read takes both values from the spans' attributes. The same
reads against a real table without the columns are in
``integration/test_environment_release_without_columns.py``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.v2 import env_release_columns, query_service
from tracer.services.clickhouse.v2.env_release_columns import (
    RECHECK_SECONDS,
    RETRY_SECONDS,
    environment_release_columns_exist,
    read_environment_release_from_attributes,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.env_release_sql import (
    ENVIRONMENT_FROM_ATTRS_SQL,
    ENVIRONMENT_READ_SQL,
    RELEASE_FROM_ATTRS_SQL,
    RELEASE_READ_SQL,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)

pytestmark = pytest.mark.unit

PROJECT = "11111111-1111-4111-8111-111111111111"


class _Client:
    """Answers the column lookup with ``(found, visible)`` and records reads."""

    host, port, database = "ch.test", 9000, "traces"
    server_enforced_readonly = False

    def __init__(self, answer):
        self.answer = answer
        self.lookups = 0
        self.statements = []

    def execute_read_with_progress(self, query, params, timeout_ms=None, settings=None):
        if query == env_release_columns._PROBE_SQL:
            self.lookups += 1
            if isinstance(self.answer, Exception):
                raise self.answer
            return [self.answer], [], 0.0, None, None
        self.statements.append(query)
        return [], [], 0.0, None, None


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = SimpleNamespace(value=1_000.0)
    monkeypatch.setattr(env_release_columns, "_monotonic", lambda: now.value)
    env_release_columns.clear_environment_release_columns_cache()
    yield now
    env_release_columns.clear_environment_release_columns_cache()


def _direct_write_client(monkeypatch, answer):
    client = _Client(answer)
    monkeypatch.setattr(query_service, "get_v2_query_client", lambda: client)
    return client


def _dashboard_builder():
    return DashboardQueryBuilderV2(
        {
            "project_ids": [PROJECT],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [],
            "filters": [],
            "breakdowns": [],
        }
    )


def _replay_columns_by_environment(builder):
    return builder._exact_replay_packed_columns(
        ("deployment.environment",),
        overflow=False,
        env_rel_dims=frozenset({"environment"}),
    )


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((2, 60), True),
        ((0, 58), False),
        ((1, 59), False),
        # A role that may not read the table's columns sees none of them.
        ((0, 0), True),
        (RuntimeError("no connection"), True),
    ],
)
def test_the_columns_are_missing_only_when_the_table_shows_it(answer, expected):
    assert environment_release_columns_exist(_Client(answer)) is expected


def test_found_columns_are_looked_up_once(clock):
    client = _Client((2, 60))

    assert environment_release_columns_exist(client)
    clock.value += 1_000_000
    assert environment_release_columns_exist(client)

    assert client.lookups == 1


def test_missing_columns_are_looked_up_again_so_no_restart_is_needed(clock):
    client = _Client((0, 58))
    assert not environment_release_columns_exist(client)

    clock.value += RECHECK_SECONDS - 1
    client.answer = (2, 60)
    assert not environment_release_columns_exist(client)
    assert client.lookups == 1

    clock.value += 1
    assert environment_release_columns_exist(client)
    assert client.lookups == 2


def test_a_failed_lookup_is_tried_again_after_a_short_time(clock):
    client = _Client(RuntimeError("no connection"))
    assert environment_release_columns_exist(client)

    # The other reads of the same request do not wait for it again.
    clock.value += RETRY_SECONDS - 1
    client.answer = (0, 58)
    assert environment_release_columns_exist(client)
    assert client.lookups == 1

    clock.value += 1
    assert not environment_release_columns_exist(client)
    assert client.lookups == 2


def test_a_failed_lookup_keeps_the_last_answer(clock):
    client = _Client((0, 58))
    assert not environment_release_columns_exist(client)

    clock.value += RECHECK_SECONDS
    client.answer = RuntimeError("no connection")
    assert not environment_release_columns_exist(client)
    assert client.lookups == 2

    clock.value += RETRY_SECONDS
    client.answer = (2, 60)
    assert environment_release_columns_exist(client)
    assert client.lookups == 3


def test_a_failed_lookup_leaves_the_answer_of_another_request(clock):
    client = _Client(RuntimeError("no connection"))
    lookup = client.execute_read_with_progress

    def answered_meanwhile(*args, **kwargs):
        client.execute_read_with_progress = lookup
        client.answer = (2, 60)
        assert environment_release_columns_exist(client)
        raise RuntimeError("no connection")

    client.execute_read_with_progress = answered_meanwhile
    assert environment_release_columns_exist(client)

    clock.value += 1_000_000
    assert environment_release_columns_exist(client)
    assert client.lookups == 1


def test_the_metrics_of_one_chart_share_a_failed_lookup(monkeypatch):
    client = _direct_write_client(monkeypatch, RuntimeError("no connection"))
    builder = _dashboard_builder()
    for _ in range(3):
        packed = dict(_replay_columns_by_environment(builder))
        assert "environment" in packed
    sql = f"SELECT {ENVIRONMENT_READ_SQL} FROM spans"
    AnalyticsQueryService(ch_client=client).execute_ch_query(sql, {})

    assert client.lookups == 1
    assert client.statements[-1] == sql


def test_each_database_has_its_own_answer():
    old, new = _Client((0, 58)), _Client((2, 60))
    new.database = "other"

    assert not environment_release_columns_exist(old)
    assert environment_release_columns_exist(new)
    assert not environment_release_columns_exist(old)


@pytest.mark.parametrize("alias", ["", "s"])
@pytest.mark.parametrize(
    ("expression", "from_attributes"),
    [
        (ENVIRONMENT_READ_SQL, ENVIRONMENT_FROM_ATTRS_SQL),
        (RELEASE_READ_SQL, RELEASE_FROM_ATTRS_SQL),
    ],
)
def test_a_read_goes_to_the_attributes_without_the_columns(
    alias, expression, from_attributes
):
    if alias:
        expression = DashboardQueryBuilder._qualify_span_expression(expression, alias)
        from_attributes = DashboardQueryBuilder._qualify_span_expression(
            from_attributes, alias
        )
    sql = f"SELECT {expression} AS value FROM spans AS s"

    assert read_environment_release_from_attributes(sql, _Client((2, 60))) == sql

    env_release_columns.clear_environment_release_columns_cache()
    read = read_environment_release_from_attributes(sql, _Client((0, 58)))
    prefix = f"{alias}." if alias else ""
    assert f"toString({prefix}environment)" not in read
    assert f"toString({prefix}release)" not in read
    assert from_attributes in read


def test_the_query_service_sends_a_statement_the_table_can_answer():
    sql = f"SELECT {ENVIRONMENT_READ_SQL} FROM spans"
    old = _Client((0, 58))
    AnalyticsQueryService(ch_client=old).execute_ch_query(sql, {})
    assert old.statements == [
        sql.replace("toString(environment)", "toString('')"),
    ]

    env_release_columns.clear_environment_release_columns_cache()
    new = _Client((2, 60))
    AnalyticsQueryService(ch_client=new).execute_ch_query(sql, {})
    assert new.statements == [sql]


def test_other_statements_need_no_lookup():
    client = _Client((0, 58))

    AnalyticsQueryService(ch_client=client).execute_ch_query(
        "SELECT count() FROM spans WHERE model = 'release'", {}
    )

    assert client.lookups == 0


@pytest.mark.parametrize("answer", [(2, 60), (0, 58)])
def test_the_span_collapse_carries_only_columns_the_table_has(monkeypatch, answer):
    _direct_write_client(monkeypatch, answer)
    packed = SpanListQueryBuilderV2._latest_state_packed_columns(
        f"{ENVIRONMENT_READ_SQL} = 'prod' AND {RELEASE_READ_SQL} = 'v1'"
    )

    assert ({"environment", "release"} <= set(packed)) is (answer[0] == 2)
    assert ("environment" in packed) is ("release" in packed) is (answer[0] == 2)
    # What the read expression falls back to.
    assert {"attrs_string", "resource_attrs"} <= set(packed)


@pytest.mark.parametrize("answer", [(2, 60), (0, 58)])
def test_the_dashboard_replay_carries_only_columns_the_table_has(monkeypatch, answer):
    _direct_write_client(monkeypatch, answer)
    packed = dict(_replay_columns_by_environment(_dashboard_builder()))

    assert ("environment" in packed) is (answer[0] == 2)
    assert "release" not in packed
    assert {"attrs_string", "resource_attrs"} <= set(packed)
