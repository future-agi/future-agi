"""Run Epoch from any import's review reuses the Error Feed issue's job: one
AgentFixIssueJob linked to the import, the same baseline run and launch. The
issue path stays as test_agent_fix_issue pins it. The review, on a built
environment, says what blocks Run Epoch and how the import's epoch ended."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import (
    AgentFixIssueJob,
    AgentFixRun,
    EvidenceImportCase,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix_issue import IssueJobPhase
from simulate.selectors import agent_fix_issue as reads
from simulate.selectors.agent_fix import launch_blocker
from simulate.services import agent_fix_issue as jobs
from simulate.services.evidence_import import add_to_suite
from simulate.services.harness_versioning import drafts
from simulate.services.hosted_harness import DELETE_CANCEL_REASON, HostedHarnessError
from simulate.tests.test_agent_fix_api import entitled as entitled
from simulate.tests.test_agent_fix_issue import LAUNCH, _drafted, _import
from simulate.tests.test_agent_fix_issue import boundaries as boundaries
from simulate.tests.test_agent_fix_issue import issues_entitled as issues_entitled
from simulate.tests.test_agent_fix_issue import project as project
from simulate.tests.test_agent_fix_issue import source_run as source_run
from simulate.tests.test_agent_fix_services import (
    _receipts,
)
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_evidence_import_api import ENVIRONMENTS
from simulate.tests.test_harness_amend_archive import NAMES
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_record import _authoring
from tfc.ee_gating import EEFeature, FeatureUnavailable

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def environments_entitled():
    with patch("simulate.views.harness_environment.check_ee_feature") as gate:
        yield gate


def _reviewed(environment, project, *, statuses=("pending",)):
    """A session import with no issue; its first case drafted."""
    made = _import(
        environment,
        None,
        [str(uuid.uuid4()) for _ in statuses],
        project=project,
        kind="session",
    )
    cases = list(made.cases.order_by("position"))
    for case, status in zip(cases, statuses, strict=True):
        if status != "pending":
            EvidenceImportCase.objects.filter(id=case.id).update(status=status)
    return made, _drafted(environment, cases[0])


def test_a_run_epoch_from_an_import_makes_one_job_linked_to_it(
    environment, project, user, boundaries, django_capture_on_commit_callbacks
):
    made, case = _reviewed(environment, project)

    with django_capture_on_commit_callbacks(execute=True):
        job = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )

    [only] = AgentFixIssueJob.no_workspace_objects.all()
    assert only.id == job.id
    assert only.evidence_import_id == made.id
    assert only.sample == []
    assert made.source_issue_id is None
    assert reads.issue_job_phase(only) == IssueJobPhase.MEASURING
    assert EvidenceImportCase.objects.get(id=case.id).status == "added"
    boundaries.dispatch.assert_called_once()
    boundaries.workflow.assert_called_once_with(str(job.id))


def test_run_epoch_waits_for_drafting_and_keeps_no_job(
    environment, project, user, django_capture_on_commit_callbacks
):
    made, case = _reviewed(environment, project, statuses=("pending", "queued"))

    with (
        patch.object(jobs, "check_tree") as check,
        pytest.raises(HostedHarnessError) as refused,
    ):
        jobs.run_import_epoch(made, case_ids=[str(case.id)], launch=LAUNCH, user=user)

    assert refused.value.code == "evidence_drafting_busy"
    check.assert_not_called()
    assert not AgentFixIssueJob.no_workspace_objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "change",
    [{"deleted": True}, {"cancel_reason": DELETE_CANCEL_REASON}],
    ids=["deleted", "deleting"],
)
def test_environment_deleted_after_import_checks_refuses_without_a_tree_read(
    environment, project, user, change
):
    made, case = _reviewed(environment, project)
    preflight = jobs._check_baseline_tree

    def delete_before_preflight(*args):
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(**change)
        return preflight(*args)

    with (
        patch.object(jobs, "_check_baseline_tree", side_effect=delete_before_preflight),
        patch.object(jobs, "check_tree") as check,
        pytest.raises(HostedHarnessError) as refused,
    ):
        jobs.run_import_epoch(made, case_ids=[str(case.id)], launch=LAUNCH, user=user)

    assert (refused.value.code, refused.value.status_code) == (
        "environment_not_found",
        404,
    )
    check.assert_not_called()
    assert not AgentFixIssueJob.no_workspace_objects.exists()


def test_the_epoch_launches_from_the_imports_baseline_with_no_issue(
    environment, project, user, boundaries, temporal, django_capture_on_commit_callbacks
):
    made, case = _reviewed(environment, project)
    with django_capture_on_commit_callbacks(execute=True):
        job = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )
    job.refresh_from_db()
    baseline = job.baseline_run
    _receipts(baseline, {case.scenario_key: {"refunded": False}})
    HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
        state="completed"
    )

    with django_capture_on_commit_callbacks(execute=True):
        assert jobs.advance_issue_job(str(job.id)) is True

    job.refresh_from_db()
    epoch = job.fix_run
    assert epoch.source_run_id == baseline.id
    assert epoch.request["target_scenario_keys"] == [case.scenario_key]
    assert [one["import_id"] for one in epoch.request["evidence"]] == [str(made.id)]
    assert reads.issue_job_phase(job) == IssueJobPhase.LAUNCHED
    temporal.start.assert_called_once_with(str(epoch.id))


def _route(environment, made, tail="review/"):
    return f"{ENVIRONMENTS}/{environment.id}/evidence-imports/{made.id}/{tail}"


def test_unsaved_changes_are_what_the_review_says_blocks_run_epoch(
    environment, project, user, auth_client
):
    made, _case = _reviewed(environment, project)
    before = auth_client.get(_route(environment, made))
    drafts.record_draft(
        environment,
        _authoring([NAMES[0]]),
        origin="manual",
        user=user,
        pieces={"suite"},
    )

    after = auth_client.get(_route(environment, made))

    assert before.status_code == 200, before.content
    assert before.json()["epoch_blocker"] is None
    assert after.status_code == 200, after.content
    assert after.json()["epoch_blocker"]["code"] == "fix_draft_open"


def test_run_epoch_over_http_makes_one_job_of_the_import_and_no_second(
    environment,
    project,
    auth_client,
    boundaries,
    environments_entitled,
    django_capture_on_commit_callbacks,
):
    made, case = _reviewed(environment, project)
    route = _route(environment, made, "run-epoch/")
    body = {
        "case_ids": [str(case.id)],
        "surfaces": ["prompt"],
        "budget_credits": 500,
        "notify_me": True,
    }

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(route, body, format="json")
    again = auth_client.post(route, body, format="json")

    assert response.status_code == 200, response.content
    # The plan gate was asked about Epoch and allowed it.
    assert environments_entitled.call_args.args == (EEFeature.FIX_MY_AGENT,)
    [only] = AgentFixIssueJob.no_workspace_objects.all()
    assert (only.evidence_import_id, only.sample) == (made.id, [])
    assert only.launch["notify_user_ids"] == [str(only.created_by_id)]
    epoch = response.json()["epoch"]
    assert (epoch["state"], epoch["job_id"]) == ("measuring", str(only.id))
    boundaries.workflow.assert_called_once_with(str(only.id))
    assert again.status_code == 409, again.content
    assert AgentFixIssueJob.no_workspace_objects.count() == 1


def test_run_epoch_over_http_refuses_a_budget_from_a_page_that_counts_old_credits(
    environment,
    project,
    auth_client,
    boundaries,
    django_capture_on_commit_callbacks,
):
    """A browser sends Origin; the current page also names its credit unit."""
    made, case = _reviewed(environment, project)

    def run(budget_credits, **headers):
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(
                _route(environment, made, "run-epoch/"),
                {
                    "case_ids": [str(case.id)],
                    "surfaces": ["prompt"],
                    "budget_credits": budget_credits,
                },
                format="json",
                HTTP_ORIGIN="https://app.example.com",
                **headers,
            )

    refused = run(500)
    assert refused.status_code == 422, refused.content
    assert refused.json()["error"] == "fix_budget_page_outdated"
    assert "Reload the page" in refused.json()["message"]
    assert not AgentFixIssueJob.no_workspace_objects.exists()
    assert EvidenceImportCase.objects.get(id=case.id).status == "drafted"
    boundaries.dispatch.assert_not_called()

    started = run(15, HTTP_X_FI_CREDIT_UNIT="usd_1")
    assert started.status_code == 200, started.content
    [only] = AgentFixIssueJob.no_workspace_objects.all()
    assert only.launch["budget_credits"] == 15


def test_run_epoch_over_http_without_the_plan_feature_starts_nothing(
    environment,
    project,
    auth_client,
    boundaries,
    environments_entitled,
    django_capture_on_commit_callbacks,
):
    environments_entitled.side_effect = FeatureUnavailable(EEFeature.FIX_MY_AGENT)
    made, case = _reviewed(environment, project)
    runs_before = HostedHarnessJob.no_workspace_objects.count()
    body = {"case_ids": [str(case.id)], "surfaces": ["prompt"], "budget_credits": 500}

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            _route(environment, made, "run-epoch/"), body, format="json"
        )

    assert response.status_code == 402, response.content
    assert response.json()["error"]["code"] == "ENTITLEMENT_DENIED"
    assert environments_entitled.call_args.args == (EEFeature.FIX_MY_AGENT,)
    assert environments_entitled.call_args.kwargs == {
        "org_id": str(environment.organization_id)
    }
    assert not AgentFixIssueJob.no_workspace_objects.exists()
    assert HostedHarnessJob.no_workspace_objects.count() == runs_before
    assert EvidenceImportCase.objects.get(id=case.id).status == "drafted"
    boundaries.dispatch.assert_not_called()
    boundaries.workflow.assert_not_called()


@pytest.mark.parametrize(
    ("ending", "waited"),
    [("issue_epoch_timed_out", jobs._BASELINE_PATIENCE), ("usage_limit", None)],
    ids=["timeout", "refusal"],
)
def test_the_review_shows_how_an_imports_epoch_ended(
    environment,
    project,
    user,
    auth_client,
    django_capture_on_commit_callbacks,
    ending,
    waited,
):
    made, case = _reviewed(environment, project)
    with django_capture_on_commit_callbacks(execute=True):
        job = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )
    job.refresh_from_db()
    _receipts(job.baseline_run, {case.scenario_key: {"refunded": False}})
    finished = {"state": "completed"}
    if waited is not None:
        finished["created_at"] = timezone.now() - waited - timedelta(minutes=1)
    HostedHarnessJob.no_workspace_objects.filter(id=job.baseline_run_id).update(
        **finished
    )

    with patch(
        "simulate.services.agent_fix_issue.launch_fix_run",
        side_effect=HostedHarnessError(ending, "Refused", status_code=402),
    ):
        assert jobs.advance_issue_job(str(job.id)) is True
    response = auth_client.get(_route(environment, made))

    assert response.status_code == 200, response.content
    epoch = response.json()["epoch"]
    assert (epoch["state"], epoch["job_id"]) == ("ended", str(job.id))
    assert epoch["ending"]["code"] == ending
    assert epoch["fix_run_id"] is None


def test_a_second_run_epoch_is_refused_while_the_imports_job_is_open(
    environment, project, user, django_capture_on_commit_callbacks
):
    made, case = _reviewed(environment, project, statuses=("pending", "pending"))
    spare = _drafted(environment, made.cases.order_by("position")[1])
    with django_capture_on_commit_callbacks(execute=True):
        jobs.run_import_epoch(made, case_ids=[str(case.id)], launch=LAUNCH, user=user)

    with pytest.raises(HostedHarnessError) as refused:
        jobs.run_import_epoch(made, case_ids=[str(spare.id)], launch=LAUNCH, user=user)

    assert refused.value.code == "evidence_import_in_epoch"
    assert AgentFixIssueJob.no_workspace_objects.count() == 1


def test_run_epoch_after_a_timed_out_epoch_makes_a_second_job_of_the_import(
    environment,
    project,
    user,
    auth_client,
    boundaries,
    django_capture_on_commit_callbacks,
):
    made, case = _reviewed(environment, project)
    with django_capture_on_commit_callbacks(execute=True):
        first = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )
    first.refresh_from_db()
    _receipts(first.baseline_run, {case.scenario_key: {"refunded": False}})
    HostedHarnessJob.no_workspace_objects.filter(id=first.baseline_run_id).update(
        state="completed",
        created_at=timezone.now() - jobs._BASELINE_PATIENCE - timedelta(minutes=1),
    )
    with django_capture_on_commit_callbacks(execute=True):
        assert jobs.advance_issue_job(str(first.id)) is True
    first.refresh_from_db()
    assert first.ending["code"] == "issue_epoch_timed_out"
    assert first.ending["message"].endswith("Import more evidence, then run Epoch.")
    # Run Epoch discarded the drafts it did not keep, so the review needs a new one.
    extra = EvidenceImportCase.objects.create(
        evidence_import=made, position=9, source_id=str(uuid.uuid4()), status="pending"
    )
    spare = _drafted(environment, extra)

    body = {"case_ids": [str(spare.id)], "surfaces": ["prompt"], "budget_credits": 500}
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            _route(environment, made, "run-epoch/"), body, format="json"
        )

    assert response.status_code == 200, response.content
    assert (
        AgentFixIssueJob.no_workspace_objects.filter(evidence_import=made).count() == 2
    )
    assert response.json()["epoch"]["job_id"] != str(first.id)


def _complete(job, keys, captured):
    """The job's baseline ran its kept scenarios, then the epoch it launched
    finished with a change ready for review."""
    job.refresh_from_db()
    _receipts(job.baseline_run, {key: {"refunded": False} for key in keys})
    HostedHarnessJob.no_workspace_objects.filter(id=job.baseline_run_id).update(
        state="completed"
    )
    with captured(execute=True):
        assert jobs.advance_issue_job(str(job.id)) is True
    job.refresh_from_db()
    AgentFixRun.no_workspace_objects.filter(id=job.fix_run_id).update(
        state=AgentFixRun.State.READY
    )
    return job


NOTHING_TO_RUN = (
    "Nothing in this import is left to run. Import more evidence, then run Epoch."
)


def test_after_a_completed_epoch_the_review_says_to_import_more_evidence(
    environment,
    project,
    user,
    auth_client,
    boundaries,
    temporal,
    django_capture_on_commit_callbacks,
):
    made, case = _reviewed(environment, project, statuses=("pending", "pending"))
    left_out = made.cases.order_by("position")[1]
    with django_capture_on_commit_callbacks(execute=True):
        first = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )
    first = _complete(first, [case.scenario_key], django_capture_on_commit_callbacks)

    review = auth_client.get(_route(environment, made))
    body = {"case_ids": [str(case.id)], "surfaces": ["prompt"], "budget_credits": 500}
    with patch.object(jobs, "check_tree") as check:
        again = auth_client.post(
            _route(environment, made, "run-epoch/"), body, format="json"
        )
    check.assert_not_called()

    assert review.status_code == 200, review.content
    shown = review.json()
    assert (shown["epoch"]["state"], shown["epoch"]["fix_run_id"]) == (
        "launched",
        str(first.fix_run_id),
    )
    # The kept case joined the suite; Run Epoch discarded the one left out.
    assert {one["id"]: one["status"] for one in shown["cases"]} == {
        str(case.id): "added",
        str(left_out.id): "discarded",
    }
    assert shown["epoch_blocker"] == {
        "code": "evidence_nothing_to_run",
        "message": NOTHING_TO_RUN,
    }
    assert again.status_code == 409, again.content
    assert (again.json()["error"], again.json()["message"]) == (
        "evidence_nothing_to_run",
        NOTHING_TO_RUN,
    )
    assert (
        AgentFixIssueJob.no_workspace_objects.filter(evidence_import=made).count() == 1
    )


def test_a_kept_repeat_runs_again_in_a_second_epoch_after_a_completed_one(
    environment,
    project,
    user,
    auth_client,
    boundaries,
    temporal,
    django_capture_on_commit_callbacks,
):
    """A repeat of a scenario the suite holds stays runnable after the Epoch it
    ran in: a second Run Epoch from the same import runs it again."""
    made, case = _reviewed(environment, project, statuses=("pending",) * 3)
    earlier, repeat = made.cases.order_by("position")[1:]
    earlier = _drafted(environment, earlier)
    # Saved to the suite as an earlier Epoch's add saves it.
    add_to_suite(
        made,
        [str(earlier.id)],
        expected={},
        idempotency_key="e",
        user=user,
        for_agent_fix=True,
    )
    EvidenceImportCase.objects.filter(id=repeat.id).update(
        status="duplicate", duplicate_of=earlier
    )
    with django_capture_on_commit_callbacks(execute=True):
        first = jobs.run_import_epoch(
            made, case_ids=[str(case.id), str(repeat.id)], launch=LAUNCH, user=user
        )
    _complete(
        first,
        [case.scenario_key, earlier.scenario_key],
        django_capture_on_commit_callbacks,
    )

    review = auth_client.get(_route(environment, made))
    body = {"case_ids": [str(repeat.id)], "surfaces": ["prompt"], "budget_credits": 500}
    with django_capture_on_commit_callbacks(execute=True):
        again = auth_client.post(
            _route(environment, made, "run-epoch/"), body, format="json"
        )

    assert review.json()["epoch_blocker"] is None
    assert again.status_code == 200, again.content
    second = AgentFixIssueJob.no_workspace_objects.get(
        id=again.json()["epoch"]["job_id"]
    )
    assert second.id != first.id
    assert second.baseline_run_id not in (None, first.baseline_run_id)
    assert EvidenceImportCase.objects.get(id=repeat.id).status == "duplicate"


def test_an_import_whose_baseline_did_not_finish_says_to_import_more_evidence(
    environment, project, user, boundaries, django_capture_on_commit_callbacks
):
    made, case = _reviewed(environment, project)
    with django_capture_on_commit_callbacks(execute=True):
        job = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )
    HostedHarnessJob.no_workspace_objects.filter(id=job.baseline_run_id).update(
        state="failed"
    )

    with django_capture_on_commit_callbacks(execute=True):
        assert jobs.advance_issue_job(str(job.id)) is True

    job.refresh_from_db()
    assert job.ending["code"] == "issue_epoch_baseline_failed"
    assert job.ending["message"].endswith("Import more evidence, then run Epoch.")


def test_an_import_whose_epoch_could_not_be_scheduled_says_to_import_more(
    environment, project, user, boundaries, django_capture_on_commit_callbacks
):
    boundaries.workflow.side_effect = RuntimeError("no workflow")
    made, case = _reviewed(environment, project)
    with django_capture_on_commit_callbacks(execute=True):
        job = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )

    job.refresh_from_db()
    assert job.ending["code"] == "issue_epoch_dispatch_failed"
    assert job.ending["message"].endswith("Import more evidence, then run Epoch.")


def test_an_issues_endings_still_say_run_epoch_again():
    from types import SimpleNamespace

    job = SimpleNamespace(evidence_import=SimpleNamespace(source_issue_id="issue"))

    assert jobs._baseline_failed(job).message.endswith(" Run Epoch again.")
    assert jobs._again(job) == "Run Epoch again."


def test_a_stale_draft_waits_to_be_drafted_again_and_nothing_is_discarded(
    environment, project, user, boundaries
):
    made, case = _reviewed(environment, project, statuses=("pending",) * 3)
    waiting, blocked = made.cases.order_by("position")[1:]
    EvidenceImportCase.objects.filter(id=blocked.id).update(status="blocked")
    # The environment changed after the case was drafted.
    EvidenceImportCase.objects.filter(id=case.id).update(environment_hash="0" * 64)

    with pytest.raises(HostedHarnessError) as refused:
        jobs.run_import_epoch(made, case_ids=[str(case.id)], launch=LAUNCH, user=user)

    assert (refused.value.code, refused.value.status_code) == (
        "evidence_draft_stale",
        409,
    )
    assert not AgentFixIssueJob.no_workspace_objects.exists()
    statuses = dict(made.cases.values_list("id", "status"))
    assert statuses == {
        case.id: "pending",
        waiting.id: "pending",
        blocked.id: "blocked",
    }
    redraft = EvidenceImportCase.objects.get(id=case.id)
    assert (redraft.scenario_key, redraft.scenario_name, redraft.environment_hash) == (
        "",
        "",
        "",
    )
    boundaries.dispatch.assert_not_called()


def test_an_imports_starting_epoch_blocks_others_without_naming_an_issue(
    environment,
    project,
    user,
    boundaries,
    source_run,
    django_capture_on_commit_callbacks,
):
    made, case = _reviewed(environment, project)
    with django_capture_on_commit_callbacks(execute=True):
        job = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )

    refused = jobs._active_epoch_refusal(environment)
    blocked = launch_blocker(source_run)

    assert refused is not None and refused.code == "issue_epoch_measuring"
    assert refused.message == (
        "An epoch is starting in this environment. Wait for it to start."
    )
    # No issue page to link: no cluster_id, not even a null one.
    assert refused.details == {"job_id": str(job.id)}
    assert blocked is not None and blocked.code == "issue_epoch_measuring"
    assert "issue" not in blocked.message
    assert blocked.details is None


def test_an_import_epoch_reports_from_issue_false_over_http(
    environment,
    project,
    user,
    auth_client,
    boundaries,
    temporal,
    entitled,
    django_capture_on_commit_callbacks,
):
    """An epoch launched from a non-issue evidence import reuses AgentFixIssueJob
    with source_issue=None and sample=[]; it must not serialize as from a deleted issue."""
    made, case = _reviewed(environment, project)
    with django_capture_on_commit_callbacks(execute=True):
        job = jobs.run_import_epoch(
            made, case_ids=[str(case.id)], launch=LAUNCH, user=user
        )
    job = _complete(job, [case.scenario_key], django_capture_on_commit_callbacks)

    response = auth_client.get(f"/simulate/api/agent-fix-runs/{job.fix_run_id}/")

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["issue"] is None
    assert body["from_issue"] is False
