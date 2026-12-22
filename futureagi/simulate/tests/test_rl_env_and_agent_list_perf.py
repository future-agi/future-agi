"""Regression tests for RL environment list, agent overview/detail, and RL ready-suite query bounds and parity."""

from __future__ import annotations

import uuid
from datetime import timedelta
from statistics import median
from time import perf_counter
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from model_hub.models.evals_metric import EvalTemplate
from simulate.constants.harness_environment import ADAPTATION_APPROVAL_PREFIX
from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.models import (
    CallExecution,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessConversation,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.services import harness_environment, rl_sessions
from simulate.services.harness_environment import listed_status_counts, status_counts
from simulate.services.run_reliability_v3 import scenario_ref
from simulate.services.run_results_v3_queries import (
    _environment_error,
    run_calls_queryset,
)
from simulate.services.run_results_v3_scan import scan_run_verdicts
from simulate.services.run_results_v3_scoring import live_eval_specs_by_run_test
from simulate.tests.test_agent_overview_api import (
    AGENTS,
    _agent,
    _environment,
    _register,
    _run_of,
)
from simulate.tests.test_harness_environment_list_filters import _get, _payload, _set

pytestmark = pytest.mark.django_db


def _eval_config(
    run_test: RunTest,
    organization,
    name: str,
    *,
    required: bool = False,
    output_type: str = "deterministic",
    threshold: float = 0.7,
) -> SimulateEvalConfig:
    template = EvalTemplate.objects.create(
        name=name,
        organization=organization,
        output_type_normalized=output_type,
        pass_threshold=threshold,
        choice_scores={"safe": 1.0},
    )
    config = {"required": True} if required else {}
    return SimulateEvalConfig.objects.create(
        name=name,
        run_test=run_test,
        eval_template=template,
        config=config,
    )


def _sql_reference_rollup(execution: TestExecution, *, exclude_call_ids=None):
    """Reference verdict totals computed from the single-run SQL read model."""
    from collections import Counter

    from simulate.services.run_reliability_v3 import (
        rollup_trial_outcome,
        run_ended,
        scenario_counts,
        scenario_result,
        stopped_skip_expression,
        trial_pass_from,
    )

    calls_qs = run_calls_queryset(execution).annotate(
        result_environment_error=_environment_error(),
        result_stopped_skip=stopped_skip_expression(),
        result_scenario_ref=scenario_ref(),
    )
    if exclude_call_ids:
        calls_qs = calls_qs.exclude(id__in=exclude_call_ids)
    call_rows = list(
        calls_qs.values(
            "result_outcome",
            "result_environment_error",
            "result_stopped_skip",
            "result_scenario_ref",
            "call_metadata",
        )
    )
    all_outcomes: Counter[str] = Counter()
    comparable: Counter[str] = Counter()
    not_comparable = 0
    env_errors = 0
    by_scenario: dict[str, list[str]] = {}
    by_scenario_rollup: dict[str, list[str]] = {}
    for row in call_rows:
        outcome = row["result_outcome"]
        is_env_error = bool(row["result_environment_error"])
        all_outcomes[outcome] += 1
        if is_env_error:
            env_errors += 1
        meta = row["call_metadata"] if isinstance(row["call_metadata"], dict) else {}
        trial_state = meta.get(TRIAL_STATE_KEY)
        start = trial_state.get("start") if isinstance(trial_state, dict) else None
        start_state = start.get("state") if isinstance(start, dict) else None
        if start_state in ("differs", "unknown"):
            not_comparable += 1
        else:
            comparable[outcome] += 1
        ref = str(row["result_scenario_ref"])
        by_scenario.setdefault(ref, []).append(outcome)
        by_scenario_rollup.setdefault(ref, []).append(
            rollup_trial_outcome(
                outcome,
                environment_error=is_env_error,
                stopped_skip=bool(row["result_stopped_skip"]),
            )
        )

    passed = all_outcomes["passed"]
    graded_failed = all_outcomes["failed"] + max(all_outcomes["error"] - env_errors, 0)
    measured = passed + graded_failed
    return {
        "trial_pass": trial_pass_from(comparable, not_comparable),
        "scenario_outcomes": by_scenario,
        "scenario_rollup_outcomes": by_scenario_rollup,
        "scenario_counts": scenario_counts(
            scenario_result(outcomes, ended=run_ended(execution))
            for outcomes in by_scenario_rollup.values()
        ),
        "graded_passed": passed,
        "graded_measured": measured,
        "graded_pass_rate": round(passed / measured * 100, 2) if measured else None,
    }


def test_scan_run_verdicts_matches_sql_read_model_in_one_bounded_query(
    organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund", source="test", organization=organization, workspace=workspace
    )
    executions: list[TestExecution] = []
    excluded_call_id = None

    for idx in range(5):
        run_test = RunTest.objects.create(
            name=f"Suite {idx}", organization=organization, workspace=workspace
        )
        configs = [
            _eval_config(
                run_test,
                organization,
                f"eval-{idx}-{j}",
                required=(idx == 1 and j == 0),
                output_type="percentage" if j % 2 else "deterministic",
                threshold=0.75,
            )
            for j in range(5)
        ]
        execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
        )
        executions.append(execution)

        job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_test=run_test,
            test_execution=execution,
            name=f"env-{idx}",
            run_id=uuid.uuid4(),
            idempotency_key=uuid.uuid4().hex,
            request_digest=uuid.uuid4().hex,
            schema_version="1.6",
            seed=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            scenario_count=3,
            payload={"source": {"kind": "github"}, "metadata": {}},
        )
        # 1) Passing call via eval_outputs
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            eval_outputs={
                str(configs[0].id): {
                    "status": "completed",
                    "output_type": "Pass/Fail",
                    "output": "Passed",
                },
                str(configs[1].id): {
                    "status": "completed",
                    "output": 0.9,
                },
            },
            call_metadata={"harness_scenario_key": f"sc-{idx}-pass"},
        )
        # 2) Failing call (and on idx == 0 also tested with exclude_call_ids)
        failed_call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            eval_outputs={
                str(configs[0].id): {
                    "status": "completed",
                    "output_type": "Pass/Fail",
                    "output": "Failed",
                },
            },
            call_metadata={"harness_scenario_key": f"sc-{idx}-fail"},
        )
        if idx == 0:
            excluded_call_id = failed_call.id
        # 3) Hosted environment error (excluded from graded denominator)
        env_err_call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            call_metadata={
                "harness_outcome_status": "error",
                "harness_scenario_key": f"sc-{idx}-env-err",
            },
        )
        HostedHarnessScenario.objects.create(
            job=job,
            scenario_key=f"sc-{idx}-env-err",
            call_execution=env_err_call,
        )
        # 4) Agent-domain error (counted against graded denominator)
        agent_err_call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            call_metadata={
                "harness_outcome_status": "error",
                "hosted_harness_receipt": {"failure": {"domain": "agent"}},
                "harness_scenario_key": f"sc-{idx}-agent-err",
            },
        )
        HostedHarnessScenario.objects.create(
            job=job,
            scenario_key=f"sc-{idx}-agent-err",
            call_execution=agent_err_call,
        )
        # 5) Not-comparable trial
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            call_metadata={
                "harness_outcome_status": "passed",
                TRIAL_STATE_KEY: {"start": {"state": "differs"}},
                "harness_scenario_key": f"sc-{idx}-nc",
            },
        )
        # 6) Non-hosted errored call (counted as failed in scenario rollups)
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            call_metadata={"harness_scenario_key": f"sc-{idx}-non-hosted-err"},
        )

    specs = live_eval_specs_by_run_test({e.run_test_id for e in executions})
    with CaptureQueriesContext(connection) as captured:
        rollups = scan_run_verdicts(executions, specs)

    assert len(captured.captured_queries) == 1
    assert len(captured.captured_queries[0]["sql"]) < 4096

    for execution in executions:
        expected = _sql_reference_rollup(execution)
        actual = rollups[execution.id]
        assert actual["trial_pass"] == expected["trial_pass"]
        assert actual["scenario_counts"] == expected["scenario_counts"]
        assert actual["graded_passed"] == expected["graded_passed"]
        assert actual["graded_measured"] == expected["graded_measured"]
        assert actual["graded_pass_rate"] == expected["graded_pass_rate"]
        assert {k: sorted(v) for k, v in actual["scenario_outcomes"].items()} == {
            k: sorted(v) for k, v in expected["scenario_outcomes"].items()
        }
        assert {
            k: sorted(v) for k, v in actual["scenario_rollup_outcomes"].items()
        } == {k: sorted(v) for k, v in expected["scenario_rollup_outcomes"].items()}

    # Verify exclude_call_ids matches the SQL reference too.
    assert excluded_call_id is not None
    filtered = scan_run_verdicts(
        [executions[0]], specs, exclude_call_ids=[excluded_call_id]
    )
    expected_filtered = _sql_reference_rollup(
        executions[0], exclude_call_ids=[excluded_call_id]
    )
    assert filtered[executions[0].id]["trial_pass"] == expected_filtered["trial_pass"]
    assert (
        filtered[executions[0].id]["graded_pass_rate"]
        == expected_filtered["graded_pass_rate"]
    )


def test_scan_run_verdicts_reads_an_eval_whose_input_was_missing_as_the_read_model_does(
    organization, workspace
):
    """A stored missing-input entry carries a reason code: the verdict scan reads it as
    the run's own read model does, not counted as graded, and never fails the scan (the
    environments list reads every run it shows through this scan)."""
    from simulate.utils.processing_outcomes import (
        build_missing_input_eval_output_payload,
    )

    scenario = Scenarios.objects.create(
        name="Refund", source="test", organization=organization, workspace=workspace
    )
    run_test = RunTest.objects.create(
        name="Suite", organization=organization, workspace=workspace
    )
    config = _eval_config(run_test, organization, "eval-input-missing")
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
    )
    passed = {"status": "completed", "output_type": "Pass/Fail", "output": "Passed"}
    missing = build_missing_input_eval_output_payload(
        eval_name=config.name,
        reason="The call had no summary.",
        fields=["summary"],
        output_type="Pass/Fail",
    )
    for key, entry in (("passed", passed), ("missing", missing)):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            eval_outputs={str(config.id): entry},
            call_metadata={"harness_scenario_key": f"sc-{key}"},
        )

    specs = live_eval_specs_by_run_test({run_test.id})
    actual = scan_run_verdicts([execution], specs)[execution.id]

    expected = _sql_reference_rollup(execution)
    assert (actual["graded_passed"], actual["graded_measured"]) == (
        expected["graded_passed"],
        expected["graded_measured"],
    )
    assert actual["graded_passed"] == 1
    assert {k: sorted(v) for k, v in actual["scenario_outcomes"].items()} == {
        k: sorted(v) for k, v in expected["scenario_outcomes"].items()
    }


def test_harness_environments_list_bounds_sql_size_and_skips_verdict_scan_when_warm(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    for minute in range(4):
        env = _set(_environment(agent, minute), state=HostedHarnessJob.State.COMPLETED)
        for j in range(4):
            _eval_config(env.run_test, organization, f"env-eval-{minute}-{j}")
        _register(env, "s1", "s2", minutes=minute)
        _run_of(env, minute + 10, ["s1", "s2"])
        _run_of(env, minute + 20, ["s1", "s2"])

    cache.clear()
    with CaptureQueriesContext(connection) as cold:
        cold_body = _get(auth_client, workspace, limit=10)

    max_cold_sql = max(len(q["sql"]) for q in cold.captured_queries)
    assert max_cold_sql < 25_000, f"Unexpectedly large SQL query ({max_cold_sql} bytes)"

    with CaptureQueriesContext(connection) as warm:
        warm_body = _get(auth_client, workspace, limit=10)

    assert warm_body == cold_body
    verdict_scans = [
        q["sql"] for q in warm.captured_queries if "eval_outputs::text" in q["sql"]
    ]
    assert verdict_scans == [], "Warm environments list should not re-scan eval_outputs"


@pytest.mark.benchmark
def test_environment_list_timing(auth_client, organization, workspace):
    agent = _agent(organization, workspace, "Northwind")
    for minute in range(30):
        job = _environment(agent, minute)
        if minute:
            _set(job, state=HostedHarnessJob.State.COMPLETED)
        else:
            assert job.state == HostedHarnessJob.State.RECEIVED
        _run_of(job, minute + 30, ["s1"])

    expected = _get(auth_client, workspace)["status_counts"]
    assert expected["completed"] == 29 and expected["building"] == 1
    assert sum(expected.values()) == 30
    times = []
    for _ in range(50):
        start = perf_counter()
        body = _get(auth_client, workspace)
        times.append(1000 * (perf_counter() - start))
        assert body["status_counts"] == expected
    print(f"50 calls, median {median(times):.1f} ms, p95 {sorted(times)[47]:.1f} ms")


def test_list_builds_source_predicates_once_with_one_received_job(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    received = _payload(_environment(agent, 0), data="x" * 256_000)
    for minute in range(1, 31):
        _run_of(received, minute, ["s1"])

    def check_page(completed, **params):
        with patch.object(
            harness_environment,
            "_active_source_review_in",
            wraps=harness_environment._active_source_review_in,
        ) as build:
            body = _get(auth_client, workspace, limit=30, **params)

        assert build.call_count <= 5
        counts = body["status_counts"]
        assert counts["building"] == 1
        assert counts["completed"] == completed
        assert sum(counts.values()) == completed + 1
        rows = {row["id"]: row for row in body["results"]}
        assert len(rows) == (1 if params else completed + 1)
        assert rows[str(received.id)]["status"] == "building"
        assert rows[str(received.id)]["runs_count"] == 30

    check_page(0)
    for minute in range(1, 30):
        _set(_environment(agent, minute), state=HostedHarnessJob.State.COMPLETED)
    check_page(29)
    check_page(29, status="building")


def test_status_counts_fast_path_for_terminal_only_and_parity_with_in_flight(
    organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    State = HostedHarnessJob.State
    _set(_environment(agent, 1), state=State.COMPLETED)
    _set(_environment(agent, 2), state=State.COMPLETED)
    _set(_environment(agent, 3), state=State.FAILED)
    _set(_environment(agent, 4), state=State.CANCELED)

    scoped = HostedHarnessJob.no_workspace_objects.filter(
        organization=organization, workspace=workspace, environment__isnull=True
    )
    with (
        CaptureQueriesContext(connection) as terminal_queries,
        patch.object(harness_environment, "_active_source_review_in") as build,
    ):
        terminal_counts, terminal_total = listed_status_counts(scoped)

    build.assert_not_called()
    assert len(terminal_queries.captured_queries) == 1
    (terminal_sql,) = (q["sql"] for q in terminal_queries.captured_queries)
    assert "EXISTS" not in terminal_sql
    assert terminal_sql.count('"payload"') == 1
    assert terminal_total == 4
    assert terminal_counts == status_counts(scoped)
    assert terminal_counts == {
        "reading": 0,
        "reading_sources": 0,
        "applying_sources": 0,
        "source_failed": 0,
        "needs_review": 0,
        "awaiting_approval": 0,
        "needs_input": 0,
        "building": 0,
        "running": 0,
        "completed": 2,
        "failed": 2,
    }

    # Add in-flight states: reading, awaiting_approval (via conversation), building, running.
    _payload(
        _set(
            _environment(agent, 5),
            state=State.RECEIVED,
            current_stage="understanding_agent",
        ),
        metadata={"design_review": {"status": "reading"}},
    )
    awaiting = _payload(
        _set(_environment(agent, 6), state=State.RECEIVED),
        metadata={"adaptation": {"mode": "review"}},
    )
    HostedHarnessConversation.no_workspace_objects.create(
        job=awaiting,
        organization=organization,
        workspace=workspace,
        blocking_input={"prompt": ADAPTATION_APPROVAL_PREFIX},
    )
    _set(_environment(agent, 7), state=State.QUEUED)
    _set(_environment(agent, 8), state=State.RUNNING)

    mixed_counts = status_counts(scoped)
    assert mixed_counts == {
        "reading": 1,
        "reading_sources": 0,
        "applying_sources": 0,
        "source_failed": 0,
        "needs_review": 0,
        "awaiting_approval": 1,
        "needs_input": 0,
        "building": 1,
        "running": 1,
        "completed": 2,
        "failed": 2,
    }
    assert listed_status_counts(scoped) == (mixed_counts, 8)


def test_status_counts_classify_only_the_in_flight_states_present(
    organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    State = HostedHarnessJob.State
    _set(_environment(agent, 1), state=State.COMPLETED)
    _set(_environment(agent, 2), state=State.QUEUED)
    _set(_environment(agent, 3), state=State.PARKED)
    _payload(
        _set(_environment(agent, 4), state=State.PROVISIONING),
        metadata={"adaptation": {"mode": "run"}},
    )
    scoped = HostedHarnessJob.no_workspace_objects.filter(
        organization=organization, workspace=workspace, environment__isnull=True
    )

    with CaptureQueriesContext(connection) as queries:
        counts, total = listed_status_counts(scoped)

    assert len(queries.captured_queries) == 2
    in_flight_sql = queries.captured_queries[1]["sql"]
    assert "'queued'" in in_flight_sql
    for absent in (State.PROVISIONING, State.PARKED, State.RUNNING, State.CLEANING_UP):
        assert f"'{absent.value}'" not in in_flight_sql
    assert total == 4
    assert counts == status_counts(scoped)
    assert counts["building"] == 2
    assert counts["completed"] == 1
    assert counts["awaiting_approval"] == 1


def test_agent_definitions_list_and_detail_query_bounds_and_parity(
    auth_client, organization, workspace
):
    agents = []
    for idx in range(6):
        agent = _agent(organization, workspace, f"PerfAgent-{idx}")
        version = agent.create_version(
            description=f"prompt {idx}", commit_message="v1", status="active"
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type="vapi",
            api_key=f"sk-perf-secret-key-{idx:04d}",
        )
        _environment(agent, idx)
        agents.append(agent)

    # Warm auth/workspace queries
    auth_client.get(AGENTS, {"limit": 1}, HTTP_X_WORKSPACE_ID=str(workspace.id))

    with CaptureQueriesContext(connection) as small_q:
        small = auth_client.get(
            AGENTS, {"limit": 1}, HTTP_X_WORKSPACE_ID=str(workspace.id)
        )
    with CaptureQueriesContext(connection) as large_q:
        large = auth_client.get(
            AGENTS, {"limit": 6}, HTTP_X_WORKSPACE_ID=str(workspace.id)
        )

    assert small.status_code == status.HTTP_200_OK
    assert large.status_code == status.HTTP_200_OK
    assert len(small_q.captured_queries) == len(large_q.captured_queries)

    # Unfiltered list page query must not embed HostedHarnessJob subplans.
    agent_page_queries = [
        q["sql"]
        for q in large_q.captured_queries
        if 'FROM "simulate_agent_definition"' in q["sql"] and "COUNT(*)" not in q["sql"]
    ]
    assert len(agent_page_queries) == 1
    assert "simulate_hosted_harness_job" not in agent_page_queries[0]

    # Detail view prefetches versions + credentials once (no 18-query credential N+1).
    target = agents[0]
    with CaptureQueriesContext(connection) as detail_q:
        detail = auth_client.get(
            f"{AGENTS}{target.id}/", HTTP_X_WORKSPACE_ID=str(workspace.id)
        )

    assert detail.status_code == status.HTTP_200_OK, detail.content
    body = detail.json()
    assert body["id"] == str(target.id)
    assert body["version_count"] == 1
    assert body["active_version"] is not None
    assert body["api_key"] and "0000" in body["api_key"]
    assert body["environment_count"] == 1
    assert len(large.json()["results"][0]["environments"]) == 1

    cred_queries = [
        q["sql"]
        for q in detail_q.captured_queries
        if "simulate_provider_credentials" in q["sql"]
    ]
    assert len(cred_queries) <= 2


def test_rl_ready_suites_projection_and_in_place_manifest_invalidation(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    environment = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "a" * 64,
        name="perf-ready-env",
        object_key="ready/perf-env",
        manifest={"large": "x" * 1024},
    )
    suite = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "b" * 64,
        name="base",
        environment=environment,
        object_key="ready/perf-suite",
        manifest={
            "scenarios": [
                {"key": f"s{i:02d}", "use_case": f"uc{i % 4}"} for i in range(20)
            ]
        },
    )
    HarnessEnvironmentRelease.no_workspace_objects.filter(id=environment.id).update(
        organization=None
    )
    HarnessSuiteRelease.no_workspace_objects.filter(id=suite.id).update(
        organization=None
    )

    with CaptureQueriesContext(connection) as captured:
        suites = list(rl_sessions.ready_suites())

    assert [s.id for s in suites] == [suite.id]
    assert len(captured.captured_queries) == 1
    sql = captured.captured_queries[0]["sql"]
    assert '"simulate_harness_suite_release"."manifest",' not in sql

    first_roster = rl_sessions.release_roster(suites[0])
    assert len(first_roster) == 20

    # Mutate manifest in-place (keeping the same digest and updated_at): cache must not return stale data.
    HarnessSuiteRelease.no_workspace_objects.filter(id=suite.id).update(
        manifest={
            "scenarios": [{"key": f"s{i:02d}", "use_case": "uc0"} for i in range(5)]
        }
    )
    assert list(rl_sessions.ready_suites()) == []
