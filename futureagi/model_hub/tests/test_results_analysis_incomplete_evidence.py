"""Incomplete run evidence 409 responses carry a stable code and honest details."""

import copy
import uuid

import pytest
from django.db import DatabaseError
from django.urls import reverse

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.serializers.contracts import ModelHubErrorResponseSerializer
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)
from model_hub.services.persisted_run_comparison import RunComparisonError
from model_hub.services.results_catalog import (
    INCOMPLETE_EVIDENCE_CODE,
    ResultsReadError,
)
from model_hub.views import results_analysis as view
from tfc.utils.refusals import is_refusal_body

pytestmark = pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")


def _url(dataset):
    return reverse("dataset-results-analysis", kwargs={"dataset_id": dataset.id})


def _params(runs, **extra):
    return {"runs": ",".join(str(run.id) for run in runs), **extra}


def _create_scored_run(version, user, metric, examples, name, values):
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        evaluator_metrics=[metric],
        expected_items=[(example.example_id, 1) for example in examples],
    )
    metadata = copy.deepcopy(run.metadata)
    metadata["name"] = name
    ExperimentRun.no_workspace_objects.filter(pk=run.id).update(
        status="completed",
        metadata=metadata,
    )
    run.refresh_from_db()
    binding = run.evaluator_versions[0]
    for example, value in zip(examples, values, strict=False):
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=1,
            status="completed",
            score_refs=[
                {
                    "metric_id": binding["metric_id"],
                    "evaluator_version_id": binding["evaluator_version_id"],
                    "status": "assessed",
                    "value": value,
                }
            ],
        )
    return run


@pytest.fixture
def evidence_fixture(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Incomplete evidence analysis",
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
        for index in range(2)
    ]
    external = create_or_reuse_external_metric(
        dataset=dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name="quality",
            output_type="numeric",
            source_hash="d" * 64,
            higher_is_better=True,
            pass_threshold=0.5,
        ),
    )
    runs = [
        _create_scored_run(version, user, external.metric, examples, name, values)
        for name, values in (("Prompt baseline", [0.8, 0.9]), ("Legacy run", [0.4, 0.6]))
    ]
    return dataset, version, examples, runs


@pytest.mark.django_db
def test_missing_plan_returns_409_with_stable_code_named_runs_and_classic_results_hint(
    auth_client, evidence_fixture
):
    dataset, _, _, runs = evidence_fixture
    complete_run, incomplete_run = runs
    metadata = copy.deepcopy(incomplete_run.metadata)
    del metadata["_futureagi_run_write"]["plan"]
    incomplete_run.metadata = metadata
    incomplete_run.save(update_fields=["metadata"])

    response = auth_client.get(_url(dataset), _params([complete_run, incomplete_run]))

    assert response.status_code == 409, response.content
    body = response.json()
    assert ModelHubErrorResponseSerializer(data=body).is_valid()
    assert not is_refusal_body(body)
    assert isinstance(body["error"], str)
    assert body["code"] == INCOMPLETE_EVIDENCE_CODE
    assert "use classic results" in body["detail"].lower()
    assert body["details"]["incomplete_run_ids"] == [str(incomplete_run.id)]
    assert body["details"]["incomplete_runs"] == [
        f"Legacy run (#{incomplete_run.ordinal})"
    ]
    assert str(complete_run.id) not in body["details"]["incomplete_run_ids"]


@pytest.mark.django_db
def test_item_outside_plan_identifies_only_the_affected_run(
    auth_client, evidence_fixture
):
    dataset, _, _, runs = evidence_fixture
    complete_run, incomplete_run = runs
    ExperimentRunItem.no_workspace_objects.create(
        run=incomplete_run,
        example_id=uuid.uuid4(),
        trial_number=1,
        status="completed",
    )

    response = auth_client.get(_url(dataset), _params([complete_run, incomplete_run]))

    assert response.status_code == 409, response.content
    body = response.json()
    assert ModelHubErrorResponseSerializer(data=body).is_valid()
    assert body["code"] == INCOMPLETE_EVIDENCE_CODE
    assert body["details"]["incomplete_run_ids"] == [str(incomplete_run.id)]
    assert body["details"]["incomplete_runs"] == [
        f"Legacy run (#{incomplete_run.ordinal})"
    ]


@pytest.mark.django_db
def test_incomplete_run_with_uuid_name_never_leaks_raw_id_in_display_names(
    auth_client, evidence_fixture
):
    dataset, _, _, runs = evidence_fixture
    complete_run, incomplete_run = runs
    metadata = copy.deepcopy(incomplete_run.metadata)
    metadata["name"] = str(incomplete_run.id)
    del metadata["_futureagi_run_write"]["plan"]
    ExperimentRun.no_workspace_objects.filter(pk=incomplete_run.pk).update(
        ordinal=None,
        metadata=metadata,
    )

    response = auth_client.get(_url(dataset), _params([complete_run, incomplete_run]))

    assert response.status_code == 409, response.content
    body = response.json()
    assert ModelHubErrorResponseSerializer(data=body).is_valid()
    assert body["code"] == INCOMPLETE_EVIDENCE_CODE
    assert body["details"]["incomplete_run_ids"] == [str(incomplete_run.id)]
    assert "incomplete_runs" not in body["details"]


@pytest.mark.django_db
def test_share_no_evaluator_refusal_does_not_use_incomplete_evidence_code(
    auth_client, evidence_fixture, user
):
    dataset, version, examples, runs = evidence_fixture
    other_metric = create_or_reuse_external_metric(
        dataset=dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name="tone",
            output_type="numeric",
            source_hash="e" * 64,
            higher_is_better=True,
            pass_threshold=0.5,
        ),
    )
    lone_run = _create_scored_run(
        version, user, other_metric.metric, examples, "Tone run", [0.7, 0.8]
    )

    response = auth_client.get(_url(dataset), _params([runs[0], lone_run]))

    assert response.status_code == 409, response.content
    body = response.json()
    assert is_refusal_body(body)
    assert body["code"] != INCOMPLETE_EVIDENCE_CODE
    assert body["error"]["code"] == "EXPERIMENT_RUNS_NOT_COMPARABLE"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "message",
    [
        "The selected runs share no evaluator, so there is nothing to compare.",
        "Run is not on the selected dataset",
    ],
)
def test_other_run_comparison_errors_keep_previous_code(
    auth_client, evidence_fixture, monkeypatch, message
):
    def fail_comparison(*args, **kwargs):
        raise RunComparisonError(message)

    monkeypatch.setattr(view, "build_analysis", fail_comparison)
    dataset, _, _, runs = evidence_fixture

    response = auth_client.get(_url(dataset), _params(runs))

    assert response.status_code == 409, response.content
    body = response.json()
    assert ModelHubErrorResponseSerializer(data=body).is_valid()
    assert body["code"] != INCOMPLETE_EVIDENCE_CODE
    # The untouched 409 fallback keeps its default envelope code.
    assert body["code"] == "conflict"
    assert "details" not in body


@pytest.mark.django_db
def test_database_error_during_analysis_returns_503(
    auth_client, evidence_fixture, monkeypatch
):
    def db_down(*args, **kwargs):
        raise DatabaseError("database connection lost")

    monkeypatch.setattr(view, "_population", db_down)
    dataset, _, _, runs = evidence_fixture

    response = auth_client.get(_url(dataset), _params(runs))

    assert response.status_code == 503, response.content
    body = response.json()
    assert body["code"] != INCOMPLETE_EVIDENCE_CODE
    assert "temporarily unavailable" in body["detail"].lower()


@pytest.mark.django_db
def test_incomplete_evidence_handler_runs_no_db_queries(
    auth_client, evidence_fixture, monkeypatch
):
    dataset, _, _, runs = evidence_fixture
    complete_run, incomplete_run = runs

    def fail_selection(*args, **kwargs):
        def db_down(*f_args, **f_kwargs):
            raise DatabaseError("database must not be queried in handler")

        monkeypatch.setattr(ExperimentRunItem.no_workspace_objects, "filter", db_down)
        raise ResultsReadError(
            "Immutable provenance unavailable; use classic results.",
            409,
            error_code=INCOMPLETE_EVIDENCE_CODE,
            run_ids=(str(incomplete_run.id),),
        )

    monkeypatch.setattr(view, "_population", fail_selection)

    response = auth_client.get(_url(dataset), _params([complete_run, incomplete_run]))

    assert response.status_code == 409, response.content
    body = response.json()
    assert ModelHubErrorResponseSerializer(data=body).is_valid()
    assert body["code"] == INCOMPLETE_EVIDENCE_CODE
    assert "use classic results" in body["detail"].lower()
    assert body["details"]["incomplete_run_ids"] == [str(incomplete_run.id)]
    assert body["details"]["incomplete_runs"] == [
        f"Legacy run (#{incomplete_run.ordinal})"
    ]


@pytest.mark.django_db
def test_incomplete_evidence_without_attached_run_ids_omits_details(
    auth_client, evidence_fixture, monkeypatch
):
    def missing_ids(*args, **kwargs):
        raise ResultsReadError(
            "Immutable provenance unavailable; use classic results.",
            409,
            error_code=INCOMPLETE_EVIDENCE_CODE,
        )

    monkeypatch.setattr(view, "_population", missing_ids)
    dataset, _, _, runs = evidence_fixture

    response = auth_client.get(_url(dataset), _params(runs))

    assert response.status_code == 409, response.content
    body = response.json()
    assert ModelHubErrorResponseSerializer(data=body).is_valid()
    assert not is_refusal_body(body)
    assert isinstance(body["error"], str)
    assert body["code"] == INCOMPLETE_EVIDENCE_CODE
    assert "use classic results" in body["detail"].lower()
    assert "details" not in body
