"""Allocation guards fail before expanding values; consumed values are released."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import tracemalloc
from types import SimpleNamespace

import pytest

from model_hub.models.develop_dataset import Cell
from model_hub.tests.test_expression_authentication import snapshot
from model_hub.tests.test_expression_columns import (
    post,
    result,
    scopes,  # noqa: F401
    table,
    table_error,
)

MIB = 1024 * 1024


def guard_concatenations(monkeypatch):
    from model_hub.services import expression_language

    original = expression_language.operation
    sizes = []

    def guarded(op, args, *extra, **kwargs):
        if op == "+" and all(type(value) is str for value in args):
            size = sum(len(value.encode("utf-8")) for value in args)
            # Keep a regression against the old implementation safe to run:
            # fail BEFORE it could allocate even its first oversized string.
            assert size <= MIB, "Concatenation reached execution without preflight"
            sizes.append(size)
        return original(op, args, *extra, **kwargs)

    monkeypatch.setattr(expression_language, "operation", guarded)
    return sizes


@pytest.mark.django_db
def test_filter_refuses_near_limit_expansion_without_allocating_or_writing(
    scopes,
    monkeypatch,
):
    a, _, clients = scopes
    result(post(clients["member"], a, dry_run=True))
    Cell.no_workspace_objects.filter(pk=a["cells"][1].pk).update(value="x" * MIB)
    before = snapshot(a)
    sizes = guard_concatenations(monkeypatch)
    expr = "len(" + " + ".join(["question"] * 181) + ") > 0"
    assert len(expr) == 1997
    tracemalloc.start()
    try:
        response = table(clients["viewer"], a, expr)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert response.status_code == 400, response.content
    assert response.json() == table_error("Expression output exceeds 1 MiB.")
    assert sizes and max(sizes) == 15 * 181
    assert peak < 64 * MIB
    assert snapshot(a) == before


@pytest.mark.django_db
@pytest.mark.parametrize("preview", [True, False])
def test_work_budget_refuses_repeated_scans_even_with_small_outputs(
    scopes,
    monkeypatch,
    preview,
):
    from model_hub.services import expression_budget

    a, _, clients = scopes
    result(post(clients["member"], a, dry_run=True))
    Cell.no_workspace_objects.filter(pk=a["cells"][1].pk).update(value="x" * MIB)
    before = snapshot(a)
    # Isolate the deterministic work cap from the independent wall-clock cap.
    monkeypatch.setattr(expression_budget, "time", SimpleNamespace(monotonic=lambda: 0))
    response = post(
        clients["member"],
        a,
        dry_run=preview,
        expr=" + ".join(["len(question)"] * 100),
    )
    assert response.status_code == 400
    assert response.json() == {
        "status": False,
        "result": "Expression evaluation work limit exceeded.",
    }
    assert snapshot(a) == before


def expression(text):
    from model_hub.services.expression_language import Expression

    column = SimpleNamespace(
        id="input", name="question", data_type="text", source="OTHERS"
    )
    return Expression(text, [column])


def test_consumed_concatenations_do_not_accumulate_in_memory(monkeypatch):
    from model_hub.services import expression_budget

    # A successful expression below both value and work limits; the old retained
    # results use over 6 MiB, while only two strings need coexist for each addition.
    monkeypatch.setattr(expression_budget, "time", SimpleNamespace(monotonic=lambda: 0))
    compiled = expression(" + ".join(["question"] * 20))
    value = "x" * (32 * 1024)
    tracemalloc.start()
    try:
        output = compiled.evaluate({"input": value})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert output == "x" * (640 * 1024)
    assert peak < 3 * MIB


def test_unicode_case_expansion_is_bounded_before_conversion():
    from model_hub.services.expression_syntax import ExpressionError

    with pytest.raises(ExpressionError) as error:
        expression("upper(question)").evaluate({"input": "ΐ" * (MIB // 2)})
    assert str(error.value) == "Expression output exceeds 1 MiB."


def test_each_evaluation_step_observes_the_callers_deadline():
    from model_hub.services.bounded_dataset_read import (
        BoundedDatasetReadDeadlineExceeded,
    )

    calls = []

    def checkpoint():
        calls.append(None)
        if len(calls) == 3:
            raise BoundedDatasetReadDeadlineExceeded(
                "The dataset read deadline was exceeded."
            )

    with pytest.raises(BoundedDatasetReadDeadlineExceeded) as error:
        expression("question + question").evaluate(
            {"input": "small"},
            predicate=True,
            checkpoint=checkpoint,
        )
    assert str(error.value) == "The dataset read deadline was exceeded."
    assert len(calls) == 3


def test_evaluation_wall_is_checked_inside_a_single_row(monkeypatch):
    from model_hub.services import expression_budget
    from model_hub.services.expression_syntax import ExpressionError

    clock = iter([0, 0, 2])
    monkeypatch.setattr(
        expression_budget, "time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    with pytest.raises(ExpressionError) as error:
        expression("question + question").evaluate({"input": "small"})
    assert str(error.value) == "Expression evaluation deadline exceeded."


@pytest.mark.django_db
def test_late_expansion_rolls_back_an_already_written_batch(scopes, monkeypatch):
    from django.db import connection

    from model_hub.models.develop_dataset import Row
    from tfc.middleware.workspace_context import workspace_context

    a, _, clients = scopes
    result(post(clients["member"], a, dry_run=True))
    with workspace_context(a["workspace"], organization=a["org"], user=a["user"]):
        for index in range(2, 101):
            row = Row.objects.create(dataset=a["dataset"], order=index)
            Cell.objects.create(
                dataset=a["dataset"],
                column=a["column"],
                row=row,
                value="x" * MIB if index == 100 else "x",
            )
    before = snapshot(a)
    guard_concatenations(monkeypatch)
    inserted = []

    def observe(execute, sql, params, many, context):
        response = execute(sql, params, many, context)
        if 'INSERT INTO "model_hub_cell"' in sql:
            inserted.append(True)
        return response

    with connection.execute_wrapper(observe):
        response = post(clients["member"], a, expr=" + ".join(["question"] * 181))
    assert response.status_code == 400
    assert response.json() == {
        "status": False,
        "result": "Expression output exceeds 1 MiB.",
    }
    assert inserted == [True]
    assert snapshot(a) == before


def test_live_operand_budget_is_separate_from_the_work_limit():
    from model_hub.services.expression_syntax import ExpressionError

    compiled = expression("coalesce(" + ",".join(["question"] * 20) + ")")
    with pytest.raises(ExpressionError) as error:
        compiled.evaluate({"input": "x" * MIB})
    assert str(error.value) == "Expression intermediate memory limit exceeded."


def test_json_escaping_is_sized_in_chunks_before_serialization(monkeypatch):
    from model_hub.services import expression_budget
    from model_hub.services.expression_syntax import ExpressionError

    original = expression_budget.json.dumps
    serialized = []

    def guarded(value, *args, **kwargs):
        assert isinstance(value, str) and len(value) <= 4096
        serialized.append(len(value))
        return original(value, *args, **kwargs)

    monkeypatch.setattr(expression_budget.json, "dumps", guarded)
    with pytest.raises(ExpressionError) as error:
        expression("lower(question)").evaluate({"input": {"key": "\x00" * (MIB // 4)}})
    assert str(error.value) == "Expression output exceeds 1 MiB."
    assert serialized and max(serialized) == 4096
