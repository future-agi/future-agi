"""Support sessions can read pairwise judge jobs but not start or cancel them."""

from copy import deepcopy
from unittest.mock import Mock

import pytest
from rest_framework import status

from accounts.authentication import bearer_is_support_session
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from model_hub.models.choices import OwnerChoices
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.models.pairwise_judges import PairwiseJudgeItem, PairwiseJudgeJob
from model_hub.services.pairwise_judges import create_job
from model_hub.tasks.pairwise_judges import dispatch_pairwise_job
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.api]

JUDGE_CONFIG = {
    "eval_type_id": "CustomPromptEvaluator",
    "output": "choices",
    "multi_choice": False,
    "choices": ["A", "B", "tie"],
    "required_keys": ["input", "output_a", "output_b"],
    "rule_prompt": "Compare {{output_a}} and {{output_b}} for {{input}}.",
}


@pytest.fixture
def dispatch(monkeypatch):
    """The worker dispatch, recorded instead of sent."""
    apply_async = Mock()
    monkeypatch.setattr(dispatch_pairwise_job, "apply_async", apply_async)
    return apply_async


@pytest.fixture
def pair(organization, workspace, user):
    """Two completed runs of one experiment on the same dataset version."""
    dataset = Dataset.no_workspace_objects.create(
        name="Pairwise examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    example = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        input={"question": "What is 2+2?"},
        expected={"answer": "4"},
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Pairwise experiment", dataset=dataset, user=user
    )
    runs = []
    for output in ("Four", "4"):
        run = ExperimentRun.no_workspace_objects.create(
            dataset_version=version,
            experiment=experiment,
            task_kind="external",
            status="completed",
        )
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=1,
            status="completed",
            input=example.input,
            output=output,
        )
        runs.append(run)
    return {"experiment": experiment, "run_a": runs[0], "run_b": runs[1]}


@pytest.fixture
def judge_version(organization, workspace):
    template = EvalTemplate.no_workspace_objects.create(
        name="pairwise-support-judge",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        template_type="single",
        config=deepcopy(JUDGE_CONFIG),
        criteria="Pick the clearer answer.",
        model="gpt-4o-mini",
    )
    return EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot=deepcopy(JUDGE_CONFIG),
        criteria=template.criteria,
        model=template.model,
        choice_scores={"A": 1.0, "B": 0.0, "tie": 0.5},
    )


@pytest.fixture
def judge_job(pair, judge_version, user, dispatch):
    """A queued job with one queued item, started by the customer."""
    job, created = create_job(pair, judge_version, user)
    assert created is True
    return job


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _judges_url(pair):
    return f"/model-hub/experiments/v2/{pair['experiment'].pk}/pairwise/judges/"


def _job_url(pair, job):
    return f"{_judges_url(pair)}{job.pk}/"


def _runs(pair):
    return {"run_a": str(pair["run_a"].pk), "run_b": str(pair["run_b"].pk)}


def _start(client, pair, judge_version):
    return client.post(
        _judges_url(pair),
        {**_runs(pair), "judge_version": str(judge_version.pk)},
        format="json",
    )


def _cancel(client, pair, job):
    return client.post(f"{_job_url(pair, job)}cancel/", {}, format="json")


def _job_state(job):
    job.refresh_from_db()
    items = list(job.items.values_list("status", "finished_at"))
    return job.status, job.finished_at, items


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"
    assert response.json()["detail"] == RefusesSupportSession.message


def test_support_session_cannot_start_a_judge_job(
    user, workspace, pair, judge_version, dispatch
):
    response = _start(_support_client(user, workspace), pair, judge_version)

    _assert_support_refused(response)
    assert PairwiseJudgeJob.objects.count() == 0
    assert PairwiseJudgeItem.objects.count() == 0
    dispatch.assert_not_called()


def test_support_session_cannot_cancel_a_judge_job(user, workspace, pair, judge_job):
    before = _job_state(judge_job)
    assert before == ("queued", None, [("queued", None)])

    response = _cancel(_support_client(user, workspace), pair, judge_job)

    _assert_support_refused(response)
    assert _job_state(judge_job) == before


def test_support_session_can_list_judge_jobs(user, workspace, pair, judge_job):
    client = _support_client(user, workspace)

    response = client.get(_judges_url(pair), _runs(pair))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert [job["id"] for job in response.json()["jobs"]] == [str(judge_job.pk)]


def test_support_session_can_read_a_judge_job(user, workspace, pair, judge_job):
    client = _support_client(user, workspace)

    response = client.get(_job_url(pair, judge_job))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["id"] == str(judge_job.pk)
    assert body["status"] == "queued"
    assert len(body["items"]) == 1


def test_own_sign_in_can_start_a_judge_job(
    user, workspace, pair, judge_version, dispatch
):
    response = _start(sign_in(user, workspace=workspace), pair, judge_version)

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    job = PairwiseJudgeJob.objects.get()
    assert response.json()["id"] == str(job.pk)
    assert job.created_by_id == user.pk
    assert job.status == "queued"
    assert job.items.count() == 1
    dispatch.assert_called_once_with(args=(str(job.pk),), queue="tasks_s")


def test_own_sign_in_can_cancel_a_judge_job(user, workspace, pair, judge_job):
    response = _cancel(sign_in(user, workspace=workspace), pair, judge_job)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["status"] == "cancelled"
    judge_job.refresh_from_db()
    assert judge_job.status == "cancelled"
    assert judge_job.finished_at is not None
    assert list(judge_job.items.values_list("status", flat=True)) == ["cancelled"]
