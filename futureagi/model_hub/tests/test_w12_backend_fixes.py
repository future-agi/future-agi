"""Focused regression coverage for the W12 backend fixes."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from model_hub.models.choices import StatusType
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.serializers.experiments import ExperimentDetailV2Serializer
from model_hub.services.experiment_waiting_rerun import (
    shown_status,
    shown_status_in,
    with_failed_recorded_runs,
)
from model_hub.services.leaderboard_fields import enrich_dataset_version_numbers
from model_hub.tests.recorded_experiments import make_dataset

pytestmark = pytest.mark.django_db


def _status_projection(*, has_runs, has_non_failed):
    return SimpleNamespace(
        status=StatusType.COMPLETED.value,
        snapshot_dataset_id=uuid4(),
        rerun_waits=False,
        shown_has_recorded_runs=has_runs,
        shown_has_non_failed_recorded_runs=has_non_failed,
    )


def test_shown_status_projects_only_all_failed_recorded_runs_to_failed():
    assert shown_status(_status_projection(has_runs=True, has_non_failed=False)) == (
        StatusType.FAILED.value
    )
    assert shown_status(_status_projection(has_runs=True, has_non_failed=True)) == (
        StatusType.COMPLETED.value
    )
    assert shown_status(_status_projection(has_runs=False, has_non_failed=False)) == (
        StatusType.COMPLETED.value
    )


def test_shown_status_filter_matches_failed_projection_and_mixed_runs(
    organization, workspace, user
):
    dataset = make_dataset(organization, workspace, user, rows=())
    version = DatasetVersion.objects.create(dataset=dataset)

    all_failed = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, name="all failed", status=StatusType.COMPLETED.value
    )
    ExperimentRun.no_workspace_objects.create(
        experiment=all_failed,
        dataset_version=version,
        status=ExperimentRun.Status.FAILED.value,
    )

    mixed = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, name="mixed", status=StatusType.COMPLETED.value
    )
    ExperimentRun.no_workspace_objects.create(
        experiment=mixed,
        dataset_version=version,
        status=ExperimentRun.Status.FAILED.value,
    )
    ExperimentRun.no_workspace_objects.create(
        experiment=mixed,
        dataset_version=version,
        status=ExperimentRun.Status.COMPLETED.value,
    )

    qs = ExperimentsTable.no_workspace_objects.all()
    assert (
        qs.filter(shown_status_in([StatusType.FAILED.value]))
        .filter(pk=all_failed.pk)
        .exists()
    )
    assert (
        not qs.filter(shown_status_in([StatusType.COMPLETED.value]))
        .filter(pk=all_failed.pk)
        .exists()
    )
    assert (
        qs.filter(shown_status_in([StatusType.COMPLETED.value]))
        .filter(pk=mixed.pk)
        .exists()
    )


def test_http_recording_error_run_is_not_projected_as_failed(
    organization, workspace, user
):
    dataset = make_dataset(organization, workspace, user, rows=())
    version = DatasetVersion.objects.create(dataset=dataset)
    experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, name="HTTP recording error", status=StatusType.COMPLETED.value
    )
    ExperimentRun.no_workspace_objects.create(
        experiment=experiment,
        dataset_version=version,
        status=ExperimentRun.Status.FAILED.value,
        metadata={
            "_futureagi_run_write": {"http_recording_error": "could not persist"}
        },
    )

    experiment.refresh_from_db()
    assert shown_status(experiment) == StatusType.COMPLETED.value

    qs = ExperimentsTable.no_workspace_objects.all()
    assert (
        qs.filter(shown_status_in([StatusType.COMPLETED.value]))
        .filter(pk=experiment.pk)
        .exists()
    )
    assert (
        not qs.filter(shown_status_in([StatusType.FAILED.value]))
        .filter(pk=experiment.pk)
        .exists()
    )

    row = (
        with_failed_recorded_runs(qs.filter(pk=experiment.pk))
        .values("shown_has_recorded_runs", "shown_has_non_failed_recorded_runs")
        .get()
    )
    assert row == {
        "shown_has_recorded_runs": True,
        "shown_has_non_failed_recorded_runs": True,
    }


def test_experiment_list_annotation_excludes_quick_tests_and_handles_no_runs(
    organization, workspace, user
):
    dataset = make_dataset(organization, workspace, user, rows=())
    version = DatasetVersion.objects.create(dataset=dataset)
    all_failed = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, name="all failed", status=StatusType.COMPLETED.value
    )
    ExperimentRun.no_workspace_objects.create(
        experiment=all_failed,
        dataset_version=version,
        status=ExperimentRun.Status.FAILED.value,
    )
    quick_only = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, name="quick", status=StatusType.COMPLETED.value
    )
    ExperimentRun.no_workspace_objects.create(
        experiment=quick_only,
        dataset_version=version,
        status=ExperimentRun.Status.FAILED.value,
        metadata={"kind": "quick_test"},
    )
    no_runs = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, name="none", status=StatusType.COMPLETED.value
    )

    rows = {
        row["name"]: row
        for row in with_failed_recorded_runs(
            ExperimentsTable.no_workspace_objects.filter(
                pk__in=[all_failed.pk, quick_only.pk, no_runs.pk]
            )
        ).values(
            "name", "shown_has_recorded_runs", "shown_has_non_failed_recorded_runs"
        )
    }
    assert rows["all failed"] == {
        "name": "all failed",
        "shown_has_recorded_runs": True,
        "shown_has_non_failed_recorded_runs": False,
    }
    assert rows["quick"] == {
        "name": "quick",
        "shown_has_recorded_runs": False,
        "shown_has_non_failed_recorded_runs": False,
    }
    assert rows["none"] == {
        "name": "none",
        "shown_has_recorded_runs": False,
        "shown_has_non_failed_recorded_runs": False,
    }


def test_experiment_run_detail_enrichment_adds_dataset_version_number(
    organization, workspace, user
):
    dataset = make_dataset(organization, workspace, user, rows=())
    first = DatasetVersion.objects.create(dataset=dataset)
    second = DatasetVersion.objects.create(dataset=dataset)
    runs = [
        {
            "run_id": str(uuid4()),
            "dataset_version_id": str(second.id),
            "dataset_version": {"id": str(second.id)},
        }
    ]

    enrich_dataset_version_numbers(dataset, runs)

    assert runs[0]["dataset_version"]["number"] == 2
    assert runs[0]["dataset_version"]["id"] == str(second.id)
    assert first.id != second.id


def test_experiment_detail_eval_entry_includes_eval_type(organization, workspace, user):
    dataset = make_dataset(organization, workspace, user, rows=())
    experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, name="eval type detail", user=user
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="code_evaluator",
        owner="user",
        organization=organization,
        workspace=workspace,
        eval_type="code",
        config={"eval_type_id": "CustomCodeEval"},
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="code_evaluator",
        template=template,
        dataset=dataset,
        user=user,
        organization=organization,
        workspace=workspace,
        config={},
    )
    experiment.user_eval_template_ids.add(metric)

    [entry] = ExperimentDetailV2Serializer(experiment).get_user_eval_metrics(experiment)

    assert entry["eval_type"] == "code"
