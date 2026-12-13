"""Repeat-packing support in Epoch check runs, selectors, and sandbox env."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import CheckRunRequest, FixRequest, FixStep
from simulate.selectors.agent_fix import (
    _reused_baselines,
    check_run_status,
    estimated_seconds_remaining,
    eval_review,
    fix_runs_for_read,
    graded_check_runs,
    outside_attempt_hold_usd,
)
from simulate.services import agent_fix_engine as engine
from simulate.services import agent_fix_sandbox
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_agent_fix_api import BASE, _judged
from simulate.tests.test_agent_fix_sandbox import _Sandbox
from simulate.tests.test_agent_fix_services import (
    KEYS,
    _candidate,
    _check,
    _complete_check,
    _fix_run,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import environment as environment
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_environment_regrade import _mapped_eval
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = pytest.mark.django_db


def test_packed_label_trials_mismatch_is_refused(source_run, temporal):
    fix_run = _fix_run(source_run)
    with pytest.raises(HostedHarnessError) as exc_info:
        engine.start_check_run(
            fix_run,
            CheckRunRequest(
                label="baseline-r1x2",
                agent_version_id=str(fix_run.base_agent_version_id),
                scenario_keys=KEYS,
                trials=1,
                repeat=1,
            ),
        )
    assert exc_info.value.code == "fix_label_trials_mismatch"
    assert exc_info.value.status_code == 422

    with pytest.raises(HostedHarnessError) as exc_one:
        engine.start_check_run(
            fix_run,
            CheckRunRequest(
                label="c1-target-r1x1",
                agent_version_id=str(fix_run.base_agent_version_id),
                scenario_keys=KEYS,
                trials=1,
                repeat=1,
            ),
        )
    assert exc_one.value.code == "fix_label_trials_mismatch"


def test_packed_check_run_preserves_trial_indices_and_winner_eval_grading(
    auth_client, source_run, temporal
):
    """Packed baseline-r1x2 (trials=2) + baseline-r3 (trials=1) and c1-finalist-r1x3
    (trials=3) expose trial_index 1..N, pool every trial into eval_review, and render
    cleanly on the UI detail endpoint."""
    fix_run = _fix_run(source_run, budget_usd=20)
    candidate = _candidate(fix_run)
    AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
        outcome=AgentFixCandidate.Outcome.WINNER
    )
    eval_cfg = _mapped_eval(source_run)

    base_packed = _check(fix_run, label="baseline-r1x2", keys=KEYS, trials=2, repeat=1)
    base_deferred = _check(fix_run, label="baseline-r3", keys=KEYS, trials=1, repeat=3)
    final_packed = _check(
        fix_run,
        label="c1-finalist-r1x3",
        version_id=candidate.agent_version_id,
        keys=KEYS,
        trials=3,
        repeat=1,
    )
    for job in (base_packed, base_deferred, final_packed):
        _complete_check(job)
        CallExecution.objects.filter(
            id__in=HostedHarnessExecution.no_workspace_objects.filter(
                job=job
            ).values_list("call_execution_id", flat=True)
        ).update(status=CallExecution.CallStatus.COMPLETED)
        _judged(job, eval_cfg, passes=job.scenario_count)

    status = check_run_status(final_packed, reader=fix_run)
    assert status.total == len(KEYS) * 3
    by_key: dict[str, list[int]] = {}
    for rec in status.records:
        by_key.setdefault(rec.scenario_key, []).append(rec.trial)
    assert all(sorted(trials) == [1, 2, 3] for trials in by_key.values())

    base_runs, final_runs = graded_check_runs(fix_run, candidate)
    assert [r.id for r in base_runs] == [base_packed.id, base_deferred.id]
    assert [r.id for r in final_runs] == [final_packed.id]

    review = eval_review(fix_run)
    assert review.grading == "done"
    assert review.warnings == []

    with patch("simulate.views.agent_fix.check_ee_feature"):
        response = auth_client.get(f"{BASE}/{fix_run.id}/")
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["eval_grading"] == "done"
    assert body["eval_warnings"] == []
    assert [c["label"] for c in body["check_runs"]] == ["baseline-r1x2", "baseline-r3"]


def test_graded_check_runs_deduplicates_mixed_unpacked_and_packed_lineage(
    source_run, temporal
):
    """When an earlier attempt graded unpacked baseline-r1/r2/r3 and a retry runs packed
    baseline-r1x2 (trials=2), graded_check_runs takes packed r1x2 + earlier r3 (3 repeats,
    no double-counted repeat 2)."""
    earlier = _fix_run(source_run, state=AgentFixRun.State.RUNNING, budget_usd=20)
    r1 = _check(earlier, label="baseline-r1", keys=KEYS, trials=1, repeat=1)
    r2 = _check(earlier, label="baseline-r2", keys=KEYS, trials=1, repeat=2)
    r3 = _check(earlier, label="baseline-r3", keys=KEYS, trials=1, repeat=3)
    now = timezone.now()
    HostedHarnessJob.no_workspace_objects.filter(id__in=[r1.id, r2.id, r3.id]).update(
        state=HostedHarnessJob.State.COMPLETED, graded_at=now
    )
    AgentFixRun.no_workspace_objects.filter(id=earlier.id).update(
        state=AgentFixRun.State.FAILED
    )

    retried = _fix_run(
        source_run,
        retried_from=earlier,
        state=AgentFixRun.State.RUNNING,
        budget_usd=20,
    )
    candidate = _candidate(retried)
    AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
        outcome=AgentFixCandidate.Outcome.WINNER
    )
    packed_r12 = _check(retried, label="baseline-r1x2", keys=KEYS, trials=2, repeat=1)
    final_packed = _check(
        retried,
        label="c1-finalist-r1x3",
        version_id=candidate.agent_version_id,
        keys=KEYS,
        trials=3,
        repeat=1,
    )
    HostedHarnessJob.no_workspace_objects.filter(
        id__in=[packed_r12.id, final_packed.id]
    ).update(state=HostedHarnessJob.State.COMPLETED)

    base_runs, final_runs = graded_check_runs(retried, candidate)
    assert [r.id for r in base_runs] == [packed_r12.id, r3.id]
    assert [r.id for r in final_runs] == [final_packed.id]
    total_base_executions = HostedHarnessExecution.no_workspace_objects.filter(
        job__in=base_runs
    ).count()
    assert total_base_executions == len(KEYS) * 3


def test_outside_attempt_hold_mirrors_finished_earlier_across_pack_modes(
    source_run, settings, temporal
):
    """outside_attempt_hold_usd mirrors _finished_earlier in steady-state `all`,
    `all -> off` (Case A), and `off -> all` (Case B) with zero under-holding."""
    _mapped_eval(source_run)
    seed_fix = _fix_run(source_run, state=AgentFixRun.State.FAILED)
    request = FixRequest.model_validate(seed_fix.request)
    fresh_hold = outside_attempt_hold_usd(source_run, request, None)

    # Unpacked attempt 1 (r1, r2, r3 at trials=1)
    unpacked_attempt = _fix_run(source_run, budget_usd=20)
    u1 = _check(unpacked_attempt, label="baseline-r1", keys=KEYS, trials=1, repeat=1)
    u2 = _check(unpacked_attempt, label="baseline-r2", keys=KEYS, trials=1, repeat=2)
    u3 = _check(unpacked_attempt, label="baseline-r3", keys=KEYS, trials=1, repeat=3)
    for job in (u1, u2, u3):
        _complete_check(job)
    now = timezone.now()
    HostedHarnessJob.no_workspace_objects.filter(id__in=[u1.id, u2.id, u3.id]).update(
        graded_at=now
    )
    AgentFixRun.no_workspace_objects.filter(id=unpacked_attempt.id).update(
        state=AgentFixRun.State.NO_IMPROVEMENT
    )

    # Case B: unpacked attempt 1, then flipping to `all` -> only baseline-r3 matches;
    # baseline-r1x2 (trials=2) must still be reserved! Verify _reused_baselines matches
    # what start_check_run ACTUALLY reuses on a retry.
    settings.AGENT_FIX_PACK_REPEATS = ""
    hold_unpacked_all3 = outside_attempt_hold_usd(source_run, request, unpacked_attempt)
    assert {r.id for r in _reused_baselines(unpacked_attempt)} == {u1.id, u2.id, u3.id}

    settings.AGENT_FIX_PACK_REPEATS = "all"
    hold_off_to_all = outside_attempt_hold_usd(source_run, request, unpacked_attempt)
    assert {r.id for r in _reused_baselines(unpacked_attempt)} == {u3.id}
    assert hold_unpacked_all3 < hold_off_to_all < fresh_hold

    retry_off_to_all = _fix_run(
        source_run, retried_from=unpacked_attempt, budget_usd=20
    )
    got_r12 = _check(
        retry_off_to_all, label="baseline-r1x2", keys=KEYS, trials=2, repeat=1
    )
    got_r3 = _check(
        retry_off_to_all, label="baseline-r3", keys=KEYS, trials=1, repeat=3
    )
    assert got_r12.id not in {u1.id, u2.id, u3.id}
    assert got_r3.id == u3.id
    AgentFixRun.no_workspace_objects.filter(id=retry_off_to_all.id).update(
        state=AgentFixRun.State.FAILED
    )

    # Packed attempt 1 (baseline-r1x2 trials=2 + baseline-r3 trials=1)
    packed_attempt = _fix_run(source_run, budget_usd=20)
    p12 = _check(packed_attempt, label="baseline-r1x2", keys=KEYS, trials=2, repeat=1)
    p3 = _check(packed_attempt, label="baseline-r3", keys=KEYS, trials=1, repeat=3)
    for job in (p12, p3):
        _complete_check(job)
    HostedHarnessJob.no_workspace_objects.filter(id__in=[p12.id, p3.id]).update(
        graded_at=now
    )
    AgentFixRun.no_workspace_objects.filter(id=packed_attempt.id).update(
        state=AgentFixRun.State.NO_IMPROVEMENT
    )

    # Steady-state `all`: baseline-r1x2 (2) + baseline-r3 (1) = all 3 repeats reused!
    settings.AGENT_FIX_PACK_REPEATS = "all"
    hold_packed_all3 = outside_attempt_hold_usd(source_run, request, packed_attempt)
    assert {r.id for r in _reused_baselines(packed_attempt)} == {p12.id, p3.id}
    assert hold_packed_all3 == hold_unpacked_all3

    retry_all = _fix_run(source_run, retried_from=packed_attempt, budget_usd=20)
    assert (
        _check(retry_all, label="baseline-r1x2", keys=KEYS, trials=2, repeat=1).id
        == p12.id
    )
    assert (
        _check(retry_all, label="baseline-r3", keys=KEYS, trials=1, repeat=3).id
        == p3.id
    )
    AgentFixRun.no_workspace_objects.filter(id=retry_all.id).update(
        state=AgentFixRun.State.FAILED
    )

    # Case A: packed attempt 1, then flipping to `off` or `candidate` -> baseline-r1x2
    # will NOT be reused; only baseline-r3 (1 repeat) matches -> reserves 2 repeats!
    for unpacked_mode in ("", "off", "candidate"):
        settings.AGENT_FIX_PACK_REPEATS = unpacked_mode
        hold_all_to_unpacked = outside_attempt_hold_usd(
            source_run, request, packed_attempt
        )
        assert {r.id for r in _reused_baselines(packed_attempt)} == {p3.id}
        assert hold_all_to_unpacked == hold_off_to_all
        assert hold_packed_all3 < hold_all_to_unpacked < fresh_hold

    settings.AGENT_FIX_PACK_REPEATS = "off"
    retry_all_to_off = _fix_run(source_run, retried_from=packed_attempt, budget_usd=20)
    assert _check(
        retry_all_to_off, label="baseline-r1", keys=KEYS, trials=1, repeat=1
    ).id not in {p12.id, p3.id}
    assert _check(
        retry_all_to_off, label="baseline-r2", keys=KEYS, trials=1, repeat=2
    ).id not in {p12.id, p3.id}
    assert (
        _check(retry_all_to_off, label="baseline-r3", keys=KEYS, trials=1, repeat=3).id
        == p3.id
    )


def test_estimated_seconds_remaining_handles_packed_reproduce_search_and_verify(
    source_run, temporal
):
    """Packed baseline-r1x3, screens, and finalist-r1x3 compute accurate remaining steps
    across REPRODUCE, SEARCH, and VERIFY with zero extra queries on prefetched reads."""
    now = timezone.now()
    fix_run = _fix_run(
        source_run,
        budget_usd=20,
        step=FixStep.SEARCH.value,
        plan={"max_candidates": 4, "repeats": 3},
    )
    candidate = _candidate(fix_run, attempt=1)
    candidate_two = _candidate(fix_run, attempt=2)

    # SEARCH step: baseline-r1x3 (3 trials in 1 run) + 2 target screens done ->
    # completed_screens MUST be 2 (not len(durations) - 3 = 0!), so remaining_steps = 2 + 3 = 5.
    base_packed = _check(fix_run, label="baseline-r1x3", keys=KEYS, trials=3, repeat=1)
    s1 = _check(
        fix_run,
        label="c1-target-r1x2",
        version_id=candidate.agent_version_id,
        keys=KEYS,
        trials=2,
        repeat=1,
    )
    s2 = _check(
        fix_run,
        label="c2-target-r1x2",
        version_id=candidate_two.agent_version_id,
        keys=KEYS,
        trials=2,
        repeat=1,
    )
    for job in (base_packed, s1, s2):
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            created_at=now - timedelta(seconds=60),
            terminal_at=now,
        )

    loaded_search = fix_runs_for_read(
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id)
    ).get()
    with CaptureQueriesContext(connection) as queries:
        search_eta = estimated_seconds_remaining(loaded_search)
    assert len(queries) == 0
    # 5 remaining steps * 60s median = 300s (not 7 * 60s = 420s!).
    assert search_eta == 300

    # VERIFY step: packed c1-finalist-r1x3 covers all 3 repeats -> max(1, 3 - 3) = 1 step = 60s.
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        step=FixStep.VERIFY.value
    )
    final_packed = _check(
        fix_run,
        label="c1-finalist-r1x3",
        version_id=candidate.agent_version_id,
        keys=KEYS,
        trials=3,
        repeat=1,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=final_packed.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        created_at=now - timedelta(seconds=60),
        terminal_at=now,
    )
    loaded_verify = fix_runs_for_read(
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id)
    ).get()
    with CaptureQueriesContext(connection) as queries:
        verify_eta = estimated_seconds_remaining(loaded_verify)
    assert len(queries) == 0
    assert verify_eta == 60

    # Close fix_run before opening a separate REPRODUCE run on the same environment.
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        state=AgentFixRun.State.FAILED
    )
    # REPRODUCE step: 1 packed baseline-r1x2 (2 trials) done out of 3 -> 1 + 4 + 3 = 8 steps = 480s.
    repro_run = _fix_run(
        source_run,
        budget_usd=20,
        step=FixStep.REPRODUCE.value,
        plan={"max_candidates": 4, "repeats": 3},
    )
    base_r12 = _check(repro_run, label="baseline-r1x2", keys=KEYS, trials=2, repeat=1)
    HostedHarnessJob.no_workspace_objects.filter(id=base_r12.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        created_at=now - timedelta(seconds=60),
        terminal_at=now,
    )
    loaded_repro = fix_runs_for_read(
        AgentFixRun.no_workspace_objects.filter(id=repro_run.id)
    ).get()
    with CaptureQueriesContext(connection) as queries:
        repro_eta = estimated_seconds_remaining(loaded_repro)
    assert len(queries) == 0
    assert repro_eta == 480


def test_start_engine_forwards_only_canonical_pack_repeats_mode(settings):
    capability = SimpleNamespace(
        model_dump_json=lambda: '{"fix_run_id":"fix-1","token":"tok"}'
    )

    settings.AGENT_FIX_PACK_REPEATS = ""
    sb_default = _Sandbox("sb-default")
    agent_fix_sandbox._start_engine(sb_default, capability)
    assert sb_default.process.started[0][1].env == {
        "PATH": agent_fix_sandbox._CHAT_RUNTIME_PATH
    }

    for mode in ("off", "candidate", "all"):
        settings.AGENT_FIX_PACK_REPEATS = mode
        sb = _Sandbox(f"sb-{mode}")
        agent_fix_sandbox._start_engine(sb, capability)
        assert sb.process.started[0][1].env == {
            "PATH": agent_fix_sandbox._CHAT_RUNTIME_PATH,
            "OMEGA_PACK_REPEATS": mode,
        }

    settings.AGENT_FIX_PACK_REPEATS = "invalid_secret=1"
    sb_invalid = _Sandbox("sb-invalid")
    with patch.object(agent_fix_sandbox.logger, "warning") as warn:
        agent_fix_sandbox._start_engine(sb_invalid, capability)
    assert sb_invalid.process.started[0][1].env == {
        "PATH": agent_fix_sandbox._CHAT_RUNTIME_PATH
    }
    warn.assert_called_once_with(
        "agent_fix_invalid_pack_repeats_mode", mode="invalid_secret=1"
    )
