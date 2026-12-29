"""Users First Active / Last Active filters compare instants, not strings.

The panel sends the viewer's wall time with its UTC offset
(``2026-12-23T10:00:00+05:30``). Both Users legs (the list's
``_output_where`` and the exact graph's ``_user_filter_clauses``) bind the
parsed instant as UTC microseconds, the same parse the Python post-filter
uses; a naive value is read as UTC and a bad value fails closed.
"""

from datetime import UTC, datetime

import pytest

from tracer.services.clickhouse.exact_graph_reads import _user_filter_clauses
from tracer.services.clickhouse.query_builders.base import (
    _parse_dt,
    _unix_microseconds,
    filter_value_microseconds,
)
from tracer.services.clickhouse.query_builders.user_list import UserListQueryBuilder
from tracer.services.users_list_manager import UsersListManager

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
IST_TEN = "2026-12-23T10:00:00+05:30"
UTC_0430 = _unix_microseconds(datetime(2026, 12, 23, 4, 30, tzinfo=UTC))
UTC_1000 = _unix_microseconds(datetime(2026, 12, 23, 10, 0, tzinfo=UTC))


def _condition(column: str, op: str, value):
    return UserListQueryBuilder._condition(
        column=column, op=op, value=value, prefix="p"
    )


def _filter(column_id: str, op: str, value, filter_type: str = "datetime"):
    return {
        "column_id": column_id,
        "property_id": f"system_attribute:{column_id}",
        "filter_config": {
            "filter_type": filter_type,
            "filter_op": op,
            "filter_value": value,
            "col_type": "SYSTEM_METRIC",
        },
    }


@pytest.mark.parametrize("column", ["activated_at", "last_active"])
def test_zoned_value_binds_its_utc_instant(column):
    clause, params = _condition(column, "greater_than", IST_TEN)

    assert clause == f"{column} > fromUnixTimestamp64Micro(%(p)s, 'UTC')"
    assert params == {"p": UTC_0430}


def test_naive_value_is_read_as_utc():
    _clause, zoned = _condition("activated_at", "greater_than", IST_TEN)
    _clause, naive = _condition("activated_at", "greater_than", "2026-12-23T04:30")
    _clause, naive_ten = _condition("activated_at", "greater_than", "2026-12-23T10:00")

    assert naive == zoned
    assert naive_ten == {"p": UTC_1000}


def test_user_first_active_after_picked_ist_time_is_kept():
    first_span = _unix_microseconds(datetime(2026, 12, 23, 4, 40, tzinfo=UTC))
    _clause, after_ten_ist = _condition("activated_at", "greater_than", IST_TEN)
    _clause, after_ten_utc = _condition(
        "activated_at", "greater_than", "2026-12-23T10:00"
    )
    _clause, after_1010_ist = _condition(
        "activated_at", "greater_than", "2026-12-23T10:10:00+05:30"
    )

    assert first_span > after_ten_ist["p"]
    assert not first_span > after_ten_utc["p"]
    assert not first_span > after_1010_ist["p"]


@pytest.mark.parametrize(
    ("op", "operator"), [("between", "BETWEEN"), ("not_between", "NOT BETWEEN")]
)
def test_range_binds_two_instants(op, operator):
    clause, params = _condition("last_active", op, [IST_TEN, "2026-12-23T10:00:00Z"])

    assert clause == (
        f"last_active {operator} fromUnixTimestamp64Micro(%(p_start)s, 'UTC') "
        "AND fromUnixTimestamp64Micro(%(p_end)s, 'UTC')"
    )
    assert params == {"p_start": UTC_0430, "p_end": UTC_1000}


@pytest.mark.parametrize("value", [IST_TEN, [IST_TEN], [IST_TEN, IST_TEN, IST_TEN]])
def test_malformed_range_fails_closed(value):
    assert _condition("activated_at", "between", value) == ("0 = 1", {})


def test_membership_binds_each_instant():
    clause, params = _condition("activated_at", "in", [IST_TEN, "2026-12-23T10:00:00Z"])

    assert clause == (
        "activated_at IN (fromUnixTimestamp64Micro(%(p_0)s, 'UTC'), "
        "fromUnixTimestamp64Micro(%(p_1)s, 'UTC'))"
    )
    assert params == {"p_0": UTC_0430, "p_1": UTC_1000}


def test_empty_membership_keeps_the_existing_rule():
    assert _condition("activated_at", "in", []) == ("0 = 1", {})
    assert _condition("activated_at", "not_in", [None, ""]) == ("1 = 1", {})


@pytest.mark.parametrize(
    ("op", "value"),
    [
        ("greater_than", "not a date"),
        ("greater_than", None),
        ("greater_than", ""),
        ("not_in", ["not a date"]),
        ("contains", IST_TEN),
        ("unknown_op", IST_TEN),
    ],
)
def test_bad_value_or_operator_fails_closed(op, value):
    assert _condition("last_active", op, value) == ("0 = 1", {})


def test_null_operators_are_unchanged():
    assert _condition("last_active", "is_null", None) == ("isNull(last_active)", {})
    assert _condition("last_active", "is_not_null", None) == (
        "isNotNull(last_active)",
        {},
    )


def test_other_columns_are_unchanged():
    assert _condition("num_active_days", "greater_than", 3) == (
        "num_active_days > %(p)s",
        {"p": 3},
    )


def _output_where(filters):
    return UserListQueryBuilder(
        organization_id="org", project_id=PROJECT_ID, filters=filters
    )._output_where()


def test_list_output_where_binds_the_instant():
    where, params = _output_where([_filter("activated_at", "greater_than", IST_TEN)])

    assert where == "activated_at > fromUnixTimestamp64Micro(%(user_filter_0)s, 'UTC')"
    assert params == {"user_filter_0": UTC_0430}


def test_list_keeps_a_malformed_range_closed():
    where, _params = _output_where([_filter("last_active", "between", [IST_TEN])])

    assert where == "0 = 1"


def test_created_at_non_date_filter_compares_activated_at_instant():
    where, params = _output_where(
        [_filter("created_at", "greater_than", IST_TEN, filter_type="number")]
    )

    assert where == "activated_at > fromUnixTimestamp64Micro(%(user_filter_0)s, 'UTC')"
    assert params == {"user_filter_0": UTC_0430}


def test_exact_graph_leg_binds_the_same_instant():
    _span, output, params, _needs_eval = _user_filter_clauses(
        [_filter("last_active", "less_than", IST_TEN)], project_id=PROJECT_ID
    )

    assert output == "last_active < fromUnixTimestamp64Micro(%(user_filter_0)s, 'UTC')"
    assert params == {"user_filter_0": UTC_0430}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-01-02T10:00:00+05:30", datetime(2026, 1, 2, 4, 30, tzinfo=UTC)),
        ("2026-01-02T10:00:00", datetime(2026, 1, 2, 10, 0, tzinfo=UTC)),
        ("2026-01-02T10:00:00Z", datetime(2026, 1, 2, 10, 0, tzinfo=UTC)),
        ("2026-01-02T10:00:00.250Z", datetime(2026, 1, 2, 10, 0, 0, 250_000, UTC)),
    ],
)
def test_users_and_timestamp_filters_read_the_same_instant(value, expected):
    timestamp_instant = _unix_microseconds(_parse_dt(value))
    _clause, users_params = _condition("activated_at", "greater_than", value)

    assert timestamp_instant == _unix_microseconds(expected)
    assert filter_value_microseconds(value) == timestamp_instant
    assert users_params == {"p": timestamp_instant}


def test_post_filter_and_sql_legs_share_one_parser():
    for value in (IST_TEN, "2026-12-23T04:30", [IST_TEN, "2026-12-23T10:00Z"]):
        assert UsersListManager._datetime_filter_value(
            value
        ) == filter_value_microseconds(value)
