"""Tests for ISO-8601 datetime boundary handling in public query filters."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tracer.services.public_query.expression import PublicQueryError
from tracer.services.public_query.translator import parse_datetime_value


@pytest.mark.parametrize(
    "raw",
    [
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59-01:00",
    ],
)
def test_parse_datetime_value_overflow_raises_invalid_filter(raw: str) -> None:
    with pytest.raises(PublicQueryError) as exc_info:
        parse_datetime_value(raw, field="start_time", param="filter")
    assert exc_info.value.code == "invalid_filter"
    assert exc_info.value.param == "filter"


def test_parse_datetime_value_overflow_uses_invalid_parameter_for_non_filter() -> None:
    with pytest.raises(PublicQueryError) as exc_info:
        parse_datetime_value(
            "0001-01-01T00:00:00+01:00",
            field="start_time",
            param="start_time",
        )
    assert exc_info.value.code == "invalid_parameter"
    assert exc_info.value.param == "start_time"


def test_parse_datetime_value_normal_offset_converts_to_utc() -> None:
    result = parse_datetime_value(
        "2026-06-01T02:00:00+02:00",
        field="start_time",
        param="filter",
    )
    assert result == datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
