"""Per-scenario recent runs rollup and trials-by-run detail over existing run/call tables."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.models import (
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
)
from simulate.models import TestExecution as Execution
from simulate.models.test_execution import CallExecution
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_scenario_archive_api import _save
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_drafts import _amend
from simulate.tests.test_harness_versioning_drafts import (  # noqa: F401 - fixture
    versioning_on as versioning_on,
)
from simulate.tests.test_harness_versioning_rollback import _built

pytestmark = pytest.mark.django_db
JOBS_BASE = "/simulate/api/harness-jobs"
ENVS_BASE = "/simulate/api/harness-environments"


def _complete_run(
    environment,
    outcomes_by_key: dict[str, list[str | tuple[str, bool]]],
    *,
    key: str,
    completed_at=None,
    state: str = HostedHarnessJob.State.COMPLETED,
    exec_status: str = Execution.ExecutionStatus.COMPLETED,
):
    """Create a hosted run and its trial CallExecutions directly in DB."""
    when = completed_at or timezone.now()
    trials = max(len(values) for values in outcomes_by_key.values())
    run_test = environment.run_test
    if run_test is None:
        run_test = RunTest.no_workspace_objects.create(
            name=f"rt-{key}",
            organization=environment.organization,
            workspace=environment.workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            run_test=run_test
        )
        environment.refresh_from_db()

    execution = Execution.no_workspace_objects.create(
        run_test=run_test,
        agent_version=environment.agent_version,
        status=exec_status,
        trials=trials,
        started_at=when,
        completed_at=when
        if exec_status == Execution.ExecutionStatus.COMPLETED
        else None,
    )
    Execution.no_workspace_objects.filter(id=execution.id).update(created_at=when)

    run = HostedHarnessJob.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        run_test=run_test,
        test_execution=execution,
        agent_version=environment.agent_version,
        environment_version=environment.environment_version,
        suite_version=environment.suite_version,
        run_id=uuid.uuid4(),
        idempotency_key=f"test-run-{environment.id}-{key}",
        request_digest="sha256:test",
        schema_version="1",
        payload={},
        state=state,
        seed=1,
        scenario_count=len(outcomes_by_key),
        artifact_level="minimal",
        max_artifact_bytes=1024,
        deadline_at=when + timedelta(hours=1),
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        created_at=when, updated_at=when
    )

    rows_by_key = {
        row.scenario_key: row
        for row in HostedHarnessScenario.no_workspace_objects.filter(
            job=environment, scenario_key__in=list(outcomes_by_key)
        )
    }
    for scenario_key, specs in outcomes_by_key.items():
        source_scenario = rows_by_key[scenario_key]
        scenario_obj = source_scenario.scenario
        if scenario_obj is None:
            scenario_obj = Scenarios.no_workspace_objects.create(
                name=scenario_key,
                source="hosted-test",
                organization=environment.organization,
                workspace=environment.workspace,
            )
            HostedHarnessScenario.no_workspace_objects.filter(
                id=source_scenario.id
            ).update(scenario=scenario_obj)
            source_scenario.scenario = scenario_obj
        for trial_index, spec in enumerate(specs, start=1):
            if isinstance(spec, tuple):
                outcome, comparable = spec
            else:
                outcome, comparable = spec, True
            metadata = {
                "harness_scenario_key": scenario_key,
                "harness_outcome_status": outcome,
            }
            if not comparable:
                metadata[TRIAL_STATE_KEY] = {"start": {"state": "differs"}}
            call = CallExecution.no_workspace_objects.create(
                test_execution=execution,
                scenario=scenario_obj,
                status="completed",
                call_metadata=metadata,
            )
            HostedHarnessExecution.no_workspace_objects.create(
                job=run,
                source_scenario=source_scenario,
                execution_key=f"{scenario_key}:{trial_index}",
                trial_index=trial_index,
                call_execution=call,
            )
    run.refresh_from_db()
    return run


def test_list_scenarios_includes_last_three_recent_runs_with_flaky_and_stale(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "rr-list")
    first, second = _key(NAMES[0]), _key(NAMES[1])
    base = timezone.now() - timedelta(hours=5)

    # 4 completed runs for `first`: oldest should be dropped (limit 3), newest first.
    _complete_run(
        environment,
        {first: ["passed"]},
        key="r1",
        completed_at=base + timedelta(minutes=10),
    )
    _complete_run(
        environment,
        {first: ["failed", "failed"], second: ["passed", "passed"]},
        key="r2",
        completed_at=base + timedelta(minutes=20),
    )
    _complete_run(
        environment,
        {first: ["passed", "failed"]},
        key="r3",
        completed_at=base + timedelta(minutes=30),
    )
    # Amend ONLY `first` and save -> r1/r2/r3 become stale for `first`, NOT for `second`!
    _amend(auth_client, environment, NAMES[0], "tests", "updated check wording")
    _save(environment, user, key="save-v2")
    environment.refresh_from_db()

    _complete_run(
        environment,
        {first: ["passed", ("failed", False)]},
        key="r4",
        completed_at=base + timedelta(minutes=40),
    )
    # In-progress run and validation job must be ignored.
    _complete_run(
        environment,
        {first: ["failed"]},
        key="r-running",
        completed_at=base + timedelta(minutes=50),
        state=HostedHarnessJob.State.RUNNING,
        exec_status=Execution.ExecutionStatus.RUNNING,
    )

    response = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/", {"group_by": ""}
    )
    assert response.status_code == 200, response.content
    rows = {row["scenario_key"]: row for row in response.json()["results"]}

    first_runs = rows[first]["recent_runs"]
    assert len(first_runs) == 3
    # r4 (non-comparable fail ignored -> passed, current suite -> not stale),
    # r3 (mixed -> flaky, old digest -> stale),
    # r2 (all fail -> failed, old digest -> stale).
    assert [one["outcome"] for one in first_runs] == ["passed", "flaky", "failed"]
    assert [one["stale"] for one in first_runs] == [False, True, True]
    assert first_runs[0]["passed_trials"] == 1
    assert first_runs[0]["failed_trials"] == 0
    assert (
        first_runs[0]["suite_version_label"]
        == f"v{environment.suite_version.version_number}"
    )
    assert first_runs[1]["passed_trials"] == 1
    assert first_runs[1]["failed_trials"] == 1
    assert first_runs[1]["total_trials"] == 2

    # `second` was untouched by save-v2, so its r2 run is NOT stale!
    second_runs = rows[second]["recent_runs"]
    assert len(second_runs) == 1
    assert second_runs[0]["outcome"] == "passed"
    assert second_runs[0]["stale"] is False


def test_recent_runs_queries_are_bounded_with_no_n_plus_one(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "rr-scale")
    keys = [_key(name) for name in NAMES[:2]]
    _complete_run(
        environment,
        {key: ["passed", "failed"] for key in keys},
        key="r-scale-1",
    )

    with CaptureQueriesContext(connection) as queries:
        response = auth_client.get(
            f"{JOBS_BASE}/{environment.id}/scenarios/", {"group_by": ""}
        )
    assert response.status_code == 200, response.content

    call_table = CallExecution._meta.db_table
    call_reads = [
        query["sql"]
        for query in queries.captured_queries
        if f'FROM "{call_table}"' in query["sql"]
    ]
    # Bounded: 1 query for page recent_runs (+ at most 1 for must_pass_summary when must_pass cases exist).
    assert len(call_reads) <= 2


def test_scenario_runs_detail_returns_per_trial_breakdown_and_pagination(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "rr-detail")
    first = _key(NAMES[0])
    base = timezone.now() - timedelta(hours=2)

    _complete_run(
        environment,
        {first: ["failed"]},
        key="d1",
        completed_at=base + timedelta(minutes=10),
    )
    _complete_run(
        environment,
        {first: ["inconclusive"]},
        key="d2",
        completed_at=base + timedelta(minutes=20),
    )
    _complete_run(
        environment,
        {first: ["passed", ("failed", False)]},
        key="d3",
        completed_at=base + timedelta(minutes=30),
    )

    response = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/{first}/runs/",
        {"limit": 2},
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["scenario_key"] == first
    assert body["truncated"] is True
    assert len(body["runs"]) == 2
    assert [one["outcome"] for one in body["runs"]] == ["passed", "inconclusive"]
    assert len(body["runs"][0]["trials"]) == 2
    assert [
        (trial["trial_index"], trial["outcome"], trial["comparable"])
        for trial in body["runs"][0]["trials"]
    ] == [(1, "passed", True), (2, "failed", False)]


def test_scenario_runs_detail_rejects_unknown_key_and_invalid_limit(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "rr-invalid")
    first = _key(NAMES[0])

    missing = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/no-such-case/runs/"
    )
    assert missing.status_code == 404

    too_many = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/{first}/runs/", {"limit": 100}
    )
    assert too_many.status_code == 400


def test_null_completed_at_ranks_after_dated_completed_runs(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "rr-nulls-last")
    first = _key(NAMES[0])
    dated = _complete_run(
        environment,
        {first: ["passed"]},
        key="dated-1",
        completed_at=timezone.now() - timedelta(minutes=10),
    )
    undated = _complete_run(
        environment,
        {first: ["failed"]},
        key="undated-1",
        completed_at=timezone.now(),
    )
    Execution.no_workspace_objects.filter(id=undated.test_execution_id).update(
        completed_at=None
    )

    response = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/{first}/runs/", {"limit": 5}
    )
    assert response.status_code == 200, response.content
    returned = response.json()["runs"]
    assert [one["test_execution_id"] for one in returned] == [
        str(dated.test_execution_id),
        str(undated.test_execution_id),
    ]


def test_recent_runs_and_detail_handle_environment_without_run_test(
    user, workspace, storage, auth_client
):
    from simulate.selectors.harness_scenario_runs import recent_runs_by_scenario

    environment = _built(user, workspace, "rr-no-runtest")
    first = _key(NAMES[0])
    environment.run_test = None
    environment.save(update_fields=["run_test"])

    assert recent_runs_by_scenario(environment, [first]) == {first: []}

    response = auth_client.get(f"{ENVS_BASE}/{environment.id}/scenarios/{first}/runs/")
    assert response.status_code == 200, response.content
    assert response.json() == {
        "scenario_key": first,
        "runs": [],
        "truncated": False,
    }


def test_scenario_runs_rejects_foreign_suite_version_id_and_accepts_own_version(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "rr-tenant-own")
    other = _built(user, workspace, "rr-tenant-other")
    first = _key(NAMES[0])
    v1_id = environment.suite_version_id

    _complete_run(
        environment,
        {first: ["passed"]},
        key="tenant-r1",
    )
    _amend(auth_client, environment, NAMES[0], "tests", "changed in v2")
    _save(environment, user, key="tenant-v2")
    environment.refresh_from_db()

    foreign = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/{first}/runs/",
        {"suite_version_id": str(other.suite_version_id)},
    )
    assert foreign.status_code == 404
    assert foreign.json()["error"] == "version_not_found"

    against_v1 = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/{first}/runs/",
        {"suite_version_id": str(v1_id)},
    )
    assert against_v1.status_code == 200, against_v1.content
    assert against_v1.json()["runs"][0]["stale"] is False

    against_v2 = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/{first}/runs/",
        {"suite_version_id": str(environment.suite_version_id)},
    )
    assert against_v2.status_code == 200, against_v2.content
    assert against_v2.json()["runs"][0]["stale"] is True


def test_list_and_drawer_agree_on_zero_trial_run(user, workspace, storage):
    from unittest.mock import patch

    from simulate.selectors import harness_scenario_runs as runs_selector

    environment = _built(user, workspace, "rr-zero-trial")
    first = _key(NAMES[0])
    _complete_run(environment, {first: ["passed"]}, key="zero-t1")

    real_trial_calls = runs_selector.trial_calls_queryset
    with patch.object(
        runs_selector,
        "trial_calls_queryset",
        side_effect=lambda run_ids_by_test: real_trial_calls(run_ids_by_test).none(),
    ):
        listed = runs_selector.recent_runs_by_scenario(environment, [first])[first]
        detail = runs_selector.scenario_run_history(environment, first)["runs"]

    assert len(listed) == 1 and len(detail) == 1
    assert listed[0]["outcome"] == runs_selector.ScenarioRunOutcome.INCONCLUSIVE
    assert listed[0]["total_trials"] == 0
    assert detail[0]["outcome"] == runs_selector.ScenarioRunOutcome.INCONCLUSIVE
    assert detail[0]["total_trials"] == 0
    assert detail[0]["trials"] == []


def test_scenario_runs_on_design_environment_with_zero_runs_returns_200_empty_runs(
    organization, workspace, auth_client
):
    from simulate.services import harness_designs as designs
    from simulate.services.hosted_harness import create_hosted_job

    payload = designs.design_payload(
        organization,
        name="OCR Invoice Design",
        requirements="Extract totals from scanned invoices.",
        modality="ocr_document",
    )
    design_job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"design-runs-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    design_job.state = HostedHarnessJob.State.COMPLETED
    design_job.save(update_fields=["state"])

    HostedHarnessScenario.no_workspace_objects.create(
        job=design_job,
        scenario_key="test.invoice.0",
        name="Invoice 0",
    )

    response = auth_client.get(
        f"{ENVS_BASE}/{design_job.id}/scenarios/test.invoice.0/runs/"
    )
    assert response.status_code == 200, response.content
    assert response.json() == {
        "scenario_key": "test.invoice.0",
        "runs": [],
        "truncated": False,
    }

    missing = auth_client.get(
        f"{ENVS_BASE}/{design_job.id}/scenarios/does-not-exist/runs/"
    )
    assert missing.status_code == 404
