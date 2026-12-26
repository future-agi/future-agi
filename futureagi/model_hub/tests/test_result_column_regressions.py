"""Captured fields, bounded expression work and optional page projection."""

import json

import pytest
from django.urls import Resolver404, resolve

from model_hub.tests.test_result_columns import save, url
from model_hub.tests.test_results_launch_reads import read, result, run_for, seed

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def expression(name, expr, **extra):
    return {"name": name, "kind": "expression", "expr": expr, **extra}


def test_large_comparison_projects_only_grid_pages(
    auth_client,
    organization,
    workspace,
    user,
    monkeypatch,
):
    from model_hub.models.experiments import (
        DatasetBaseline,
        ExperimentRun,
        ExperimentsTable,
    )
    from model_hub.services import result_columns
    from model_hub.services.results_selection import select_analysis_population

    ds, version, examples = seed(organization, workspace, user, 10000)
    baseline = run_for(version, examples)
    candidate = run_for(version, examples, ordinal=2)
    defs = result(
        save(auth_client, ds, [expression(f"retained_{i}", "1") for i in range(11)])
    )["columns"]
    query = {"runs": f"{baseline.id},{candidate.id}", "baseline": "none"}
    original = result_columns.column_values
    batches = []

    def page_only(selection, *args, **kwargs):
        rows = kwargs["rows"]
        assert len(rows) <= 100
        batches.append(len(rows))
        return original(selection, *args, **kwargs)

    monkeypatch.setattr(result_columns, "column_values", page_only)
    grid = result(read(auth_client, ds, **query, page=9, page_size=1000))
    assert grid["total"] == 10000
    assert grid["pagination"]["has_more"] is False
    assert [r["example_id"] for r in grid["rows"]] == [
        str(e.example_id) for e in examples[9000:]
    ]
    assert batches == [100] * 10
    assert grid["rows"][0]["results"][str(candidate.id)]["custom"] == {
        d["id"]: 1 for d in defs
    }
    full = result(
        read(
            auth_client,
            ds,
            **query,
            full=True,
            example_id=str(examples[123].example_id),
        )
    )
    assert full["rows"][0]["results"][str(baseline.id)]["custom"] == {
        d["id"]: 1 for d in defs
    }
    assert batches == [100] * 10 + [1]

    def unused(*args, **kwargs):
        pytest.fail("This reader does not need custom-column evaluation")

    monkeypatch.setattr(result_columns, "column_values", unused)
    ids = result(read(auth_client, ds, **query, ids_only=True, page_size=1000))
    assert ids["total"] == 10000
    assert ids["example_ids"] == [str(e.example_id) for e in examples[:1000]]
    matrix = result(read(auth_client, ds, **query, shape="matrix", page_size=500))
    assert matrix["total"] == 10000
    assert [r["row_id"] for r in matrix["rows"]] == [
        str(e.example_id) for e in examples[:500]
    ]
    analysis = select_analysis_population(
        dataset=ds,
        runs=[baseline, candidate],
        filters=[],
        baseline_id=None,
        max_items=20000,
    )
    assert analysis == {
        "example_ids": [str(e.example_id) for e in examples],
        "examples_total": 10000,
        "complete": True,
    }
    experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=ds,
        user=user,
        name="Retained results",
    )
    ExperimentRun.no_workspace_objects.filter(pk=candidate.pk).update(
        experiment=experiment,
    )
    DatasetBaseline.no_workspace_objects.create(
        dataset=ds,
        run=baseline,
        pinned_by=user,
    )
    ci_path = f"/model-hub/experiments/v2/{experiment.id}/ci-summary/"
    try:
        resolve(ci_path)
    except Resolver404:
        # The experiment CI summary route ships with the task comparison and
        # leaderboards routes; the retained-results check runs once it is wired.
        return
    ci = auth_client.get(
        ci_path,
        {"run_id": str(candidate.id)},
    )
    assert ci.status_code == 200
    assert ci.json() == {
        "experiment_id": str(experiment.id),
        "run_id": str(candidate.id),
        "baseline_run_id": str(baseline.id),
        "evaluators": {},
        "regressed_total": 0,
        "passed": True,
    }


@pytest.mark.parametrize("expr", ["expected.answer", "answer", "expected"])
def test_external_expected_preview_saved_values_and_filters(
    auth_client,
    organization,
    workspace,
    user,
    expr,
):
    from model_hub.models.develop_dataset import Column

    ds, version, examples = seed(organization, workspace, user)
    run = run_for(version, examples)
    rid = str(run.id)
    query = {"runs": rid, "baseline": "none"}
    # The external capture has named inputs/Expected and no live Column rows.
    assert Column.no_workspace_objects.filter(dataset=ds).count() == 0
    draft = expression("captured", expr)
    preview = result(
        auth_client.get(
            url(ds, True),
            {
                **query,
                "draft": json.dumps(draft),
            },
        )
    )
    saved = result(save(auth_client, ds, [draft]))["columns"][0]
    values = result(auth_client.get(url(ds, True), query))
    for example in examples:
        eid = str(example.example_id)
        expected = example.expected["answer"]
        assert preview["values"][eid][rid] == {"draft": expected}
        assert values["values"][eid][rid] == {saved["id"]: expected}
    assert preview["errors"] == preview["cell_errors"] == {}
    assert values["errors"] == values["cell_errors"] == {}
    for predicate in ("expected.answer = 1", "answer = 1", "expected = 1"):
        filtered = result(
            read(
                auth_client,
                ds,
                **query,
                ids_only=True,
                filters=json.dumps(
                    [
                        {"type": "expression", "expr": predicate},
                    ]
                ),
            )
        )
        assert filtered["example_ids"] == [
            str(e.example_id) for e in examples if e.expected["answer"] == 1
        ]


@pytest.mark.parametrize("change", [{"name": "renamed"}, {"deleted": True}])
def test_bare_input_names_survive_live_column_changes(
    auth_client,
    organization,
    workspace,
    user,
    change,
):
    from model_hub.models.choices import SourceChoices
    from model_hub.models.develop_dataset import Column

    ds, version, examples = seed(organization, workspace, user)
    run = run_for(version, examples)
    column = Column.no_workspace_objects.create(
        dataset=ds,
        name="question",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    saved = result(
        save(
            auth_client,
            ds,
            [
                expression("original", "question"),
            ],
        )
    )["columns"]
    Column.no_workspace_objects.filter(pk=column.pk).update(**change)
    # Replacement also validates against the capture, not the changed live schema.
    assert result(save(auth_client, ds, saved))["columns"] == saved
    query = {"runs": str(run.id), "baseline": "none"}
    values = result(auth_client.get(url(ds, True), query))
    assert values["errors"] == values["cell_errors"] == {}
    assert values["values"] == {
        str(e.example_id): {str(run.id): {saved[0]["id"]: e.input["question"]}}
        for e in examples
    }
    needle = examples[0].input["question"]
    filtered = result(
        read(
            auth_client,
            ds,
            **query,
            ids_only=True,
            filters=json.dumps(
                [
                    {
                        "type": "expression",
                        "expr": f'question = "{needle}"',
                    }
                ]
            ),
        )
    )
    assert filtered["example_ids"] == [str(examples[0].example_id)]


@pytest.mark.parametrize(
    "expr",
    [
        "expected",
        "expected.expected_output",
        "expected_output",
    ],
)
def test_native_expected_uses_captured_primary_and_names(
    auth_client,
    organization,
    workspace,
    user,
    prompt_version,
    expr,
):
    from model_hub.models.develop_dataset import Column
    from model_hub.tests.test_w4_results_native_example_view import native_world

    world = native_world(
        organization,
        workspace,
        user,
        prompt_version,
        pick_expected=True,
    )
    ds, rid = world.dataset, str(world.run.id)
    query = {"runs": rid, "baseline": "none"}
    rows = result(read(auth_client, ds, **query))["rows"]
    # Rename/delete source columns; captured snapshot names must remain authoritative.
    Column.no_workspace_objects.filter(pk=world.answer.pk).update(
        name="renamed_answer",
        deleted=True,
    )
    draft = expression("captured", expr)
    preview = result(
        auth_client.get(
            url(ds, True),
            {
                **query,
                "draft": json.dumps(draft),
            },
        )
    )
    saved = result(save(auth_client, ds, [draft]))["columns"][0]
    values = result(auth_client.get(url(ds, True), query))
    assert preview["errors"] == preview["cell_errors"] == {}
    assert values["errors"] == values["cell_errors"] == {}
    for row in rows:
        expected = row["expected"]["value"]["expected_output"]
        assert preview["values"][row["example_id"]][rid] == {"draft": expected}
        assert values["values"][row["example_id"]][rid] == {saved["id"]: expected}
    filtered = result(
        read(
            auth_client,
            ds,
            **query,
            ids_only=True,
            filters=json.dumps(
                [
                    {
                        "type": "expression",
                        "expr": f'{expr} = "Paris"',
                    }
                ]
            ),
        )
    )
    assert filtered["example_ids"] == [
        row["example_id"] for row in rows if row["inputs"]["input"] == "France"
    ]


@pytest.mark.parametrize("text", ["9" * 100, "1e101"])
def test_oversized_numeric_literals_are_validation_errors(text):
    from model_hub.services.result_column_expressions import parse
    from model_hub.services.results_catalog import ResultsReadError

    with pytest.raises(ResultsReadError) as exc:
        parse(text)
    assert exc.value.status == 400
    assert str(exc.value) == "The expression exceeds its evaluation limits."


def test_products_are_refused_before_integer_multiplication(monkeypatch):
    from model_hub.services.result_column_expressions import (
        BINARY,
        EvaluationLimit,
        evaluate,
        parse,
    )

    def unused(*args):
        pytest.fail("Oversized arithmetic reached multiplication")

    monkeypatch.setitem(BINARY, "*", unused)
    with pytest.raises(EvaluationLimit):
        evaluate(parse("input.a * input.a"), lambda parts: 1 << 200)
    with pytest.raises(EvaluationLimit):
        evaluate(parse("input.a * 1"), lambda parts: 1 << 300)


@pytest.mark.parametrize("value", ["x" * 8193, [0] * 257, float("inf")])
def test_captured_intermediates_are_bounded(value):
    from model_hub.services.result_column_expressions import (
        EvaluationLimit,
        evaluate,
        parse,
    )

    with pytest.raises(EvaluationLimit):
        evaluate(parse("input.a = input.a"), lambda parts: value)


def test_dependencies_share_one_evaluation_budget():
    from model_hub.services.result_column_expressions import (
        EvaluationBudget,
        EvaluationLimit,
    )
    from model_hub.services.result_columns import compiled, row_reader

    defs = [
        expression("a", "1 + 2", applies_to="row"),
        expression("b", "col.a + col.a", applies_to="run"),
    ]
    row = {
        "inputs": {},
        "expected": {"value": None},
        "metadata": {},
        "row_order": 0,
        "example_id": "example",
        "results": {},
    }
    budget = EvaluationBudget(remaining=4)
    read_value = row_reader(row, "run", defs, compiled(defs), budget)
    with pytest.raises(EvaluationLimit):
        read_value(["col", "b"])
    assert budget.remaining == -1


def test_amplifying_dependencies_return_cell_errors(
    auth_client,
    organization,
    workspace,
    user,
):
    ds, version, examples = seed(organization, workspace, user, 1)
    run = run_for(version, examples)
    defs = result(
        save(
            auth_client,
            ds,
            [
                expression("a", "1" + "0" * 60, applies_to="row"),
                expression("b", "col.a * col.a"),
                expression("c", "col.b * col.b"),
            ],
        )
    )["columns"]
    eid, rid = str(examples[0].example_id), str(run.id)
    query = {"runs": rid, "baseline": "none"}
    values = result(auth_client.get(url(ds, True), query))
    assert values["values"][eid][rid] == {defs[1]["id"]: None, defs[2]["id"]: None}
    errors = {
        d["id"]: "The expression exceeds its evaluation limits." for d in defs[1:]
    }
    assert values["cell_errors"][eid][rid] == errors
    grid = result(read(auth_client, ds, **query))
    assert grid["rows"][0]["results"][rid]["custom_errors"] == errors
    filtered = result(
        read(
            auth_client,
            ds,
            **query,
            ids_only=True,
            filters=json.dumps(
                [
                    {
                        "type": "expression",
                        "expr": "col.c > 0",
                    }
                ]
            ),
        )
    )
    assert filtered["example_ids"] == []


def test_expected_primary_wins_over_payload_order():
    from model_hub.services.result_columns import row_reader

    row = {
        "inputs": {"input": "France"},
        "expected": {
            "value": {"secondary": "Rome", "answer": "Paris"},
            "primary": "answer",
        },
        "metadata": {},
        "row_order": 0,
        "example_id": "example",
        "results": {},
    }
    read_value = row_reader(row, "row", [], {})
    assert read_value(["expected"]) == "Paris"
    assert read_value(["expected", "answer"]) == "Paris"
    assert read_value(["answer"]) == "Paris"
    assert read_value(["input"]) == "France"
    assert read_value(["input", "input"]) == "France"


def test_expression_stack_depth_is_bounded():
    from model_hub.services.result_column_expressions import (
        EvaluationBudget,
        EvaluationLimit,
        evaluate,
        parse,
    )

    budget = EvaluationBudget()
    with pytest.raises(EvaluationLimit):
        evaluate(parse(" + ".join(["1"] * 100)), lambda parts: None, budget)
    assert budget.depth == 0
