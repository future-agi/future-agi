"""HTTP contracts over persisted runs; the endpoint is absent at the base."""

import json
import uuid
from pathlib import Path

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)
from tfc.constants.levels import Level

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
CONFORMANCE = json.loads(
    (
        Path(__file__).resolve().parents[3] / "frontend/src/sections/common/"
        "DerivedMetrics/__tests__/derived-metric-conformance.json"
    ).read_text()
)


@pytest.fixture
def evidence(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Derived metrics",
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
            input={"case": index},
        )
        for index in range(3)
    ]
    metrics = [
        create_or_reuse_external_metric(
            dataset=dataset,
            user=user,
            definition=ExternalMetricDefinition(
                name=name,
                output_type=kind,
                source_hash=digest * 64,
                pass_threshold=0.5,
            ),
        ).metric
        for name, kind, digest in [
            ("Quality", "numeric", "a"),
            ("Correctness", "pass_fail", "b"),
        ]
    ]
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        evaluator_metrics=metrics,
        expected_items=[(e.example_id, trial) for e in examples for trial in (1, 2)],
    )
    pins = {p["metric_id"]: p for p in run.evaluator_versions}
    # The first row has two tries, the second one, the third none. Row
    # means: quality (0.5, 0.0); passing rows (True, False), not 1/3 tries.
    for example, trial, value, latency in [
        (examples[0], 1, 0.0, 100),
        (examples[0], 2, 1.0, 300),
        (examples[1], 1, 0.0, 400),
    ]:
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=trial,
            status="completed",
            latency_ms=latency,
            cost=0.02,
            token_usage={"total_tokens": 10},
            score_refs=[
                {
                    "metric_id": str(metric.id),
                    "evaluator_version_id": pins[str(metric.id)][
                        "evaluator_version_id"
                    ],
                    "status": "assessed",
                    "value": value,
                }
                for metric in metrics
            ],
        )
    return dataset, run, examples


def url(dataset):
    return f"/model-hub/datasets/{dataset.id}/derived-metrics/"


def definition(**changes):
    return {
        "id": "metric-one",
        "name": "overall",
        "formula": "quality",
        "format": "number",
        "higher_is_better": True,
        **changes,
    }


def save(client, dataset, metrics):
    return client.put(url(dataset), {"metrics": metrics}, format="json")


def result(response):
    assert response.status_code == 200, response.content
    assert response.json()["status"] is True
    return response.json()["result"]


def test_empty_read_replace_readback_and_clear(auth_client, evidence):
    dataset, _, _ = evidence
    assert result(auth_client.get(url(dataset))) == {"metrics": []}
    initial = definition()
    assert result(save(auth_client, dataset, [initial])) == {"metrics": [initial]}
    assert result(auth_client.get(url(dataset))) == {"metrics": [initial]}
    updated = definition(formula="quality * 2", higher_is_better=False)
    assert result(save(auth_client, dataset, [updated])) == {"metrics": [updated]}
    assert result(auth_client.get(url(dataset))) == {"metrics": [updated]}
    assert result(save(auth_client, dataset, [])) == {"metrics": []}
    assert result(auth_client.get(url(dataset))) == {"metrics": []}


def test_generated_identifier_and_default_direction_persist(auth_client, evidence):
    dataset, _, _ = evidence
    draft = {"name": "coverage", "formula": "rows", "format": "number"}
    saved = result(save(auth_client, dataset, [draft]))["metrics"][0]
    assert str(uuid.UUID(saved["id"])) == saved["id"]
    assert saved == {**draft, "id": saved["id"], "higher_is_better": True}
    assert result(auth_client.get(url(dataset))) == {"metrics": [saved]}


def test_exact_row_aggregates_preview_and_saved_values(auth_client, evidence):
    dataset, run, _ = evidence
    formula = "quality + correctness + quality.n + rows"
    draft = {"id": "draft", "name": "draft", "formula": formula, "format": "number"}
    value = {
        "value": 5.75,
        "parts": {
            "quality": 0.25,
            "correctness": 0.5,
            "quality.n": 2,
            "rows": 3,
        },
    }
    response = auth_client.get(url(dataset), {"runs": str(run.id), "formula": formula})
    assert result(response) == {
        "metrics": [draft],
        "values": {str(run.id): {"draft": value}},
        "errors": {},
    }
    metric = definition(formula=formula)
    result(save(auth_client, dataset, [metric]))
    assert result(auth_client.get(url(dataset), {"runs": str(run.id)})) == {
        "metrics": [metric],
        "values": {str(run.id): {"metric-one": value}},
        "errors": {},
    }


@pytest.mark.parametrize(
    "formula,expected,parts",
    [
        (
            "round(max(quality, correctness) * 100)",
            50.0,
            {"quality": 0.25, "correctness": 0.5},
        ),
        ("abs(quality - correctness)", 0.25, {"quality": 0.25, "correctness": 0.5}),
        ("round(-1.5)", -1.0, {}),
        ("round(1.255, 2)", 1.25, {}),
        ("quality / 0", None, {"quality": 0.25}),
        ("min(quality / 0, 2)", 2.0, {"quality": 0.25}),
        ("1e308 * 10", None, {}),
        ("`Quality`.n", 2.0, {"quality.n": 2}),
        (
            "latency_p50 + latency_p90",
            600.0,
            {"latency_p50": 200.0, "latency_p90": 400.0},
        ),
        ("tokens", 10.0, {"tokens": 10.0}),
        ("cost_usd", 0.02, {"cost_usd": 0.02}),
    ],
)
def test_numeric_expression_contract(auth_client, evidence, formula, expected, parts):
    dataset, run, _ = evidence
    data = result(
        auth_client.get(
            url(dataset),
            {
                "runs": str(run.id),
                "formula": formula,
            },
        )
    )
    assert data["errors"] == {}
    assert data["values"] == {
        str(run.id): {
            "draft": {
                "value": expected,
                "parts": parts,
            }
        }
    }


def test_missing_scores_and_operations_remain_null(auth_client, evidence):
    dataset, run, _ = evidence
    ExperimentRunItem.no_workspace_objects.filter(run=run).delete()
    data = result(
        auth_client.get(
            url(dataset),
            {
                "runs": str(run.id),
                "formula": "quality + latency_p90",
            },
        )
    )
    assert data["values"] == {
        str(run.id): {
            "draft": {
                "value": None,
                "parts": {"quality": None, "latency_p90": None},
            }
        }
    }
    data = result(
        auth_client.get(
            url(dataset),
            {
                "runs": str(run.id),
                "formula": "max(quality, 2)",
            },
        )
    )
    assert data["values"][str(run.id)]["draft"] == {
        "value": 2.0,
        "parts": {"quality": None},
    }


def test_failed_and_unassessed_trials_are_not_scores(auth_client, evidence):
    dataset, run, examples = evidence
    ExperimentRunItem.no_workspace_objects.filter(
        run=run,
        example_id=examples[0].example_id,
        trial_number=2,
    ).update(status="failed", error={"message": "task failed"})
    data = result(
        auth_client.get(
            url(dataset),
            {
                "runs": str(run.id),
                "formula": "quality + errors + error_rate",
            },
        )
    )
    assert data["values"][str(run.id)]["draft"] == {
        "value": 0.0,
        "parts": {"quality": 0.0, "errors": 0, "error_rate": 0.0},
    }


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"metrics": {}},
        {"metrics": [], "unexpected": True},
        {"metrics": [definition(extra=True)]},
        {"metrics": [definition(name="Bad Name")]},
        {"metrics": [definition(name="quality")]},
        {"metrics": [definition(formula="")]},
        {"metrics": [definition(formula="unrecognized")]},
        {"metrics": [definition(format="invalid")]},
        {"metrics": [definition(), definition(id="two")]},
        {"metrics": [definition(), definition(name="another")]},
        {"metrics": [definition(formula="__import__('os')")]},
        {"metrics": [definition(formula="quality ** 99999")]},
        {"metrics": [definition(formula="1" * 2001)]},
        {"metrics": [definition()] * 51},
    ],
)
def test_invalid_replacement_preserves_prior_list(auth_client, evidence, body):
    dataset, _, _ = evidence
    original = definition()
    result(save(auth_client, dataset, [original]))
    response = auth_client.put(url(dataset), body, format="json")
    assert response.status_code == 400, response.content
    assert result(auth_client.get(url(dataset))) == {"metrics": [original]}


def test_unknown_draft_is_a_preview_error_without_writes(auth_client, evidence):
    dataset, run, _ = evidence
    data = result(
        auth_client.get(
            url(dataset),
            {
                "runs": str(run.id),
                "formula": "unrecognized",
            },
        )
    )
    assert data["errors"] == {"draft": "Unknown field “unrecognized”."}
    assert data["values"] == {str(run.id): {}}
    assert result(auth_client.get(url(dataset))) == {"metrics": []}


@pytest.mark.parametrize(
    "query",
    [
        {"runs": "invalid"},
        {"unknown": "value"},
        {"runs": ",".join(str(uuid.uuid4()) for _ in range(51))},
    ],
)
def test_query_validation(auth_client, evidence, query):
    assert auth_client.get(url(evidence[0]), query).status_code == 400


@pytest.mark.parametrize("scope", ["organization", "workspace", "deleted"])
def test_inaccessible_dataset_is_not_found(auth_client, evidence, scope, user):
    dataset, _, _ = evidence
    if scope == "organization":
        other = type(dataset.organization).objects.create(name="Other tenant")
        Dataset.no_workspace_objects.filter(pk=dataset.pk).update(organization=other)
    elif scope == "workspace":
        other = Workspace.objects.create(
            name="Other workspace",
            organization=dataset.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        Dataset.no_workspace_objects.filter(pk=dataset.pk).update(workspace=other)
    else:
        Dataset.no_workspace_objects.filter(pk=dataset.pk).update(deleted=True)
    for response in (auth_client.get(url(dataset)), save(auth_client, dataset, [])):
        assert response.status_code == 404, response.content
        assert response.json()["result"] == "Dataset not found"


@pytest.mark.parametrize("damage", ["foreign", "deleted", "version_deleted"])
def test_inaccessible_run_refuses_whole_response(auth_client, evidence, damage, user):
    dataset, run, _ = evidence
    if damage == "foreign":
        foreign = type(dataset.organization).objects.create(name="Other tenant")
        other = Dataset.no_workspace_objects.create(
            name="Foreign",
            organization=foreign,
            user=user,
            column_order=[],
            column_config={},
        )
        version = DatasetVersion.no_workspace_objects.create(dataset=other)
        hidden = ExperimentRun.no_workspace_objects.create(dataset_version=version)
        ids = f"{run.id},{hidden.id}"
    else:
        target = run if damage == "deleted" else run.dataset_version
        target.deleted = True
        target.save(update_fields=["deleted"])
        ids = str(run.id)
    response = auth_client.get(url(dataset), {"runs": ids, "formula": "rows"})
    assert response.status_code == 404, response.content
    assert "values" not in response.json()


def test_viewer_can_read_but_cannot_replace(auth_client, evidence, user, workspace):
    dataset, _, _ = evidence
    initial = definition()
    result(save(auth_client, dataset, [initial]))
    user.organization_role = "Member"
    user.save(update_fields=["organization_role"])
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        role="Member",
        level=Level.MEMBER,
    )
    WorkspaceMembership.no_workspace_objects.filter(user=user).update(
        role="workspace_viewer",
        level=Level.WORKSPACE_VIEWER,
    )
    assert user.can_write_to_workspace(workspace) is False
    assert result(auth_client.get(url(dataset))) == {"metrics": [initial]}
    response = save(auth_client, dataset, [])
    assert response.status_code == 403, response.content
    assert result(auth_client.get(url(dataset))) == {"metrics": [initial]}


def test_read_is_not_a_storage_write(auth_client, evidence):
    result(auth_client.get(url(evidence[0])))
    from model_hub.models.derived_metrics import DatasetDerivedMetrics

    dataset, run, _ = evidence
    assert DatasetDerivedMetrics.objects.filter(dataset=dataset).count() == 0
    result(auth_client.get(url(dataset), {"runs": str(run.id), "formula": "rows"}))
    assert DatasetDerivedMetrics.objects.filter(dataset=dataset).count() == 0


def test_work_limit_returns_unavailable_not_partial(auth_client, evidence, monkeypatch):
    result(auth_client.get(url(evidence[0])))
    from model_hub.services import derived_metrics

    dataset, run, _ = evidence
    monkeypatch.setattr(derived_metrics, "MAX_ITEMS", 2)
    response = auth_client.get(url(dataset), {"runs": str(run.id), "formula": "rows"})
    assert response.status_code == 503, response.content


def test_unplanned_evidence_is_not_silently_counted(auth_client, evidence):
    dataset, run, _ = evidence
    ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=uuid.uuid4(),
        trial_number=1,
        status="completed",
    )
    response = auth_client.get(url(dataset), {"runs": str(run.id), "formula": "rows"})
    assert response.status_code == 409, response.content


def test_blank_preview_keeps_the_response_contract(auth_client, evidence):
    dataset, run, _ = evidence
    response = auth_client.get(url(dataset), {"runs": str(run.id), "formula": ""})
    data = result(response)
    from model_hub.serializers.derived_metrics import DerivedMetricsResponseSerializer

    contract = DerivedMetricsResponseSerializer(data=response.json())
    assert contract.is_valid(), contract.errors
    assert data == {
        "metrics": [
            {
                "id": "draft",
                "name": "draft",
                "formula": "",
                "format": "number",
            }
        ],
        "values": {str(run.id): {}},
        "errors": {"draft": "Write a formula."},
    }


def test_mismatched_evaluator_evidence_is_refused(auth_client, evidence):
    dataset, run, _ = evidence
    item = ExperimentRunItem.no_workspace_objects.filter(run=run).first()
    refs = item.score_refs
    refs[0]["evaluator_version_id"] = str(uuid.uuid4())
    item.score_refs = refs
    item.save(update_fields=["score_refs"])
    response = auth_client.get(
        url(dataset),
        {
            "runs": str(run.id),
            "formula": "quality",
        },
    )
    assert response.status_code == 409, response.content
    assert response.json()["result"] == (
        "Score evidence does not match the pinned evaluator"
    )


def test_duplicate_runs_are_refused(auth_client, evidence):
    dataset, run, _ = evidence
    response = auth_client.get(url(dataset), {"runs": f"{run.id},{run.id}"})
    assert response.status_code == 400, response.content


def test_metric_ids_are_dataset_local(auth_client, evidence, user):
    dataset, _, _ = evidence
    other = Dataset.no_workspace_objects.create(
        name="Another dataset",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    first, second = definition(), definition(formula="rows")
    result(save(auth_client, dataset, [first]))
    result(save(auth_client, other, [second]))
    assert result(auth_client.get(url(dataset))) == {"metrics": [first]}
    assert result(auth_client.get(url(other))) == {"metrics": [second]}


@pytest.mark.parametrize("case", CONFORMANCE["cases"], ids=lambda c: c["formula"])
def test_shared_editor_cases_preview_save_and_readback(auth_client, evidence, case):
    dataset, run, _ = evidence
    formula = case["formula"]
    expected = {"value": case["value"], "parts": case["parts"]}
    preview = result(
        auth_client.get(
            url(dataset),
            {
                "runs": str(run.id),
                "formula": formula,
            },
        )
    )
    assert preview == {
        "metrics": [
            {"id": "draft", "name": "draft", "formula": formula, "format": "number"}
        ],
        "values": {str(run.id): {"draft": expected}},
        "errors": {},
    }
    metric = definition(formula=formula)
    assert result(save(auth_client, dataset, [metric])) == {"metrics": [metric]}
    assert result(auth_client.get(url(dataset), {"runs": str(run.id)})) == {
        "metrics": [metric],
        "values": {str(run.id): {"metric-one": expected}},
        "errors": {},
    }


@pytest.mark.parametrize("formula", CONFORMANCE["invalid"])
def test_shared_editor_refusals_do_not_replace(auth_client, evidence, formula):
    dataset, run, _ = evidence
    original = definition()
    result(save(auth_client, dataset, [original]))
    preview = result(
        auth_client.get(
            url(dataset),
            {
                "runs": str(run.id),
                "formula": formula,
            },
        )
    )
    assert set(preview["errors"]) == {"draft"}
    assert isinstance(preview["errors"]["draft"], str)
    assert preview["values"] == {str(run.id): {}}
    assert save(auth_client, dataset, [definition(formula=formula)]).status_code == 400
    assert result(auth_client.get(url(dataset))) == {"metrics": [original]}


@pytest.mark.parametrize(
    "latencies,p50,p90",
    [
        ([100, 200], 100, 200),
        ([300, 100, 200], 200, 300),
        ([250], 250, 250),
        ([], None, None),
    ],
)
def test_nearest_rank_percentiles(auth_client, evidence, latencies, p50, p90):
    dataset, run, examples = evidence
    ExperimentRunItem.no_workspace_objects.filter(run=run).delete()
    # Parameter sets intentionally populate zero to three of the examples.
    for example, latency in zip(examples, latencies, strict=False):
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=1,
            status="completed",
            latency_ms=latency,
        )
    for field, expected in (("latency_p50", p50), ("latency_p90", p90)):
        data = result(
            auth_client.get(
                url(dataset),
                {
                    "runs": str(run.id),
                    "formula": field,
                },
            )
        )
        assert data["values"] == {
            str(run.id): {
                "draft": {
                    "value": expected,
                    "parts": {field: expected},
                }
            }
        }


def test_only_successful_measurements_contribute(auth_client, evidence):
    dataset, run, examples = evidence
    ExperimentRunItem.no_workspace_objects.filter(run=run).delete()
    for row, trial, status, error, latency, amount, tokens in [
        (0, 1, "completed", None, 100, 0.01, 10),
        (0, 2, "failed", {"message": "failed"}, 9000, 0.9, 900),
        (1, 1, "running", None, 8000, 0.8, 800),
        (1, 2, "skipped", None, 7000, 0.7, 700),
        (2, 1, "completed", None, 300, 0.03, 30),
        (2, 2, "completed", {}, 6000, 0.6, 600),
    ]:
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=examples[row].example_id,
            trial_number=trial,
            status=status,
            error=error,
            latency_ms=latency,
            cost=amount,
            token_usage={"total_tokens": tokens},
        )
    for field, expected in [
        ("cost_usd", 0.02),
        ("tokens", 20),
        ("latency_p50", 100),
        ("latency_p90", 300),
    ]:
        data = result(
            auth_client.get(
                url(dataset),
                {
                    "runs": str(run.id),
                    "formula": field,
                },
            )
        )
        assert data["values"][str(run.id)]["draft"] == {
            "value": expected,
            "parts": {field: expected},
        }


@pytest.mark.parametrize(
    "status,error",
    [
        ("failed", {"message": "failed"}),
        ("running", None),
        ("skipped", None),
        ("pending", None),
        ("completed", {}),
    ],
)
def test_no_successful_trials_leave_measurements_null(
    auth_client,
    evidence,
    status,
    error,
):
    dataset, run, _ = evidence
    ExperimentRunItem.no_workspace_objects.filter(run=run).update(
        status=status,
        error=error,
    )
    data = result(
        auth_client.get(
            url(dataset),
            {
                "runs": str(run.id),
                "formula": "cost_usd + tokens + latency_p50 + latency_p90",
            },
        )
    )
    assert data["values"][str(run.id)]["draft"] == {
        "value": None,
        "parts": {
            "cost_usd": None,
            "tokens": None,
            "latency_p50": None,
            "latency_p90": None,
        },
    }


@pytest.mark.parametrize(
    "recorded,expected_count,expected_rate",
    [
        ([], 0, None),
        ([(0, 1, "failed")], 1, 1.0),
        ([(0, 1, "completed"), (0, 2, "failed")], 0, 0.0),
        ([(0, 1, "failed"), (0, 2, "failed"), (1, 1, "completed")], 1, 0.5),
        ([(0, 1, "failed"), (1, 1, "failed")], 2, 1.0),
        ([(0, 1, "failed"), (0, 2, "running"), (1, 1, "skipped")], 0, 0.0),
    ],
)
def test_error_population_is_visible_rows(
    auth_client,
    evidence,
    recorded,
    expected_count,
    expected_rate,
):
    dataset, run, examples = evidence
    ExperimentRunItem.no_workspace_objects.filter(run=run).delete()
    for row, trial, status in recorded:
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=examples[row].example_id,
            trial_number=trial,
            status=status,
            error={"message": "failed"} if status == "failed" else None,
        )
    for field, expected in [
        ("errors", expected_count),
        ("error_rate", expected_rate),
        ("rows", 3),
    ]:
        data = result(
            auth_client.get(
                url(dataset),
                {
                    "runs": str(run.id),
                    "formula": field,
                },
            )
        )
        assert data["values"][str(run.id)]["draft"] == {
            "value": expected,
            "parts": {field: expected},
        }


@pytest.mark.parametrize("formula", ["(" * 33 + "1" + ")" * 33, "1" * 2001])
def test_expression_bounds_refuse_without_replacement(auth_client, evidence, formula):
    dataset, _, _ = evidence
    original = definition()
    result(save(auth_client, dataset, [original]))
    assert save(auth_client, dataset, [definition(formula=formula)]).status_code == 400
    assert result(auth_client.get(url(dataset))) == {"metrics": [original]}


@pytest.mark.parametrize(
    "formula,expected",
    [
        ("+".join(["1"] * 300), 300),
        ("max(" + ",".join(["1"] * 100) + ")", 1),
        ("(" * 32 + "quality" + ")" * 32, 0.25),
    ],
)
def test_bounded_long_expressions_remain_usable(
    auth_client,
    evidence,
    formula,
    expected,
):
    dataset, run, _ = evidence
    data = result(
        auth_client.get(
            url(dataset),
            {
                "runs": str(run.id),
                "formula": formula,
            },
        )
    )
    assert data["errors"] == {}
    assert data["values"][str(run.id)]["draft"]["value"] == expected
    assert result(save(auth_client, dataset, [definition(formula=formula)])) == {
        "metrics": [definition(formula=formula)],
    }
