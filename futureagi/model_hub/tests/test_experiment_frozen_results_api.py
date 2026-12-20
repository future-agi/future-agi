"""API tests for the frozen experiment results routes against a real database."""

import uuid

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from tfc.middleware.workspace_context import set_workspace_context


def _dataset(organization, workspace, name="Frozen DS"):
    return Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )


def _experiment(dataset, name="Frozen Exp"):
    return ExperimentsTable.objects.create(
        name=name,
        dataset=dataset,
        status=StatusType.COMPLETED.value,
    )


def _run(experiment, version, scores):
    run = ExperimentRun.objects.create(
        experiment=experiment,
        dataset_version=version,
        status=ExperimentRun.Status.COMPLETED,
    )
    for example_id, value in scores.items():
        ExperimentRunItem.objects.create(
            run=run,
            example_id=example_id,
            status=ExperimentRunItem.Status.COMPLETED,
            input={"q": str(example_id)},
            output={"a": "ok"},
            score_refs=[
                {
                    "metric_id": "accuracy",
                    "value": value,
                    "passed": value >= 0.5,
                    "status": "assessed",
                }
            ],
        )
    return run


@pytest.fixture
def frozen_setup(user, workspace):
    dataset = _dataset(user.organization, workspace)
    experiment = _experiment(dataset)
    version = DatasetVersion.objects.create(dataset=dataset)
    ex_a, ex_b = uuid.uuid4(), uuid.uuid4()
    base = _run(experiment, version, {ex_a: 0.9, ex_b: 0.8})
    candidate = _run(experiment, version, {ex_a: 0.2, ex_b: 0.8})
    return {
        "experiment": experiment,
        "base": base,
        "candidate": candidate,
        "ex_a": ex_a,
    }


def _url(experiment_id, snapshot_id=None):
    base = f"/model-hub/experiments/v2/{experiment_id}/frozen-results/"
    return f"{base}{snapshot_id}/" if snapshot_id else base


@pytest.mark.django_db
class TestFrozenResultsApi:
    def test_freeze_list_and_diff_against_candidate_run(
        self, auth_client, frozen_setup
    ):
        experiment = frozen_setup["experiment"]
        created = auth_client.post(
            _url(experiment.id),
            {"run_id": str(frozen_setup["base"].id), "label": "Release gate"},
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.content
        snapshot = created.json()["result"]
        assert snapshot["frozen"] is True
        assert snapshot["run_id"] == str(frozen_setup["base"].id)
        assert len(snapshot["rows"]) == 2

        listed = auth_client.get(_url(experiment.id))
        assert listed.status_code == status.HTTP_200_OK
        ids = [s["snapshot_id"] for s in listed.json()["result"]["snapshots"]]
        assert ids == [snapshot["snapshot_id"]]

        diff = auth_client.get(
            _url(experiment.id, snapshot["snapshot_id"]),
            {"compare_run_id": str(frozen_setup["candidate"].id)},
        )
        assert diff.status_code == status.HTTP_200_OK, diff.content
        body = diff.json()["result"]
        assert body["compare_run_id"] == str(frozen_setup["candidate"].id)
        summary = body["diff"]["summary"]
        assert summary["regressed_count"] == 1
        assert summary["unchanged_count"] == 1

    def test_rejects_invalid_bodies(self, auth_client, frozen_setup):
        experiment = frozen_setup["experiment"]
        mixed = auth_client.post(
            _url(experiment.id),
            {"run_id": str(frozen_setup["base"].id), "rows": []},
            format="json",
        )
        assert mixed.status_code == status.HTTP_400_BAD_REQUEST

        bad_run = auth_client.post(
            _url(experiment.id), {"run_id": "not-a-uuid"}, format="json"
        )
        assert bad_run.status_code == status.HTTP_400_BAD_REQUEST

        not_object = auth_client.post(_url(experiment.id), [1, 2], format="json")
        assert not_object.status_code == status.HTTP_400_BAD_REQUEST

        missing = auth_client.get(_url(experiment.id, "frz_missing"))
        assert missing.status_code == status.HTTP_404_NOT_FOUND

    def test_bad_noise_threshold_is_rejected(self, auth_client, frozen_setup):
        experiment = frozen_setup["experiment"]
        created = auth_client.post(
            _url(experiment.id),
            {"run_id": str(frozen_setup["base"].id)},
            format="json",
        )
        snapshot_id = created.json()["result"]["snapshot_id"]
        response = auth_client.get(
            _url(experiment.id, snapshot_id),
            {
                "compare_run_id": str(frozen_setup["candidate"].id),
                "noise_threshold": "lots",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_other_organization_cannot_read_or_freeze(
        self, auth_client, user, workspace, frozen_setup
    ):
        other_org = Organization.objects.create(name="Other Org")
        other_user = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other User",
            organization=other_org,
        )
        other_ws = Workspace.objects.create(
            name="Other WS",
            organization=other_org,
            is_default=True,
            created_by=other_user,
        )
        other_exp = _experiment(_dataset(other_org, other_ws, name="Other DS"))
        # The caller's own context is restored for the requests below.
        set_workspace_context(
            workspace=workspace, organization=user.organization, user=user
        )

        assert (
            auth_client.get(_url(other_exp.id)).status_code == status.HTTP_404_NOT_FOUND
        )
        refused = auth_client.post(
            _url(other_exp.id), {"rows": [], "label": "x"}, format="json"
        )
        assert refused.status_code == status.HTTP_404_NOT_FOUND
        other_exp.refresh_from_db()
        assert not (other_exp.run_metadata or {}).get("frozen_results_snapshots")

    def test_run_from_another_experiment_is_not_found(
        self, auth_client, workspace, user, frozen_setup
    ):
        experiment = frozen_setup["experiment"]
        sibling = _experiment(experiment.dataset, name="Sibling")
        version = DatasetVersion.objects.create(dataset=experiment.dataset)
        foreign_run = _run(sibling, version, {uuid.uuid4(): 0.5})
        response = auth_client.post(
            _url(experiment.id), {"run_id": str(foreign_run.id)}, format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
