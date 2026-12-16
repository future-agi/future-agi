"""Best-of HTTP contracts over persisted evidence, without executing evaluators."""

import uuid
from unittest.mock import patch

import pytest
from django.urls import reverse

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def evidence(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Stored comparison",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version,
            example_id=uuid.UUID(int=n + 1),
            input={"case": n},
        )
        for n in range(3)
    ]
    metric = create_or_reuse_external_metric(
        dataset=dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name="Quality",
            output_type="numeric",
            source_hash="a" * 64,
            higher_is_better=True,
            pass_threshold=0.5,
        ),
    ).metric
    runs = []
    for values in ([0.9, 0.5, None], [0.1, 0.5, 0.8]):
        run = create_experiment_run(
            run_id=uuid.uuid4(),
            dataset_version=version,
            created_by=user,
            task_kind="external",
            evaluator_metrics=[metric],
            expected_items=[(example.example_id, 1) for example in examples],
        )
        ExperimentRun.no_workspace_objects.filter(pk=run.id).update(status="completed")
        binding = run.evaluator_versions[0]
        for example, value in zip(examples, values, strict=True):
            if value is None:
                continue
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=example.example_id,
                trial_number=1,
                status="completed",
                output={"answer": "stored"},
                score_refs=[
                    {
                        "metric_id": binding["metric_id"],
                        "evaluator_version_id": binding["evaluator_version_id"],
                        "status": "assessed",
                        "value": value,
                    }
                ],
            )
        runs.append(str(run.id))
    return dataset, runs, [str(e.example_id) for e in examples], str(metric.id)


def _url(dataset):
    return reverse(
        "dataset-experiment-runs", kwargs={"dataset_id": dataset.id}
    ).replace("/experiment-runs/", "/best-of/")


def _body(evidence, **extra):
    _, runs, _, metric = evidence
    return {"run_ids": runs, "eval_id": metric, "mode": "max_score", **extra}


def _create(client, evidence, **extra):
    response = client.post(_url(evidence[0]), _body(evidence, **extra), format="json")
    assert response.status_code == 201, response.content
    result = response.json()["result"]
    assert set(result) == {"id", "status"}
    assert str(uuid.UUID(result["id"])) == result["id"]
    assert result["status"] == "completed"
    return result["id"]


def _read(client, dataset, result_id):
    response = client.get(_url(dataset), {"id": result_id})
    assert response.status_code == 200, response.content
    return response.json()["result"]


def test_options_and_result_use_stored_scores_without_evaluator_calls(
    auth_client,
    evidence,
):
    dataset, runs, rows, metric = evidence
    with patch("evaluations.engine.runner.run_eval") as evaluator:
        options = auth_client.get(_url(dataset), {"runs": ",".join(runs)})
        assert options.status_code == 200, options.content
        assert options.json() == {
            "status": True,
            "result": {
                "evals": [
                    {
                        "key": metric,
                        "name": "Quality",
                        "output_type": "score",
                        "judge": False,
                        "judge_model": None,
                    }
                ],
                "rows": 3,
                "outputs": 5,
                "history": [],
            },
        }
        result_id = _create(auth_client, evidence)
        result = _read(auth_client, dataset, result_id)
        evaluator.assert_not_called()
    assert set(result) == {
        "id",
        "dataset_id",
        "run_ids",
        "eval_key",
        "eval_name",
        "output_type",
        "mode",
        "row_ids",
        "status",
        "judge_model",
        "judge_calls",
        "judge_cost_usd",
        "rows",
        "n",
        "skipped",
        "ties",
        "shares",
        "created_at",
    }
    assert result["dataset_id"] == str(dataset.id)
    assert result["run_ids"] == runs
    assert result["eval_key"] == metric
    assert result["eval_name"] == "Quality"
    assert result["output_type"] == "score"
    assert result["mode"] == "max_score"
    assert result["row_ids"] is None
    assert result["status"] == "completed"
    assert result["judge_model"] is None
    assert result["judge_calls"] == 0
    assert result["judge_cost_usd"] == 0
    assert (result["n"], result["ties"], result["skipped"]) == (2, 1, 1)
    assert result["rows"] == [
        {
            "example_id": rows[0],
            "row_order": 1,
            "order": sorted(runs),
            "scores": {runs[0]: 0.9, runs[1]: 0.1},
            "winner": runs[0],
            "tied": [],
            "skipped": False,
        },
        {
            "example_id": rows[1],
            "row_order": 2,
            "order": sorted(runs),
            "scores": {runs[0]: 0.5, runs[1]: 0.5},
            "winner": "tie",
            "tied": sorted(runs),
            "skipped": False,
        },
        {
            "example_id": rows[2],
            "row_order": 3,
            "order": sorted(runs),
            "scores": {runs[1]: 0.8},
            "winner": None,
            "tied": [],
            "skipped": True,
        },
    ]
    first, second = result["shares"]
    assert {k: first[k] for k in ("run_id", "wins", "ties", "share")} == {
        "run_id": runs[0],
        "wins": 1,
        "ties": 1,
        "share": 0.5,
    }
    assert {k: second[k] for k in ("run_id", "wins", "ties", "share")} == {
        "run_id": runs[1],
        "wins": 0,
        "ties": 1,
        "share": 0.0,
    }
    assert [round(first["ci"][k], 12) for k in ("low", "high")] == [
        0.094528654801,
        0.905471345199,
    ]
    assert [round(second["ci"][k], 12) for k in ("low", "high")] == [
        0.0,
        0.65762804711,
    ]
    assert _read(auth_client, dataset, result_id) == result
    from model_hub.models.best_of import DatasetBestOfResult

    stored = DatasetBestOfResult.objects.get(id=result_id)
    assert stored.dataset_id == dataset.id
    assert stored.payload["rows"] == result["rows"]
    ExperimentRunItem.no_workspace_objects.filter(run_id=runs[0]).update(score_refs=[])
    assert _read(auth_client, dataset, result_id) == result
    history = auth_client.get(_url(dataset), {"runs": ",".join(runs)}).json()["result"][
        "history"
    ]
    assert history == [{k: v for k, v in result.items() if k != "rows"}]


@pytest.mark.parametrize("selected", [[], [0], [2]])
def test_selected_rows_and_empty_selection_never_widen(auth_client, evidence, selected):
    dataset, runs, rows, _ = evidence
    row_ids = [rows[index] for index in selected]
    options = auth_client.get(
        _url(dataset), {"runs": ",".join(runs), "row_ids": ",".join(row_ids)}
    )
    assert options.status_code == 200, options.content
    assert options.json()["result"]["rows"] == len(selected)
    result = _read(
        auth_client, dataset, _create(auth_client, evidence, row_ids=row_ids)
    )
    assert result["row_ids"] == row_ids
    assert [row["example_id"] for row in result["rows"]] == row_ids
    if selected != [0]:
        assert result["n"] == 0
        assert [s["ci"] for s in result["shares"]] == [
            {"low": 0.0, "high": 1.0},
            {"low": 0.0, "high": 1.0},
        ]


def test_default_mode_and_run_order_are_deterministic(auth_client, evidence):
    dataset, runs, _, _ = evidence
    body = _body(evidence)
    body.pop("mode")
    response = auth_client.post(_url(dataset), body, format="json")
    assert response.status_code == 201, response.content
    first = _read(auth_client, dataset, response.json()["result"]["id"])
    second = _read(
        auth_client,
        dataset,
        _create(auth_client, evidence, run_ids=list(reversed(runs))),
    )
    assert first["rows"] == second["rows"]
    assert first["mode"] == "max_score"


@pytest.mark.parametrize(
    "extra",
    [
        {"run_ids": []},
        {"run_ids": ["bad"]},
        {"eval_id": "unknown"},
        {"mode": "judge"},
        {"mode": "other"},
        {"row_ids": "all"},
        {"extra": True},
        {"row_ids": ["bad"]},
    ],
)
def test_invalid_requests_do_not_create_results(auth_client, evidence, extra):
    with patch("evaluations.engine.runner.run_eval") as evaluator:
        response = auth_client.post(
            _url(evidence[0]), _body(evidence, **extra), format="json"
        )
        assert response.status_code == 400, response.content
        evaluator.assert_not_called()
    from model_hub.models.best_of import DatasetBestOfResult

    assert DatasetBestOfResult.objects.count() == 0


def test_duplicate_identifiers_and_unknown_query_fields_are_refused(
    auth_client,
    evidence,
):
    dataset, runs, rows, _ = evidence
    for extra in (
        {"run_ids": [runs[0], runs[0]]},
        {"row_ids": [rows[0], rows[0]]},
    ):
        response = auth_client.post(
            _url(dataset), _body(evidence, **extra), format="json"
        )
        assert response.status_code == 400, response.content
    for query in (
        {},
        {"runs": ",".join(runs), "extra": "x"},
        {"runs": runs[0]},
        {"runs": ",".join(runs), "id": str(uuid.uuid4())},
        {"id": "bad"},
    ):
        assert auth_client.get(_url(dataset), query).status_code == 400


@pytest.mark.parametrize("hidden_by", ["organization", "workspace", "deleted"])
def test_dataset_scope_hides_options_results_and_writes(
    auth_client,
    evidence,
    organization,
    user,
    hidden_by,
):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    dataset, runs, _, _ = evidence
    result_id = _create(auth_client, evidence)
    if hidden_by == "organization":
        fields = {"organization": Organization.objects.create(name="Other scope")}
    elif hidden_by == "workspace":
        fields = {
            "workspace": Workspace.no_workspace_objects.create(
                name="Other scope",
                organization=organization,
                created_by=user,
                is_default=False,
            )
        }
    else:
        fields = {"deleted": True}
    Dataset.no_workspace_objects.filter(pk=dataset.id).update(**fields)
    assert auth_client.get(_url(dataset), {"runs": ",".join(runs)}).status_code == 404
    assert auth_client.get(_url(dataset), {"id": result_id}).status_code == 404
    assert (
        auth_client.post(_url(dataset), _body(evidence), format="json").status_code
        == 404
    )


def test_hidden_runs_rows_and_results_are_not_disclosed(auth_client, evidence):
    dataset, runs, _, _ = evidence
    missing = str(uuid.uuid4())
    assert auth_client.get(_url(dataset), {"id": missing}).status_code == 404
    for extra in ({"run_ids": [runs[0], missing]}, {"row_ids": [missing]}):
        response = auth_client.post(
            _url(dataset), _body(evidence, **extra), format="json"
        )
        assert response.status_code == 404, response.content
    result_id = _create(auth_client, evidence)
    ExperimentRun.no_workspace_objects.filter(id=runs[1]).update(deleted=True)
    assert auth_client.get(_url(dataset), {"id": result_id}).status_code == 404


def test_viewers_can_read_but_cannot_persist(auth_client, evidence, user, monkeypatch):
    dataset, runs, _, _ = evidence
    result_id = _create(auth_client, evidence)
    monkeypatch.setattr(type(user), "can_write_to_workspace", lambda *args: False)
    assert auth_client.get(_url(dataset), {"runs": ",".join(runs)}).status_code == 200
    assert _read(auth_client, dataset, result_id)["id"] == result_id
    response = auth_client.post(_url(dataset), _body(evidence), format="json")
    assert response.status_code == 403, response.content
    from model_hub.models.best_of import DatasetBestOfResult

    assert DatasetBestOfResult.objects.count() == 1


@pytest.mark.parametrize(
    "scores,output_type,winner",
    [
        ({"a": 0.50000001, "b": 0.50000002}, "score", "tie"),
        ({"a": 0.6, "b": 0.9}, "pass_fail", "tie"),
        ({"a": 0.49, "b": 0.5}, "pass_fail", "b"),
        ({"a": -0.3, "b": -0.2}, "score", "b"),
        ({"a": 1e308, "b": 1e308}, "score", "tie"),
    ],
)
def test_tie_granularity_is_stable(scores, output_type, winner):
    from model_hub.services.best_of import decide_row

    assert decide_row(["b", "a"], scores, output_type) == {
        "winner": winner,
        "tied": ["a", "b"] if winner == "tie" else [],
        "skipped": False,
    }


def test_result_ids_are_bound_to_their_dataset(auth_client, evidence, user):
    dataset, _, _, _ = evidence
    result_id = _create(auth_client, evidence)
    other = Dataset.no_workspace_objects.create(
        name="Another dataset",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    response = auth_client.get(_url(other), {"id": result_id})
    assert response.status_code == 404, response.content
    assert response.json()["result"] == "Best-of result not found"


def test_a_run_moved_to_another_tenant_is_hidden_everywhere(
    auth_client,
    evidence,
):
    from accounts.models.organization import Organization

    dataset, runs, _, _ = evidence
    result_id = _create(auth_client, evidence)
    foreign = Organization.objects.create(name="Another tenant")
    run = ExperimentRun.no_workspace_objects.get(id=runs[1])
    DatasetVersion.no_workspace_objects.filter(id=run.dataset_version_id).update(
        organization=foreign
    )
    assert auth_client.get(_url(dataset), {"runs": ",".join(runs)}).status_code == 404
    assert auth_client.get(_url(dataset), {"id": result_id}).status_code == 404
    assert (
        auth_client.post(_url(dataset), _body(evidence), format="json").status_code
        == 404
    )


def test_invalid_stored_values_are_missing_not_zero(auth_client, evidence):
    dataset, runs, rows, _ = evidence
    item = ExperimentRunItem.no_workspace_objects.get(
        run_id=runs[0], example_id=rows[0]
    )
    refs = item.score_refs
    refs[0]["value"] = "not numeric"
    ExperimentRunItem.no_workspace_objects.filter(id=item.id).update(score_refs=refs)
    result = _read(auth_client, dataset, _create(auth_client, evidence))
    assert result["rows"][0] == {
        "example_id": rows[0],
        "row_order": 1,
        "order": sorted(runs),
        "scores": {runs[1]: 0.1},
        "winner": None,
        "tied": [],
        "skipped": True,
    }
    assert (result["n"], result["skipped"], result["ties"]) == (1, 2, 1)


def test_too_many_runs_and_explicit_judging_are_refused(auth_client, evidence):
    dataset, _, _, _ = evidence
    response = auth_client.post(
        _url(dataset),
        _body(evidence, run_ids=[str(uuid.uuid4()) for _ in range(9)]),
        format="json",
    )
    assert response.status_code == 400, response.content
    with patch("evaluations.engine.runner.run_eval") as evaluator:
        response = auth_client.post(
            _url(dataset), _body(evidence, mode="judge"), format="json"
        )
        assert response.status_code == 400, response.content
        assert "Only stored-score mode (max_score) is supported." in str(
            response.json()
        )
        evaluator.assert_not_called()


@pytest.mark.parametrize("unrelated", ["rows", "runs", "empty", "missing_row"])
def test_matching_history_is_filtered_before_the_window(
    auth_client,
    evidence,
    unrelated,
):
    from model_hub.models.best_of import DatasetBestOfResult

    dataset, runs, rows, _ = evidence
    result_id = _create(auth_client, evidence)
    result = _read(auth_client, dataset, result_id)
    record = DatasetBestOfResult.objects.get(id=result_id)
    summary = dict(record.summary)
    payload = dict(record.payload)
    if unrelated == "runs":
        summary["run_ids"] = [runs[0], str(uuid.uuid4())]
    elif unrelated == "empty":
        summary["row_ids"] = []
        payload["rows"] = []
    else:
        if unrelated == "rows":
            summary["row_ids"] = [rows[1]]
        payload["rows"] = [result["rows"][1]]
    payload.update(summary)
    DatasetBestOfResult.objects.bulk_create(
        [
            DatasetBestOfResult(dataset=dataset, summary=summary, payload=payload)
            for _ in range(55)
        ]
    )
    response = auth_client.get(
        _url(dataset),
        {
            "runs": ",".join(reversed(runs)),
            "example_id": rows[0],
        },
    )
    assert response.status_code == 200, response.content
    assert response.json()["result"]["history"] == [
        {key: value for key, value in result.items() if key != "rows"}
    ]
    assert _read(auth_client, dataset, result_id) == result


def test_persisted_result_is_readable_after_it_leaves_history(auth_client, evidence):
    from model_hub.models.best_of import DatasetBestOfResult

    dataset, runs, _, _ = evidence
    result_id = _create(auth_client, evidence)
    result = _read(auth_client, dataset, result_id)
    record = DatasetBestOfResult.objects.get(id=result_id)
    newer = DatasetBestOfResult.objects.bulk_create(
        [
            DatasetBestOfResult(
                dataset=dataset,
                summary=record.summary,
                payload=record.payload,
            )
            for _ in range(55)
        ]
    )
    response = auth_client.get(_url(dataset), {"runs": ",".join(runs)})
    assert response.status_code == 200, response.content
    history = response.json()["result"]["history"]
    assert len(history) == 50
    assert result_id not in [entry["id"] for entry in history]
    assert history[0]["id"] == str(newer[-1].id)
    assert _read(auth_client, dataset, result_id) == result


def test_history_example_filter_is_strict(auth_client, evidence):
    dataset, runs, rows, _ = evidence
    result_id = _create(auth_client, evidence)
    for query in (
        {"runs": ",".join(runs), "example_id": "bad"},
        {"id": result_id, "example_id": rows[0]},
        {"example_id": rows[0]},
    ):
        response = auth_client.get(_url(dataset), query)
        assert response.status_code == 400, response.content
