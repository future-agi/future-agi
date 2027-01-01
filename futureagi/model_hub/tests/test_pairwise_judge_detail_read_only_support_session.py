"""Support-session GET on pairwise judge job detail must never mutate DB state."""

from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.authentication import bearer_is_support_session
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
from model_hub.models.pairwise_judges import PairwiseJudgeJob
from model_hub.services.pairwise_judges import create_job
from model_hub.tasks.pairwise_judges import dispatch_pairwise_job
from model_hub.views import pairwise_judges as pairwise_judges_views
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
    apply_async = Mock()
    monkeypatch.setattr(dispatch_pairwise_job, "apply_async", apply_async)
    return apply_async


@pytest.fixture
def pair(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Pairwise detail read-only examples",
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
        name="Pairwise detail read-only experiment", dataset=dataset, user=user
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
        name="pairwise-detail-readonly-judge",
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


def _job_url(pair, job):
    exp_id = pair["experiment"].pk
    return f"/model-hub/experiments/v2/{exp_id}/pairwise/judges/{job.pk}/"


def _job_snapshot(job):
    job.refresh_from_db()
    items = list(
        job.items.order_by("example_id", "trial_number").values_list(
            "status", "error", "finished_at"
        )
    )
    return job.status, job.finished_at, items


def _pairwise_write_queries(queries):
    writes = []
    for query in queries:
        sql = query["sql"].strip()
        upper = sql.upper()
        if "PAIRWISEJUDGE" not in upper:
            continue
        if upper.startswith(("INSERT", "UPDATE", "DELETE")) or "FOR UPDATE" in upper:
            writes.append(sql)
    return writes


def test_support_get_on_stale_queued_job_does_not_mutate_db(
    user, workspace, pair, judge_job
):
    PairwiseJudgeJob.objects.filter(pk=judge_job.pk).update(
        created_at=timezone.now() - timedelta(days=2)
    )
    before = _job_snapshot(judge_job)
    assert before == ("queued", None, [("queued", "", None)])

    support = _support_client(user, workspace)
    with (
        patch.object(
            pairwise_judges_views,
            "reconcile_job",
            wraps=pairwise_judges_views.reconcile_job,
        ) as spy_reconcile,
        CaptureQueriesContext(connection) as queries,
    ):
        response = support.get(_job_url(pair, judge_job))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["id"] == str(judge_job.pk)
    assert body["status"] == "queued"
    assert body["finished_at"] is None
    assert body["counts"] == {"queued": 1}
    assert body["items"][0]["status"] == "queued"
    assert body["items"][0]["error"] == ""
    spy_reconcile.assert_not_called()
    assert _pairwise_write_queries(queries) == []
    assert _job_snapshot(judge_job) == before


def test_own_sign_in_get_on_stale_queued_job_reconciles_to_failed(
    user, workspace, pair, judge_job
):
    PairwiseJudgeJob.objects.filter(pk=judge_job.pk).update(
        created_at=timezone.now() - timedelta(days=2)
    )
    client = sign_in(user, workspace=workspace)

    response = client.get(_job_url(pair, judge_job))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["status"] == "failed"
    assert body["finished_at"] is not None
    assert body["items"][0]["status"] == "failed"
    assert body["items"][0]["error"] == "dispatch_expired"

    judge_job.refresh_from_db()
    assert judge_job.status == "failed"
    assert judge_job.finished_at is not None
    item = judge_job.items.get()
    assert item.status == "failed"
    assert item.error == "dispatch_expired"
    assert item.finished_at is not None


def test_support_get_on_expired_running_lease_does_not_mutate_db(
    user, workspace, pair, judge_job
):
    PairwiseJudgeJob.objects.filter(pk=judge_job.pk).update(status="running")
    judge_job.items.update(
        status="running", lease_until=timezone.now() - timedelta(minutes=30)
    )
    before = _job_snapshot(judge_job)
    assert before == ("running", None, [("running", "", None)])

    support = _support_client(user, workspace)
    with (
        patch.object(
            pairwise_judges_views,
            "reconcile_job",
            wraps=pairwise_judges_views.reconcile_job,
        ) as spy_reconcile,
        CaptureQueriesContext(connection) as queries,
    ):
        response = support.get(_job_url(pair, judge_job))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["status"] == "running"
    assert body["finished_at"] is None
    assert body["items"][0]["status"] == "running"
    assert body["items"][0]["error"] == ""
    spy_reconcile.assert_not_called()
    assert _pairwise_write_queries(queries) == []
    assert _job_snapshot(judge_job) == before

    # Customer's own sign-in still reconciles the expired lease to failed.
    own_response = sign_in(user, workspace=workspace).get(_job_url(pair, judge_job))
    assert own_response.status_code == status.HTTP_200_OK, own_response.content
    own_body = own_response.json()
    assert own_body["status"] == "failed"
    assert own_body["items"][0]["status"] == "failed"
    assert own_body["items"][0]["error"] == "attempt_interrupted"
