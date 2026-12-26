"""Unit tests for pairwise judge runner construction and judge service invariants."""

from copy import deepcopy
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.http import Http404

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
from model_hub.services import pairwise_judges as service
from model_hub.services.pairwise_judge_runner import PairwiseJudgeRunner


def _make_judge_fixture(organization, workspace, user, other_org):
    dataset = Dataset.no_workspace_objects.create(
        name="pw-svc-ds",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    ex = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        input={"question": "What is 2+2?"},
        expected={"answer": "4"},
    )
    exp = ExperimentsTable.no_workspace_objects.create(
        name="pw-svc-exp", dataset=dataset, user=user
    )
    run_a = ExperimentRun.no_workspace_objects.create(
        dataset_version=version, experiment=exp, task_kind="prompt", status="completed"
    )
    run_b = ExperimentRun.no_workspace_objects.create(
        dataset_version=version, experiment=exp, task_kind="prompt", status="completed"
    )
    for run, out in ((run_a, "Four"), (run_b, "4")):
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=ex.example_id,
            trial_number=1,
            status="completed",
            output=out,
        )
    tpl = EvalTemplate.no_workspace_objects.create(
        name="pw-judge-tpl",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "choices": ["A", "B", "Tie"],
            "rule_prompt": "Compare {{output_a}} and {{output_b}} for {{input}}.",
            "output": "choice",
        },
        criteria="Compare A and B",
        model="gpt-4o-mini",
    )
    judge_ver = EvalTemplateVersion.objects.create(
        eval_template=tpl,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot=deepcopy(tpl.config),
        criteria=tpl.criteria,
        model=tpl.model,
        choice_scores={"A": 1.0, "B": 0.0, "Tie": 0.5},
    )
    foreign_tpl = EvalTemplate.no_workspace_objects.create(
        name="pw-foreign-tpl",
        organization=other_org,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"choices": ["A", "B", "Tie"]},
    )
    foreign_ver = EvalTemplateVersion.objects.create(
        eval_template=foreign_tpl,
        version_number=1,
        is_default=True,
        organization=other_org,
        config_snapshot={"choices": ["A", "B", "Tie"]},
    )
    return exp, run_a, run_b, judge_ver, foreign_ver


@pytest.fixture
def other_organization():
    from accounts.models.organization import Organization

    return Organization.objects.create(name="Other pairwise org")


@pytest.mark.django_db(transaction=True)
def test_pairwise_judge_create_and_reconcile_canonical_runs(
    organization, workspace, user, other_organization, monkeypatch
):
    from model_hub.tasks import pairwise_judges as pw_tasks

    monkeypatch.setattr(pw_tasks.dispatch_pairwise_job, "apply_async", Mock())
    exp, run_a, run_b, ver, _ = _make_judge_fixture(
        organization, workspace, user, other_organization
    )
    job, created = service.create_job(
        {"experiment": exp, "run_a": run_a, "run_b": run_b},
        version=ver,
        actor=user,
    )
    assert created is True
    expected_a, expected_b = sorted((run_a, run_b), key=lambda run: str(run.pk))
    assert (job.run_a_id, job.run_b_id) == (expected_a.id, expected_b.id)
    # Reversed pair reuses the canonical active job instead of duplicating.
    reused, created2 = service.create_job(
        {"experiment": exp, "run_a": run_b, "run_b": run_a},
        version=ver,
        actor=user,
    )
    assert reused.id == job.id
    assert created2 is False


@pytest.mark.django_db
def test_pairwise_judge_refuses_foreign_org_version(
    organization, workspace, user, other_organization
):
    _, _, _, _, foreign_ver = _make_judge_fixture(
        organization, workspace, user, other_organization
    )
    with pytest.raises(Http404):
        service.require_version(
            foreign_ver.id, organization=organization, workspace=workspace
        )


@pytest.mark.django_db
def test_pairwise_judge_runner_swaps_ba_inputs(
    organization, workspace, user, other_organization
):
    exp, run_a, run_b, ver, _ = _make_judge_fixture(
        organization, workspace, user, other_organization
    )
    first, second = sorted((run_a, run_b), key=lambda run: str(run.pk))
    job = PairwiseJudgeJob.objects.create(
        organization=organization,
        workspace=workspace,
        experiment=exp,
        dataset_version=first.dataset_version,
        run_a=first,
        run_b=second,
        judge_version=ver,
        created_by=user,
    )
    item = PairwiseJudgeItem.objects.create(
        job=job,
        example_id=uuid4(),
        trial_number=1,
        presentation_order="ba",
        snapshot={"input": "q", "output_a": "FIRST", "output_b": "SECOND"},
    )
    runner = PairwiseJudgeRunner(job, item, ver)
    assert runner._inputs["output_a"] == "SECOND"
    assert runner._inputs["output_b"] == "FIRST"
    assert runner.get_few_shot_examples({}) == []


@pytest.mark.django_db(transaction=True)
def test_pairwise_judge_create_and_execute_across_identical_sdk_versions(
    organization, workspace, user, monkeypatch
):
    from rest_framework.exceptions import ValidationError

    from model_hub.services.dataset_version_service import (
        DatasetVersionItemInput,
        create_dataset_version,
    )
    from model_hub.tasks import pairwise_judges as pw_tasks

    monkeypatch.setattr(pw_tasks.dispatch_pairwise_job, "apply_async", Mock())

    dataset = Dataset.no_workspace_objects.create(
        name="pw-sdk-identical-ds",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    items = [
        DatasetVersionItemInput(
            external_id="sdk-row-1",
            input={"question": "2+2?"},
            expected={"answer": "4"},
        ),
        DatasetVersionItemInput(
            external_id="sdk-row-2",
            input={"question": "3+3?"},
            expected={"answer": "6"},
        ),
    ]
    v1 = create_dataset_version(dataset=dataset, created_by=user, items=items)
    v2 = create_dataset_version(dataset=dataset, created_by=user, items=items)
    v3_changed = create_dataset_version(
        dataset=dataset,
        created_by=user,
        items=[
            items[0],
            DatasetVersionItemInput(
                external_id="sdk-row-2",
                input={"question": "3+4?"},
                expected={"answer": "7"},
            ),
        ],
    )
    assert v1.id != v2.id
    assert v1.content_hash and v1.content_hash == v2.content_hash
    assert v3_changed.content_hash != v1.content_hash

    exp = ExperimentsTable.no_workspace_objects.create(
        name="pw-sdk-exp", dataset=dataset, user=user
    )

    def _completed_run(version, suffix):
        run = ExperimentRun.no_workspace_objects.create(
            dataset_version=version,
            experiment=exp,
            task_kind="external",
            status="completed",
        )
        for dv_item in version.items.order_by("external_id"):
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=dv_item.example_id,
                trial_number=1,
                status="completed",
                input=dv_item.input,
                output=f"ans-{suffix}-{dv_item.external_id}",
            )
        return run

    run_v1 = _completed_run(v1, "v1")
    run_v2 = _completed_run(v2, "v2")
    run_v3 = _completed_run(v3_changed, "v3")

    judge_config = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "choices",
        "multi_choice": False,
        "choices": ["A", "B", "tie"],
        "required_keys": ["input", "output_a", "output_b"],
        "rule_prompt": "Compare {{output_a}} and {{output_b}} for {{input}}.",
    }
    tpl = EvalTemplate.no_workspace_objects.create(
        name="pw-sdk-judge-tpl",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        template_type="single",
        config=judge_config,
        criteria="Pick the clearer answer.",
        model="gpt-4o-mini",
    )
    judge_ver = EvalTemplateVersion.objects.create(
        eval_template=tpl,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot=deepcopy(judge_config),
        criteria=tpl.criteria,
        model=tpl.model,
        choice_scores={"A": 1.0, "B": 0.0, "tie": 0.5},
    )

    # 1. Content-identical SDK uploads v1/v2 create a job and execute cleanly
    # (never failing with scope_unavailable in _worker_version).
    job, created = service.create_job(
        {"experiment": exp, "run_a": run_v1, "run_b": run_v2},
        version=judge_ver,
        actor=user,
    )
    assert created is True
    job_items = list(job.items.order_by("example_id"))
    assert len(job_items) == 2

    monkeypatch.setattr(
        service,
        "run_judge",
        lambda _job, _item, _ver: {
            "output": "A",
            "reason": "Output A is clearer.",
            "log_id": "pw-log-1",
        },
    )
    for item in job_items:
        service.execute_item(item.id)
        item.refresh_from_db()
        assert item.error != "scope_unavailable"
        assert item.status == "completed"
        assert item.error == ""

    job.refresh_from_db()
    assert job.status == "completed"

    # 2. Edited v3 still fails cleanly at create_job AND in _worker_version.
    with pytest.raises(ValidationError):
        service.create_job(
            {"experiment": exp, "run_a": run_v1, "run_b": run_v3},
            version=judge_ver,
            actor=user,
        )

    first, second = sorted((run_v1, run_v3), key=lambda run: str(run.pk))
    mismatched_job = PairwiseJudgeJob.objects.create(
        organization=organization,
        workspace=workspace,
        experiment=exp,
        dataset_version=first.dataset_version,
        run_a=first,
        run_b=second,
        judge_version=judge_ver,
        created_by=user,
    )
    mismatched_item = PairwiseJudgeItem.objects.create(
        job=mismatched_job,
        example_id=job_items[0].example_id,
        trial_number=1,
        presentation_order="ab",
        snapshot={"input": {"question": "2+2?"}, "output_a": "a", "output_b": "b"},
    )
    service.execute_item(mismatched_item.id)
    mismatched_item.refresh_from_db()
    assert mismatched_item.status == "failed"
    assert mismatched_item.error == "scope_unavailable"
