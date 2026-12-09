"""``or(...)`` and ``not(...)`` in the results ``filter=`` expression.

Parser and row predicate only, over plain rows: no database is read.
"""

from types import SimpleNamespace

import pytest

from model_hub.services.results_filter_expression import (
    PublicQueryError,
    parse_results_filter,
)
from model_hub.services.results_selection import ResultsReadError, expression_filter
from tracer.services.public_query.expression import (
    MAX_COMPARISONS,
    parse_filter_expression,
)

METRIC = "11111111-1111-1111-1111-111111111111"
RUNS = ["aaaaaaaa-0000-0000-0000-000000000001", "aaaaaaaa-0000-0000-0000-000000000002"]


def row(name, first, second, inputs="alpha"):
    def cell(status, score):
        return {
            "status": status,
            "scores": {METRIC: {"status": "assessed", "value": score, "trials": []}},
            "trials_detail": [{"output": f"out {score}"}],
        }

    return {
        "example_id": name,
        "inputs": inputs,
        "metadata": {"tier": 1},
        "results": {RUNS[0]: cell("completed", first), RUNS[1]: cell("error", second)},
    }


ROWS = [row("r0", 0.0, 1.0), row("r1", 1.0, 0.0), row("r2", 0.5, 0.5, "beta")]


@pytest.fixture
def selection():
    return SimpleNamespace(
        runs=[SimpleNamespace(id=rid, status="completed") for rid in RUNS],
        bindings={rid: {METRIC: object()} for rid in RUNS},
        baseline_run_id=None,
        items={},
        plans={},
    )


def kept(selection, expression):
    predicate = expression_filter(selection, parse_results_filter(expression))
    return [r["example_id"] for r in ROWS if predicate(r)]


def test_or_parses_into_a_tree_of_conditions():
    tree = parse_results_filter(f'or(eq(status, "error"), lt(eval.{METRIC}, 0.5))')
    assert tree.op == "or"
    assert [c.kind for c in tree.children] == ["status", "score"]


def test_no_expression_is_no_filter(selection):
    assert parse_results_filter("") == []
    assert expression_filter(selection, parse_results_filter(None)) is None


def test_or_keeps_rows_either_condition_holds(selection):
    expression = f"or(lt(eval.{METRIC}, 0.1), gt(eval.{METRIC}, 0.9))"
    assert kept(selection, expression) == ["r0", "r1"]


def test_not_inverts_a_condition(selection):
    assert kept(selection, f"not(eq(eval.{METRIC}, 0.5))") == ["r0", "r1"]


def test_not_reads_the_rows_own_input(selection):
    assert kept(selection, 'not(has_substring(input, "ALPHA"))') == ["r2"]
    assert kept(selection, 'or(has_substring(input, "beta"), eq(metadata.tier, 2))') == [
        "r2"
    ]


def test_or_and_not_nest_under_and(selection):
    expression = (
        f"and(or(lt(eval.{METRIC}, 0.1), gt(eval.{METRIC}, 0.9)), "
        f'not(eq(run_id, "{RUNS[0]}")))'
    )
    assert kept(selection, expression) == ["r0", "r1"]
    only_second = f'and(not(eq(run_id, "{RUNS[0]}")), gt(eval.{METRIC}, 0.9))'
    assert kept(selection, only_second) == ["r0"]


def test_one_run_satisfies_the_whole_expression(selection):
    both = f'and(eq(status, "error"), gt(eval.{METRIC}, 0.9))'
    assert kept(selection, both) == ["r0"]
    assert kept(selection, f'or({both}, eq(status, "nothing"))') == ["r0"]


def test_an_unknown_run_inside_or_is_not_found(selection):
    tree = parse_results_filter(
        'or(eq(status, "x"), eq(run_id, "aaaaaaaa-0000-0000-0000-0000000000ff"))'
    )
    with pytest.raises(ResultsReadError) as caught:
        expression_filter(selection, tree)
    assert caught.value.status == 404


def test_an_unscored_evaluator_inside_not_is_refused(selection):
    other = "22222222-2222-2222-2222-222222222222"
    tree = parse_results_filter(f"not(gt(eval.{other}, 1))")
    with pytest.raises(ResultsReadError):
        expression_filter(selection, tree)


@pytest.mark.parametrize(
    "text,needle",
    [
        ("or()", "at least one"),
        ('not(eq(status, "a"), eq(status, "b"))', "exactly one"),
        ('or(eq(status, "a"), "b")', "or(...)"),
        ('not(contains(status, "a"))', "contains"),
        ('or(eq(nonsense, "a"))', "nonsense"),
    ],
)
def test_malformed_or_and_not_are_refused(text, needle):
    with pytest.raises(PublicQueryError) as caught:
        parse_results_filter(text)
    assert needle in caught.value.message


def test_conditions_inside_or_count_against_the_cap():
    text = "or(" + ",".join(['eq(status, "completed")'] * (MAX_COMPARISONS + 1)) + ")"
    with pytest.raises(PublicQueryError):
        parse_results_filter(text)


def test_public_observe_parser_still_refuses_or_and_not():
    for text in ('or(eq(name, "a"), eq(name, "b"))', 'not(eq(name, "a"))'):
        with pytest.raises(PublicQueryError):
            parse_filter_expression(text)
