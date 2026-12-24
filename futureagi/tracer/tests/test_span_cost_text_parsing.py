"""Unit tests for span cost text parsing parity with the collector."""

import math

import pytest

from tracer.utils.otel import _finite_float, _first_finite_cost, _reported_span_cost

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", 0.0),
        ("0.25", 0.25),
        ("  1.5e-3\t", 0.0015),
        ("\u00a00.42\u2003", 0.42),
        ("1_000.25_5", 1000.255),
        ("0x1p-2", 0.25),
        ("0X1.8p+1", 3.0),
        ("0x_1_0p0", 16.0),
        ("+0x.8p0", 0.5),
    ],
)
def test_finite_float_accepts_collector_valid_text_forms(raw, expected):
    assert _finite_float(raw) == pytest.approx(expected)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "NaN",
        "inf",
        "-Infinity",
        "_1.0",
        "1_.0",
        "1._0",
        "1__0.0",
        "1.0_",
        "1e_2",
        "0x1.0",
        "0x1p_2",
        "0x1p2_",
        "not-a-number",
    ],
)
def test_finite_float_rejects_non_finite_and_malformed_text(raw):
    assert _finite_float(raw) is None


def test_finite_float_numeric_and_bool_values():
    assert _finite_float(True) is None
    assert _finite_float(False) is None
    assert _finite_float(math.nan) is None
    assert _finite_float(math.inf) is None
    assert _finite_float(0.125) == 0.125


def test_reported_span_cost_parses_unicode_spaces_hex_and_separators():
    assert _reported_span_cost({"gen_ai.cost.total": "\u00a00x1p-2\u00a0"}) == 0.25
    assert _reported_span_cost({"gen_ai.cost.total": "1_000.5"}) == 1000.5
    assert (
        _first_finite_cost(
            {"gen_ai.cost.total": "1_.0", "llm.cost.total": "0.5"},
            ("gen_ai.cost.total", "llm.cost.total"),
        )
        == 0.5
    )


def test_run_traces_v3_cost_sql_handles_unicode_spaces_hex_and_separators():
    from simulate.services.run_traces_v3 import _cost_values_sql, _reported_cost_sql

    values_sql = _cost_values_sql()
    reported_sql = _reported_cost_sql()
    assert "replaceRegexpAll(value," in values_sql
    assert r"\x{00A0}" in values_sql
    assert "0[xX]" in values_sql
    assert "replaceAll(" in values_sql
    assert "toFloat64OrNull(" in values_sql
    assert values_sql in reported_sql
