r"""Unit tests for UTF-16 surrogate-pair \u escapes in public query expressions."""

from __future__ import annotations

import pytest

from model_hub.services.results_filter_expression import parse_results_filter
from tracer.services.public_query.errors import PublicQueryError
from tracer.services.public_query.expression import parse_filter_expression


def test_surrogate_pair_escape_decodes_to_supplementary_code_point() -> None:
    escaped = parse_filter_expression(r'eq(name,"\ud83d\ude80 launch")')
    raw = parse_filter_expression('eq(name,"\U0001f680 launch")')

    assert len(escaped) == 1
    assert escaped[0].value == "\U0001f680 launch"
    assert escaped[0].value == raw[0].value
    assert escaped[0].value.encode("utf-8") == "\U0001f680 launch".encode("utf-8")


def test_uppercase_surrogate_pair_and_bmp_escapes() -> None:
    upper = parse_filter_expression(r'eq(name,"\uD83D\uDE80 launch")')
    bmp = parse_filter_expression(r'eq(name,"caf\u00e9")')

    assert upper[0].value == "\U0001f680 launch"
    assert bmp[0].value == "caf\u00e9"


@pytest.mark.parametrize(
    "expr",
    [
        r'eq(name,"\ud83d x")',
        r'eq(name,"\ud83d\u0041")',
        r'eq(name,"\ude80")',
        r'eq(name,"\ud83d")',
        r'eq(name,"\ud83d\ud83d")',
    ],
)
def test_unpaired_surrogate_escapes_raise_invalid_filter(expr: str) -> None:
    with pytest.raises(PublicQueryError) as exc_info:
        parse_filter_expression(expr)

    assert exc_info.value.code == "invalid_filter"
    assert "Unpaired surrogate" in exc_info.value.message


def test_parse_results_filter_decodes_surrogate_pair_escape() -> None:
    condition = parse_results_filter(r'eq(status,"\ud83d\ude80")')
    assert condition.value == "\U0001f680"
