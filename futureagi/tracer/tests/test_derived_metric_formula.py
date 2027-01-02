from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.derived_metrics.formula import FormulaError, compile_formula
from tracer.services.derived_metrics.queries import (
    Scope,
    aggregate_select,
    snapshot_select,
)


@pytest.mark.parametrize(
    "formula",
    [
        "__import__('os').system('id')",
        "mean(x.__class__)",
        "mean(x[0])",
        "mean([x for x in y])",
        "mean(open('/etc/passwd'))",
        "mean(x ** 100000)",
        "ratio(x)",
        "mean(x, x)",
        "mean(x, key=1)",
        "mean(1e999)",
        "mean(1)",
        "mean(unknown)",
        "sum(sum(x))",
        "mean(x); DROP TABLE spans",
        "mean('value')",
        "mean(lambda: x)",
    ],
)
def test_rejects_unsafe_or_unbounded_expressions(formula):
    with pytest.raises(FormulaError):
        compile_formula(formula, ["x"])


def test_formula_is_parameterized_and_null_aware():
    result = compile_formula(
        "ratio(resolved == 1 and escalated == 0, resolved >= 0)",
        ["resolved", "escalated"],
    )
    assert result.kind == "ratio"
    assert result.required == ("escalated", "resolved")
    assert "%(constant_0)s" in result.numerator
    assert result.parameters == {
        "constant_0": 1.0,
        "constant_1": 0.0,
        "constant_2": 0.0,
    }
    assert "isNotNull(v_resolved)" in result.complete_sql
    assert "isFinite(v_escalated)" in result.complete_sql


@pytest.mark.parametrize(
    "text,eligible",
    [
        ("mean(x)", False),
        ("mean(x / 100)", False),
        ("ratio(x, y)", False),
        ("ratio(x, 1)", False),
        ("mean(x == 1)", True),
        ("mean(not x)", True),
        ("mean(x and y)", True),
        ("mean(x or y)", True),
        ("mean(1 - (x > 0))", True),
        ("mean(+(x > 0))", True),
        ("mean(-(x > 0))", False),
        ("mean((x > 0) + (y > 0))", False),
        ("mean((x > 0) * (y > 0))", True),
        ("mean(x * (y > 0))", False),
        ("ratio(x > 0, 1.0)", True),
        ("ratio(x > 0, True)", True),
        ("ratio(x > 0, x > 0)", True),
        ("ratio(x > 0 and y > 0, x > 0)", True),
        ("ratio((x > 0) * (y > 0), x > 0)", True),
        ("ratio(x > 0, y > 0)", False),
        ("ratio(x > 0 or y > 0, x > 0)", False),
        ("ratio(x and y, x)", False),
        # Numeric multiplication may underflow even when both operands are true.
        ("ratio(x and y, x * y and True)", False),
        ("ratio(x > 0, 0)", False),
        ("ratio(x > 0, 2)", False),
        ("sum(x > 0)", False),
        ("count_if(x > 0)", False),
    ],
)
def test_rate_eligibility_requires_formula_proof(text, eligible):
    # Numeric input bindings have no population bound, regardless of their sample.
    # This proof is re-derived from immutable definition text, never a live input.
    assert compile_formula(text, ["x", "y"]).rate_eligible is eligible


def test_row_division_uses_nullif_not_infinity():
    assert "nullIf(v_y, 0)" in compile_formula("mean(x / y)", ["x", "y"]).numerator


@pytest.mark.parametrize(
    "aliases", [["x", "x"], ["x); DROP TABLE spans"], ["mean"], ["A"], []]
)
def test_rejects_invalid_aliases(aliases):
    with pytest.raises(FormulaError):
        compile_formula("mean(x)", aliases)


def test_complexity_limit():
    with pytest.raises(FormulaError):
        compile_formula("mean(" + "+".join(["x"] * 129) + ")", ["x"])


def definition(**changes):
    values = {
        "formula": "ratio(resolved == 1 and escalated == 0, resolved >= 0)",
        "selection_unit": "session",
        "weighting": "inverse_probability",
        "cohort_key": "region",
        "inputs": [
            {
                "alias": alias,
                "source": "eval",
                "config_id": str(uuid4()),
                "config_hash": "a" * 64,
                "reducer": "latest",
            }
            for alias in ["resolved", "escalated"]
        ],
    }
    return SimpleNamespace(**{**values, **changes})


def test_snapshot_preaggregates_each_eval_and_session_before_join(settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    scope = Scope(uuid4(), uuid4(), uuid4())
    now = datetime.now(UTC)
    sql, params = snapshot_select(
        definition(),
        scope,
        now - timedelta(days=1),
        now,
        now,
        [{"field": "model", "value": "'; DROP TABLE spans;--"}],
        "",
    )
    compact = " ".join(sql.split())
    # Session evaluations join a distinct keyed membership: one row per canonical
    # session, kept only when that session belongs to exactly one unit. Span and
    # session targets share one keyed map, so the evaluation rows are referenced
    # (and, once ClickHouse inlines the WITH clause, read) exactly once.
    assert "eval_targets AS" in sql
    assert "ARRAY JOIN [(0, m.span_id), (1, m.session_id)] AS target" in compact
    assert "GROUP BY session_target, target_key" in compact
    assert (
        "HAVING session_target = 0 OR (notEmpty(target_key) AND min(m.unit_id) = max(m.unit_id))"
        in compact
    )
    assert (
        "INNER JOIN eval_targets t ON e.target_id = t.target_key"
        " AND toUInt8(e.target_type = 'session') = t.session_target" in compact
    )
    assert compact.count("FROM eval_rows") == 1
    assert "evaluation_values AS" in sql
    assert "AS v_resolved" in sql and "AS v_escalated" in sql
    assert sql.count("GROUP BY unit_id") == 1
    assert (
        "LIMIT 1 BY custom_eval_config_id, ifNull(config_hash, ''), target_type, target_id"
        in sql
    )
    assert "DROP TABLE" not in sql
    assert params["filter_0"] == "'; DROP TABLE spans;--"
    assert params["project_id"] == str(scope.project)
    assert params["org_id"] == str(scope.organization)
    assert "ifNull(config_hash, '') = %(hash_resolved)s" in sql
    assert "updated_at <= %(as_of)s" in sql
    assert "_version DESC LIMIT 1 BY project_id, trace_id, id" in sql
    assert "is_deleted = 0" in sql


def test_span_units_do_not_duplicate_session_target_evaluations(settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    now = datetime.now(UTC)
    sql, _ = snapshot_select(
        definition(selection_unit="span"),
        Scope(uuid4(), uuid4(), uuid4()),
        now,
        now,
        now,
        [],
        "",
    )
    compact = " ".join(sql.split())
    # Span units key evaluation targets by span identity only, and a session-target
    # evaluation can only match a session key, so it never attaches to a span unit.
    assert "(1, m.session_id)" not in sql
    assert "ARRAY JOIN [(0, m.span_id)] AS target" in compact
    assert "toUInt8(e.target_type = 'session') = t.session_target" in compact


def test_start_floor_bounds_the_span_read_and_nothing_else(settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    end = datetime(2026, 3, 10, tzinfo=UTC)
    start = end - timedelta(days=1)
    scope = Scope(uuid4(), uuid4(), uuid4())
    args = (definition(), scope, start, end, end, [], "")

    sql, params = snapshot_select(*args)
    bounded_sql, bounded_params = snapshot_select(
        *args, start_floor=start - timedelta(days=2)
    )

    bound = " AND start_time >= toDateTime64(%(start_floor)s, 6, 'UTC')"
    assert bounded_sql.count(bound) == 1
    assert bounded_sql.replace(bound, "") == sql
    assert bounded_params == {**params, "start_floor": "2026-03-07 00:00:00.000000"}


def test_rollups_are_weighted_sums_not_means_of_ratios():
    formula = compile_formula("ratio(resolved == 1, resolved >= 0)", ["resolved"])
    sql = aggregate_select("SELECT * FROM frozen", formula, rollup="user")
    assert "n / nullIf(probability, 0)" in sql
    assert "d / nullIf(probability, 0)" in sql
    assert "weighted_n / nullIf(weighted_d, 0)" in sql
    assert "GROUP BY group_key" in sql
    assert "invalid_probability_count > 0, 'invalid_probability'" in sql
    assert "unit_count = 0, 'no_data'" in sql
    assert "valid_count = 0, 'missing_inputs'" in sql


def test_count_has_no_denominator_and_empty_is_not_zero():
    sql = aggregate_select(
        "SELECT * FROM frozen",
        compile_formula("count_if(x > 0)", ["x"]),
        rollup="overall",
    )
    assert "if(valid_count > 0 AND isFinite(NULL), NULL, NULL) AS denominator" in sql
    assert "if(status = 'ok', computed_value, NULL)" in sql
    assert "GROUP BY group_key" not in sql
