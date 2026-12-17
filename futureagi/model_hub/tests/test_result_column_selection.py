"""Requested-column work, candidate predicates and case-insensitive text."""

import json
from types import SimpleNamespace

import pytest

from model_hub.tests.test_result_column_regressions import expression
from model_hub.tests.test_result_columns import save, url
from model_hub.tests.test_results_launch_reads import (
    read,
    record,
    result,
    run_for,
    seed,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def test_large_comparison_sorts_and_previews_one_requested_column(
    auth_client,
    organization,
    workspace,
    user,
):
    ds, version, examples = seed(organization, workspace, user, 10000)
    baseline = run_for(version, examples)
    candidate = run_for(version, examples, ordinal=2)
    defs = result(
        save(auth_client, ds, [expression(f"retained_{i}", "1") for i in range(11)])
    )["columns"]
    query = {"runs": f"{baseline.id},{candidate.id}", "baseline": "none"}
    cid = defs[0]["id"]
    sort = f"custom:{cid}:{candidate.id}:desc"
    ordered = result(
        read(
            auth_client,
            ds,
            **query,
            sort=sort,
            ids_only=True,
            page_size=1000,
        )
    )
    assert ordered["total"] == 10000
    assert ordered["example_ids"] == [str(e.example_id) for e in examples[:1000]]
    selected = result(
        auth_client.get(
            url(ds, True),
            {
                **query,
                "columns": cid,
                "sort": sort,
            },
        )
    )
    assert selected["columns"] == [defs[0]]
    assert selected["values"] == {
        str(e.example_id): {str(r.id): {cid: 1} for r in (baseline, candidate)}
        for e in examples
    }
    preview = result(
        auth_client.get(
            url(ds, True),
            {
                **query,
                "sort": sort,
                "draft": json.dumps(expression("preview", "2")),
            },
        )
    )
    assert preview["example_ids"] == [str(e.example_id) for e in examples]
    assert preview["row_orders"] == {
        str(e.example_id): i for i, e in enumerate(examples)
    }
    assert preview["values"] == {
        str(e.example_id): {str(r.id): {"draft": 2} for r in (baseline, candidate)}
        for e in examples
    }
    assert preview["errors"] == preview["cell_errors"] == {}
    assert result(auth_client.get(url(ds))) == {"columns": defs}


def test_work_counts_only_reachable_columns_at_their_evaluation_scope():
    from model_hub.services.result_columns import compiled, evaluation_cells

    defs = [
        expression("shared", "1", applies_to="row"),
        expression("left", "col.shared + 1", applies_to="run"),
        expression("right", "col.shared + col.left", applies_to="run"),
        expression("unused", "1", applies_to="run"),
    ]
    trees = compiled(defs)
    assert evaluation_cells(defs, trees, [defs[0]], ["a", "b"]) == 1
    assert evaluation_cells(defs, trees, [defs[1]], ["a", "b"]) == 3
    assert evaluation_cells(defs, trees, [defs[2]], ["a", "b"]) == 5
    assert evaluation_cells(defs, trees, defs[:3], ["a", "b"]) == 5


def test_row_dependency_is_evaluated_once_across_selected_runs(monkeypatch):
    from model_hub.services import result_columns

    defs = [
        expression("shared", "1 + 1", applies_to="row", id="shared"),
        expression("derived", "col.shared + 1", applies_to="run", id="derived"),
    ]
    row = {
        "inputs": {},
        "expected": {"value": None},
        "metadata": {},
        "row_order": 0,
        "example_id": "example",
        "results": {},
    }
    selection = SimpleNamespace(
        rows=[row],
        runs=[SimpleNamespace(id="a"), SimpleNamespace(id="b")],
    )
    evaluated = []
    original = result_columns.evaluate

    def capture(tree, read_value, budget=None):
        evaluated.append(tree)
        return original(tree, read_value, budget)

    monkeypatch.setattr(result_columns, "evaluate", capture)
    values = result_columns.column_values(selection, defs, {"derived"})
    assert values["values"] == {
        "example": {"a": {"derived": 3}, "b": {"derived": 3}},
    }
    assert evaluated.count(result_columns.compiled(defs)["shared"]) == 1


def test_requested_dependencies_still_obey_the_work_limit(monkeypatch):
    from model_hub.services import result_columns
    from model_hub.services.results_catalog import ResultsReadError

    defs = [
        expression(f"dep_{i}", "1", applies_to="run", id=f"dep_{i}") for i in range(11)
    ]
    defs.append(
        expression(
            "requested",
            " + ".join(f"col.dep_{i}" for i in range(11)),
            applies_to="run",
            id="requested",
        )
    )
    selection = SimpleNamespace(
        rows=[{}] * 10000,
        _column_names=set(),
        runs=[SimpleNamespace(id="a"), SimpleNamespace(id="b")],
    )

    def unused(*args, **kwargs):
        pytest.fail("Over-limit dependencies reached cell evaluation")

    monkeypatch.setattr(result_columns, "row_reader", unused)
    with pytest.raises(ResultsReadError) as exc:
        result_columns.column_values(selection, defs, {"requested"})
    assert exc.value.status == 503
    assert str(exc.value) == "Custom column evaluation exceeds 200000 cells."


def test_invalid_draft_projection_has_its_own_cell_limit():
    from model_hub.services.result_columns import column_values
    from model_hub.services.results_catalog import ResultsReadError

    draft = expression("preview", "unknown_field", applies_to="run", id="draft")
    selection = SimpleNamespace(
        rows=[{}] * 100001,
        _column_names=set(),
        runs=[SimpleNamespace(id="a"), SimpleNamespace(id="b")],
    )
    with pytest.raises(ResultsReadError) as exc:
        column_values(selection, [draft], {"draft"})
    assert exc.value.status == 503
    assert str(exc.value) == "Custom column projection exceeds 200000 cells."


def test_unqualified_predicates_use_candidates_and_preserve_row_scope(
    auth_client,
    organization,
    workspace,
    user,
):
    ds, version, examples = seed(organization, workspace, user)
    baseline = run_for(version, examples)
    candidate = run_for(version, examples, ordinal=2)
    for example, base, cand in zip(examples, [200, 1, 1], [1, 200, 1], strict=True):
        record(baseline, example, latency_ms=base)
        record(candidate, example, latency_ms=cand)
    defs = result(
        save(
            auth_client,
            ds,
            [
                expression("elapsed", "latency_ms"),
                expression("position", "row", applies_to="row"),
            ],
        )
    )["columns"]
    assert len(defs) == 2
    query = {"runs": f"{baseline.id},{candidate.id}", "baseline": str(baseline.id)}
    for predicate, indices in [
        ("latency_ms > 100", [1]),
        ("col.elapsed > 100", [1]),
        ("not (latency_ms > 100)", [0, 2]),
        ("row = 0", [0]),
        ("col.position = 0", [0]),
        ("row = 0 or latency_ms > 100", [0, 1]),
        ("row = 0 and latency_ms > 100", []),
    ]:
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
                            "expr": predicate,
                        }
                    ]
                ),
            )
        )
        assert filtered["example_ids"] == [str(examples[i].example_id) for i in indices]
    for runs, base, indices in [
        (str(baseline.id), str(baseline.id), [0]),
        (query["runs"], "none", [0, 1]),
        (f"{candidate.id},{baseline.id}", str(baseline.id), [1]),
    ]:
        filtered = result(
            read(
                auth_client,
                ds,
                runs=runs,
                baseline=base,
                ids_only=True,
                filters=json.dumps(
                    [{"type": "expression", "expr": "latency_ms > 100"}]
                ),
            )
        )
        assert filtered["example_ids"] == [str(examples[i].example_id) for i in indices]


@pytest.mark.parametrize(
    "predicate",
    [
        'question contains "eL"',
        'question startswith "he"',
    ],
)
def test_mixed_case_text_preview_saved_values_and_filtered_ids(
    auth_client,
    organization,
    workspace,
    user,
    predicate,
):
    from model_hub.models.dataset_versions import DatasetVersionItem

    ds, version, examples = seed(organization, workspace, user)
    for example, text in zip(examples, ["HELLO", "hElP", "quiet"], strict=True):
        DatasetVersionItem.no_workspace_objects.filter(pk=example.pk).update(
            input={"question": text},
        )
    run = run_for(version, examples)
    query = {"runs": str(run.id), "baseline": "none"}
    draft = expression("matches_text", predicate, applies_to="row")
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
    assert saved["type"] == "boolean"
    values = result(auth_client.get(url(ds, True), query))
    assert preview["values"] == {
        str(e.example_id): {"row": {"draft": i < 2}} for i, e in enumerate(examples)
    }
    assert values["values"] == {
        str(e.example_id): {"row": {saved["id"]: i < 2}} for i, e in enumerate(examples)
    }
    assert preview["errors"] == preview["cell_errors"] == {}
    assert values["errors"] == values["cell_errors"] == {}
    for text in (predicate, "col.matches_text = true"):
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
                            "expr": text,
                        }
                    ]
                ),
            )
        )
        assert filtered["example_ids"] == [str(e.example_id) for e in examples[:2]]


@pytest.mark.parametrize(
    "text,expected",
    [
        ('"HELLO" contains "el"', True),
        ('"Hello" startswith "hE"', True),
        ('"HELLO" contains "quiet"', False),
        ('"HELLO" startswith "ell"', False),
        ('"HELLO" = "hello"', False),
        ('input.tags contains "green"', True),
        ('input.tags contains "ree"', False),
    ],
)
def test_text_predicates_ignore_case_but_equality_stays_exact(text, expected):
    from model_hub.services.result_column_expressions import evaluate, parse

    assert evaluate(parse(text), lambda parts: ["RED", "Green"]) is expected
