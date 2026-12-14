"""Tests for voice floor and observed-rate budget estimation and admission."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    HarnessEnvironmentVersion,
    HostedHarnessJob,
    TestExecution,
)
from simulate.pydantic_schemas.agent_fix import FixRequest, Surface
from simulate.selectors.agent_fix import (
    base_usd_per_execution,
    committed_usd,
    effective_usd_per_execution,
    engine_brief,
    observed_usd_per_execution,
    outside_attempt_hold_usd,
    recheck_preview,
    with_spend,
)
from simulate.tests.test_agent_fix_services import (
    _authoring,
    _candidate,
    _check,
    _fix_run,
    _key,
    _refusal,
    _run,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - shared fixtures
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import environment as environment
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_agent_fix_verify import _add_candidate_version
from simulate.tests.test_harness_versioning_backfill import record_authoring  # noqa: F401 - fixture
from simulate.tests.test_harness_versioning_backfill import storage as storage

pytestmark = pytest.mark.django_db

State = AgentFixRun.State
Outcome = AgentFixCandidate.Outcome


def _make_voice_environment(
    env: HostedHarnessJob,
    *,
    mode: str = "connector",
    connector: str = "livekit",
) -> HostedHarnessJob:
    payload = dict(env.payload or {})
    if mode == "connector":
        payload["agent"] = {**(payload.get("agent") or {}), "connector": connector}
        HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(payload=payload)
    elif mode == "design":
        metadata = dict(payload.get("metadata") or {})
        metadata["design"] = {**(metadata.get("design") or {}), "modality": "voice"}
        payload["metadata"] = metadata
        HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(payload=payload)
    elif mode == "version_contract":
        payload["agent"] = {**(payload.get("agent") or {}), "connector": "auto"}
        HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(payload=payload)
        version = HarnessEnvironmentVersion._base_manager.get(
            id=env.environment_version_id
        )
        docs = dict(version.documents or {})
        docs["contract"] = {**(docs.get("contract") or {}), "modality": "voice"}
        HarnessEnvironmentVersion._base_manager.filter(id=version.id).update(
            documents=docs
        )
    env.refresh_from_db()
    return env


def _seed_scenarios(env: HostedHarnessJob, user, count: int) -> list[str]:
    from simulate.tests.test_harness_affected_scenarios import _proved_on

    names = [f"Voice Case {idx}" for idx in range(count)]
    keys = [_key(name) for name in names]
    record_authoring(env, _authoring(names=names), origin="manual", user=user)
    env.refresh_from_db()
    _proved_on(env, env.environment_version)
    return keys


class TestVoiceAndObservedRateBudgetGuard:
    def test_voice_variations_rate_blocks_thirty_case_baselines_on_fifteen_dollar_cap(
        self, environment, user, settings, temporal
    ):
        _make_voice_environment(environment, mode="connector", connector="livekit")
        keys = _seed_scenarios(environment, user, 30)
        source = _run(environment, keys=keys)
        fix_run = _fix_run(source, budget_usd=15.0)

        variations = _check(fix_run, label="variations", keys=keys[:28])
        temporal.start_run.reset_mock()
        HostedHarnessJob.no_workspace_objects.filter(id=variations.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            fix_cost_usd=Decimal("9.7700"),
        )
        TestExecution.objects.filter(id=variations.test_execution_id).update(
            status=TestExecution.ExecutionStatus.COMPLETED
        )

        # Default voice floor ($0.40) blocks 30-case baseline-r3 ($9.77 + $12.00 = $21.77 > $15).
        assert effective_usd_per_execution(fix_run) == Decimal("0.4000")
        assert engine_brief(fix_run).worst_case_usd_per_execution == 0.4
        assert _refusal(_check, fix_run, label="baseline-r3", keys=keys, repeat=3) == (
            "fix_budget_exhausted",
            402,
        )

        # Even if voice floor is set lower ($0.20), observed $9.77/28 = $0.3490/scenario
        # ($9.77 + 30 * $0.3490 = $20.24 > $15) refuses all three baseline repeats.
        settings.AGENT_FIX_VOICE_WORST_CASE_USD_PER_EXECUTION = "0.20"
        assert effective_usd_per_execution(fix_run) == Decimal("0.3490")
        assert engine_brief(fix_run).worst_case_usd_per_execution == 0.349
        for rep in (3, 2, 1):
            assert _refusal(
                _check, fix_run, label=f"baseline-r{rep}", keys=keys, repeat=rep
            ) == ("fix_budget_exhausted", 402)
        temporal.start_run.assert_not_called()
        assert (
            HostedHarnessJob.no_workspace_objects.filter(fix_run=fix_run).count() == 1
        )

    @pytest.mark.parametrize(
        ("mode", "connector"),
        [
            ("connector", "livekit"),
            ("connector", "vapi"),
            ("connector", "retell"),
            ("connector", "phone"),
            ("design", "auto"),
            ("version_contract", "auto"),
        ],
    )
    def test_unseeded_voice_environment_reserves_voice_floor_in_python_and_sql(
        self, environment, source_run, mode, connector
    ):
        _make_voice_environment(environment, mode=mode, connector=connector)
        fix_run = _fix_run(source_run, budget_usd=10.0)
        assert effective_usd_per_execution(fix_run) == Decimal("0.4000")

        check = _check(fix_run, label="baseline-r1", trials=2)
        assert check.fix_run_id == fix_run.id
        expected = Decimal("0.8000")
        assert committed_usd(fix_run) == expected
        row = with_spend(AgentFixRun.no_workspace_objects.filter(id=fix_run.id)).get()
        assert row.committed_usd == expected

    def test_legacy_voice_definition_with_chat_payload_keeps_text_floor(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.05"
        settings.AGENT_FIX_VOICE_WORST_CASE_USD_PER_EXECUTION = "0.40"
        fix_run = _fix_run(source_run)
        assert effective_usd_per_execution(fix_run) == Decimal("0.0500")
        check = _check(fix_run, label="baseline-r1", trials=2)
        row = with_spend(AgentFixRun.no_workspace_objects.filter(id=fix_run.id)).get()
        assert committed_usd(fix_run) == Decimal("0.1000") == row.committed_usd
        assert check.fix_run_id == fix_run.id

    def test_text_agent_uses_observed_source_and_check_rates_unless_floor_higher(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.05"
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            fix_cost_usd=Decimal("0.5000")
        )
        source_run.refresh_from_db()
        fix_run = _fix_run(source_run, budget_usd=5.0)
        candidate = _candidate(fix_run)

        # Source run cost $0.50 / 2 scenarios = $0.25/scenario.
        assert effective_usd_per_execution(fix_run) == Decimal("0.2500")
        first = _check(
            fix_run,
            label="c1-target-r1",
            trials=2,
            version_id=candidate.agent_version_id,
        )
        row = with_spend(AgentFixRun.no_workspace_objects.filter(id=fix_run.id)).get()
        assert committed_usd(fix_run) == Decimal("0.5000") == row.committed_usd

        # Settling c1-target-r1 at $0.80 / 2 scenarios raises observed rate to $0.40.
        HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            fix_cost_usd=Decimal("0.8000"),
        )
        TestExecution.objects.filter(id=first.test_execution_id).update(
            status=TestExecution.ExecutionStatus.COMPLETED
        )
        assert effective_usd_per_execution(fix_run) == Decimal("0.4000")
        _check(fix_run, label="baseline-r1", trials=2)
        row = with_spend(AgentFixRun.no_workspace_objects.filter(id=fix_run.id)).get()
        assert committed_usd(fix_run) == Decimal("1.6000") == row.committed_usd

        # Explicit higher text floor overrides observed rate cleanly.
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.75"
        assert effective_usd_per_execution(fix_run) == Decimal("0.7500")

    def test_incomplete_check_runs_are_excluded_from_observed_rate(
        self, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.05"
        fix_run = _fix_run(source_run, budget_usd=5.0)
        running_check = _check(fix_run, label="baseline-r1")
        HostedHarnessJob.no_workspace_objects.filter(id=running_check.id).update(
            state=HostedHarnessJob.State.RUNNING,
            fix_cost_usd=Decimal("0.6000"),
        )
        failed_check = _check(fix_run, label="baseline-r2")
        HostedHarnessJob.no_workspace_objects.filter(id=failed_check.id).update(
            state=HostedHarnessJob.State.FAILED,
            fix_cost_usd=Decimal("0.9000"),
        )
        assert observed_usd_per_execution(source_run, [fix_run.id]) == Decimal(0)
        assert effective_usd_per_execution(fix_run) == Decimal("0.0500")
        assert base_usd_per_execution(fix_run.environment) == Decimal("0.05")

    def test_lineage_carries_observed_rate_across_retries(
        self, source_run, user, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.05"
        first = _fix_run(source_run, state=State.RUNNING)
        settled = _check(first, label="baseline-r1", trials=2)
        HostedHarnessJob.no_workspace_objects.filter(id=settled.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            fix_cost_usd=Decimal("0.6000"),
        )
        AgentFixRun.no_workspace_objects.filter(id=first.id).update(state=State.FAILED)
        retried = AgentFixRun.no_workspace_objects.create(
            organization_id=first.organization_id,
            workspace_id=first.workspace_id,
            environment=first.environment,
            source_run=source_run,
            base_agent_version_id=first.base_agent_version_id,
            retried_from=first,
            created_by=user,
            state=State.RUNNING,
            request={**first.request, "budget_usd": 5.0},
        )
        assert effective_usd_per_execution(retried) == Decimal("0.3000")
        _check(retried, label="c1-target-r1", trials=2)
        row = with_spend(AgentFixRun.no_workspace_objects.filter(id=retried.id)).get()
        assert committed_usd(retried) == Decimal("0.6000") == row.committed_usd

    def test_outside_attempt_hold_and_recheck_preview_use_effective_rate(
        self, environment, user
    ):
        _make_voice_environment(environment, mode="connector", connector="vapi")
        keys = _seed_scenarios(environment, user, 4)
        source = _run(environment, keys=keys)
        HostedHarnessJob.no_workspace_objects.filter(id=source.id).update(
            fix_cost_usd=Decimal("2.4000")
        )
        source.refresh_from_db()

        request = FixRequest(
            target_scenario_keys=keys[:2],
            held_back_scenario_keys=keys[1:2],
            failing_sub_goals=["refunded"],
            surfaces=[Surface.PROMPT],
            budget_usd=10.0,
            max_minutes=30,
        )
        # Observed $2.40 / 4 = $0.60 > $0.40 voice floor -> 39 executions * $0.60 = $23.40.
        assert outside_attempt_hold_usd(source, request, None) == Decimal("23.4000")

        fix_run = _fix_run(source, state=State.READY)
        fix_run.request = {**fix_run.request, "target_scenario_keys": keys[:2]}
        fix_run.save(update_fields=["request"])
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=1,
            agent_version_id=source.agent_version_id,
            patch_object_key="patch-key",
            outcome=Outcome.WINNER,
        )
        newer = _add_candidate_version(environment)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            agent_version=newer
        )
        fix_run = AgentFixRun.no_workspace_objects.select_related(
            "environment", "source_run"
        ).get(id=fix_run.id)
        preview = recheck_preview(fix_run)
        assert preview is not None
        assert preview["estimated_credits"] == 240.0

    def test_sql_with_spend_keeps_constant_queries_with_voice_and_observed_subqueries(
        self, environment, user
    ):
        _make_voice_environment(environment, mode="connector", connector="livekit")
        keys = _seed_scenarios(environment, user, 4)
        source = _run(environment, keys=keys)

        def measure() -> int:
            with CaptureQueriesContext(connection) as captured:
                list(
                    with_spend(
                        AgentFixRun.no_workspace_objects.filter(environment=environment)
                    )
                )
            return len(captured.captured_queries)

        f1 = _fix_run(source, state=State.RUNNING)
        _check(f1, label="baseline-r1", keys=keys[:1])
        AgentFixRun.no_workspace_objects.filter(id=f1.id).update(state=State.READY)
        first_queries = measure()

        for idx in range(2, 5):
            fn = _fix_run(source, state=State.RUNNING)
            c = _check(fn, label=f"baseline-r{idx}", keys=keys[:1])
            HostedHarnessJob.no_workspace_objects.filter(id=c.id).update(
                state=HostedHarnessJob.State.COMPLETED,
                fix_cost_usd=Decimal("0.5500"),
            )
            AgentFixRun.no_workspace_objects.filter(id=fn.id).update(state=State.READY)

        assert measure() == first_queries
