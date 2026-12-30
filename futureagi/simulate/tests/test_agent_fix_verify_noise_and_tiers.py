"""Unit tests for noise-aware verify scoring, repeat matching, and verdict tiers."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.models import AgentFixRun, HostedHarnessJob
from simulate.pydantic_schemas.agent_fix import (
    CandidateOutcome,
    FixRequest,
    LaunchScenario,
    RecheckSpec,
    Surface,
    VerifyChangeSpec,
)
from simulate.services.agent_fix_verify import (
    VERIFY_TRIALS,
    _baseline_spread_pts,
    _merge_allowed_models,
    _RunSpanMetrics,
    _score_and_finish,
    _verify_trials,
    start_recheck_fix_run,
)
from simulate.services.run_traces_v3 import CallUsage

SERVICE = "simulate.services.agent_fix_verify"


def _trials(key: str, outcomes: str) -> LaunchScenario:
    trial_outcomes = [{"p": "passed", "f": "failed"}[ch] for ch in outcomes]
    return LaunchScenario(
        key=key,
        name=key,
        passed="f" not in outcomes,
        failing_sub_goals=["policy_followed"] if "f" in outcomes else [],
        trial_outcomes=trial_outcomes,
    )


def _request(
    *,
    target_keys: list[str],
    held_back_keys: list[str] | None = None,
    protected_keys: list[str] | None = None,
    allowed_models: list[str] | None = None,
    observes_models: bool = False,
    meters_agent_cost: bool = False,
    reply_latency_margin_pct: int = 25,
    cost_margin_pct: int = 25,
    cost_limit_usd: float | None = None,
    recheck: RecheckSpec | None = None,
) -> FixRequest:
    held = list(held_back_keys or [])
    all_targets = list(dict.fromkeys([*target_keys, *held]))
    return FixRequest(
        target_scenario_keys=all_targets,
        held_back_scenario_keys=held,
        protected_scenario_keys=list(protected_keys or []),
        failing_sub_goals=["policy_followed"],
        surfaces=[Surface.PROMPT],
        allowed_models=list(allowed_models or []),
        observes_models=observes_models,
        meters_agent_cost=meters_agent_cost,
        reply_latency_margin_pct=reply_latency_margin_pct,
        cost_margin_pct=cost_margin_pct,
        cost_limit_usd=cost_limit_usd,
        budget_usd=15.0,
        max_minutes=60,
        recheck=recheck,
        verify_change=(
            None
            if recheck is not None
            else VerifyChangeSpec(
                candidate_agent_version_id=uuid.uuid4(),
                candidate_version_number=8,
                summary="Verify candidate",
                number=1,
            )
        ),
    )


def _run_score(
    *,
    base_rows: list[LaunchScenario],
    cand_rows: list[LaunchScenario],
    req: FixRequest,
    base_metrics: _RunSpanMetrics | None = None,
    cand_metrics: _RunSpanMetrics | None = None,
):
    candidate = SimpleNamespace(
        id=uuid.uuid4(),
        agent_version=SimpleNamespace(version_number=8),
        verdict=None,
        outcome=CandidateOutcome.PENDING.value,
        save=MagicMock(),
    )
    candidates_mgr = MagicMock()
    candidates_mgr.all.return_value = [candidate]
    fix_run = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        environment_id=uuid.uuid4(),
        workspace_id=None,
        state=AgentFixRun.State.RUNNING,
        stage="verify",
        step="verify",
        report=None,
        finished_at=None,
        candidates=candidates_mgr,
        save=MagicMock(),
    )
    source_run = SimpleNamespace(id=uuid.uuid4())
    check_run = SimpleNamespace(id=uuid.uuid4())

    def fake_results(run):
        return base_rows if run is source_run else cand_rows

    def fake_metrics(run, *, read_spans: bool):
        if run is source_run:
            return base_metrics or _RunSpanMetrics()
        return cand_metrics or _RunSpanMetrics()

    locked_qs = MagicMock()
    locked_qs.select_for_update.return_value.get.return_value = fix_run

    with (
        patch(f"{SERVICE}.scenario_results", side_effect=fake_results),
        patch(f"{SERVICE}._collect_run_span_metrics", side_effect=fake_metrics),
        patch(f"{SERVICE}.close_fix_run"),
        patch(f"{SERVICE}.transaction.atomic", return_value=nullcontext()),
        patch(f"{SERVICE}.transaction.on_commit", side_effect=lambda fn: fn()),
        patch(
            f"{SERVICE}.AgentFixRun",
            SimpleNamespace(
                no_workspace_objects=locked_qs,
                State=AgentFixRun.State,
                ACTIVE_STATES=AgentFixRun.ACTIVE_STATES,
            ),
        ),
        patch(f"{SERVICE}.notify_fix_run_completed"),
        patch(f"{SERVICE}.schedule_epoch_update"),
    ):
        _score_and_finish(fix_run, source_run, check_run, req)
    return SimpleNamespace(fix_run=fix_run, candidate=candidate)


def test_verify_matches_source_run_repeat_count_when_above_default() -> None:
    env = SimpleNamespace(id=uuid.uuid4())
    source = SimpleNamespace(payload={"trials": 5})
    with patch(
        "simulate.services.public_benchmarks.benchmark_release_metadata",
        return_value=None,
    ):
        assert _verify_trials(env, source) == 5
        assert _verify_trials(env, source, base_rows=[_trials("a", "fffff")]) == 5
        assert _verify_trials(env, SimpleNamespace(payload={"trials": 1})) == (
            VERIFY_TRIALS
        )


def test_baseline_spread_pts_computed_from_source_run_repeats() -> None:
    rows = {
        "a": _trials("a", "pfp"),
        "b": _trials("b", "ffp"),
    }
    # Repeat pass rates: trial 0 -> 50%, trial 1 -> 0%, trial 2 -> 100%
    assert _baseline_spread_pts(["a", "b"], rows) == 100
    assert _baseline_spread_pts(["a"], {"a": _trials("a", "p")}) == 0


def test_flaky_target_noise_gain_is_rejected_while_clear_gain_passes() -> None:
    req = _request(target_keys=["a"])
    # Baseline 1/3 -> Candidate 2/3 is p = 0.50 (> 0.30): within run-to-run variation.
    noisy = _run_score(
        base_rows=[_trials("a", "ffp")],
        cand_rows=[_trials("a", "pfp")],
        req=req,
    )
    assert noisy.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert noisy.candidate.verdict["accepted"] is False
    assert "run-to-run variation" in noisy.candidate.verdict["reason"]

    # Baseline 1/3 -> Candidate 3/3 is p = 0.20 (<= 0.30): clear gain.
    clear = _run_score(
        base_rows=[_trials("a", "ffp")],
        cand_rows=[_trials("a", "ppp")],
        req=req,
    )
    assert clear.fix_run.state == AgentFixRun.State.READY
    assert clear.candidate.verdict["accepted"] is True


def test_flaky_must_pass_drop_within_noise_is_not_a_regression() -> None:
    req = _request(target_keys=["a"], protected_keys=["m"])
    # Must-pass "m" passed 2/3 on baseline (flaky) and 1/3 on candidate -> within noise.
    within = _run_score(
        base_rows=[_trials("a", "fff"), _trials("m", "pfp")],
        cand_rows=[_trials("a", "ppp"), _trials("m", "pff")],
        req=req,
    )
    assert within.fix_run.state == AgentFixRun.State.READY
    assert within.candidate.verdict["must_pass_regressions"] == []
    assert within.candidate.verdict["must_pass_within_noise"] == ["m: policy_followed"]

    # Must-pass "m" failing EVERY candidate trial (0/3) IS a regression.
    broken = _run_score(
        base_rows=[_trials("a", "fff"), _trials("m", "pfp")],
        cand_rows=[_trials("a", "ppp"), _trials("m", "fff")],
        req=req,
    )
    assert broken.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert broken.candidate.verdict["must_pass_regressions"] == ["m: policy_followed"]


def test_always_passed_must_pass_gets_no_noise_allowance() -> None:
    req = _request(target_keys=["a"], protected_keys=["m"])
    out = _run_score(
        base_rows=[_trials("a", "fff"), _trials("m", "ppp")],
        cand_rows=[_trials("a", "ppp"), _trials("m", "pff")],
        req=req,
    )
    assert out.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert out.candidate.verdict["must_pass_regressions"] == ["m: policy_followed"]
    assert out.candidate.verdict["must_pass_within_noise"] == []


def test_verdict_records_repeats_ceilings_and_model_lock_tiers() -> None:
    req = _request(target_keys=["a"], held_back_keys=["h"], protected_keys=["m"])
    out = _run_score(
        base_rows=[_trials("a", "fff"), _trials("h", "ppp"), _trials("m", "ppp")],
        cand_rows=[_trials("a", "ppp"), _trials("h", "ppp"), _trials("m", "ppp")],
        req=req,
    )
    assert out.fix_run.state == AgentFixRun.State.READY
    tiers = out.candidate.verdict["tiers"]
    assert [t["name"] for t in tiers] == [
        "target",
        "held-back",
        "must-pass",
        "repeats",
        "ceilings",
        "model-lock",
    ]
    by_name = {t["name"]: t for t in tiers}
    assert by_name["repeats"]["status"] == "passed"
    assert by_name["ceilings"]["status"] == "skipped"
    assert by_name["model-lock"]["status"] == "skipped"


def test_ceilings_tier_rejects_latency_or_cost_breach_and_passes_within_margin() -> (
    None
):
    req = _request(
        target_keys=["a"],
        meters_agent_cost=True,
        reply_latency_margin_pct=25,
        cost_margin_pct=25,
    )
    base_metrics = _RunSpanMetrics(
        latency_by_call={"b1": 1.0, "b2": 1.0, "b3": 1.0},
        repeat_latencies={0: [1.0], 1: [1.0], 2: [1.0]},
        call_scenario_key={"b1": "a", "b2": "a", "b3": "a"},
        usage={
            "b1": CallUsage(models=["gpt-4o-mini"], llm_spans=1, cost_usd=0.01),
            "b2": CallUsage(models=["gpt-4o-mini"], llm_spans=1, cost_usd=0.01),
            "b3": CallUsage(models=["gpt-4o-mini"], llm_spans=1, cost_usd=0.01),
        },
    )
    ok_metrics = _RunSpanMetrics(
        latency_by_call={"c1": 1.2, "c2": 1.2, "c3": 1.2},
        repeat_latencies={0: [1.2], 1: [1.2], 2: [1.2]},
        call_scenario_key={"c1": "a", "c2": "a", "c3": "a"},
        usage={
            "c1": CallUsage(models=["gpt-4o-mini"], llm_spans=1, cost_usd=0.012),
            "c2": CallUsage(models=["gpt-4o-mini"], llm_spans=1, cost_usd=0.012),
            "c3": CallUsage(models=["gpt-4o-mini"], llm_spans=1, cost_usd=0.012),
        },
    )
    passed = _run_score(
        base_rows=[_trials("a", "fff")],
        cand_rows=[_trials("a", "ppp")],
        req=req,
        base_metrics=base_metrics,
        cand_metrics=ok_metrics,
    )
    assert passed.fix_run.state == AgentFixRun.State.READY
    c_tier = next(
        t for t in passed.candidate.verdict["tiers"] if t["name"] == "ceilings"
    )
    assert c_tier["status"] == "passed"
    assert [p["status"] for p in c_tier["parts"]] == ["passed", "passed"]

    slow_metrics = _RunSpanMetrics(
        latency_by_call={"c1": 1.8, "c2": 1.8, "c3": 1.8},
        repeat_latencies={0: [1.8], 1: [1.8], 2: [1.8]},
        call_scenario_key={"c1": "a", "c2": "a", "c3": "a"},
        usage=ok_metrics.usage,
    )
    breached = _run_score(
        base_rows=[_trials("a", "fff")],
        cand_rows=[_trials("a", "ppp")],
        req=req,
        base_metrics=base_metrics,
        cand_metrics=slow_metrics,
    )
    assert breached.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert breached.candidate.verdict["accepted"] is False
    assert "ceiling" in breached.candidate.verdict["reason"]


def test_model_lock_tier_rejects_disallowed_model_and_allows_provider_prefix() -> None:
    req = _request(
        target_keys=["a"],
        allowed_models=["gpt-4o-mini"],
        observes_models=True,
    )
    base_metrics = _RunSpanMetrics(
        call_scenario_key={"b1": "a"},
        usage={"b1": CallUsage(models=["gpt-4o-mini"], llm_spans=1, cost_usd=0.01)},
    )
    prefixed_metrics = _RunSpanMetrics(
        call_scenario_key={"c1": "a"},
        usage={
            "c1": CallUsage(models=["openai/gpt-4o-mini"], llm_spans=1, cost_usd=0.01)
        },
    )
    ok_out = _run_score(
        base_rows=[_trials("a", "fff")],
        cand_rows=[_trials("a", "ppp")],
        req=req,
        base_metrics=base_metrics,
        cand_metrics=prefixed_metrics,
    )
    assert ok_out.fix_run.state == AgentFixRun.State.READY
    lock_ok = next(
        t for t in ok_out.candidate.verdict["tiers"] if t["name"] == "model-lock"
    )
    assert lock_ok["status"] == "passed"

    disallowed_metrics = _RunSpanMetrics(
        call_scenario_key={"c1": "a"},
        usage={"c1": CallUsage(models=["gpt-4o"], llm_spans=1, cost_usd=0.05)},
    )
    bad_out = _run_score(
        base_rows=[_trials("a", "fff")],
        cand_rows=[_trials("a", "ppp")],
        req=req,
        base_metrics=base_metrics,
        cand_metrics=disallowed_metrics,
    )
    assert bad_out.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert bad_out.candidate.verdict["accepted"] is False
    lock_bad = next(
        t for t in bad_out.candidate.verdict["tiers"] if t["name"] == "model-lock"
    )
    assert lock_bad["status"] == "failed"
    assert "gpt-4o" in lock_bad["detail"]


def test_must_pass_large_repeat_drops_are_regressions_not_noise() -> None:
    req = _request(target_keys=["t"], protected_keys=["p"])
    five_repeat = _run_score(
        base_rows=[_trials("t", "fffff"), _trials("p", "ppppf")],
        cand_rows=[_trials("t", "ppppp"), _trials("p", "pffff")],
        req=req,
    )
    assert five_repeat.candidate.outcome == CandidateOutcome.REJECTED.value
    assert five_repeat.candidate.verdict["must_pass_regressions"] == [
        "p: policy_followed"
    ]

    ten_repeat = _run_score(
        base_rows=[_trials("t", "f" * 10), _trials("p", "p" * 9 + "f")],
        cand_rows=[_trials("t", "p" * 10), _trials("p", "p" + "f" * 9)],
        req=req,
    )
    assert ten_repeat.candidate.outcome == CandidateOutcome.REJECTED.value
    assert ten_repeat.candidate.verdict["must_pass_regressions"] == [
        "p: policy_followed"
    ]


def test_ceilings_restrict_baseline_latency_and_cost_to_checked_scenarios() -> None:
    req = _request(
        target_keys=["a"],
        reply_latency_margin_pct=20,
        cost_margin_pct=20,
        meters_agent_cost=True,
    )
    base_metrics = _RunSpanMetrics(
        latency_by_call={"b1": 1.0, "other": 20.0},
        repeat_latencies={0: [1.0, 20.0]},
        call_trial_index={"b1": 0, "other": 0},
        call_scenario_key={"b1": "a", "other": "unchecked"},
        usage={
            "b1": CallUsage(cost_usd=0.01, llm_spans=1, models=["gpt-4o"]),
            "other": CallUsage(cost_usd=1.00, llm_spans=1, models=["gpt-4o"]),
        },
    )
    cand_metrics = _RunSpanMetrics(
        latency_by_call={"c1": 2.0},
        repeat_latencies={0: [2.0]},
        call_trial_index={"c1": 0},
        call_scenario_key={"c1": "a"},
        usage={"c1": CallUsage(cost_usd=0.02, llm_spans=1, models=["gpt-4o"])},
    )
    out = _run_score(
        base_rows=[_trials("a", "fff")],
        cand_rows=[_trials("a", "ppp")],
        req=req,
        base_metrics=base_metrics,
        cand_metrics=cand_metrics,
    )
    assert out.candidate.outcome == CandidateOutcome.REJECTED.value
    by_name = {t["name"]: t for t in out.candidate.verdict["tiers"]}
    assert by_name["ceilings"]["status"] == "failed"
    assert by_name["ceilings"]["latency"]["baseline"] == 1.0
    assert by_name["ceilings"]["cost"]["baseline"] == 0.01


def test_recheck_and_single_trial_skip_target_noise_gate() -> None:
    recheck_req = _request(
        target_keys=["a"],
        recheck=RecheckSpec(
            source_fix_run_id=uuid.uuid4(),
            source_candidate_id=uuid.uuid4(),
            target_agent_version_id=uuid.uuid4(),
        ),
    )
    out = _run_score(
        base_rows=[_trials("a", "ffp")],
        cand_rows=[_trials("a", "pfp")],
        req=recheck_req,
    )
    assert out.candidate.outcome == CandidateOutcome.WINNER.value

    single_trial = _run_score(
        base_rows=[_trials("a", "ffp")],
        cand_rows=[_trials("a", "p")],
        req=_request(target_keys=["a"]),
    )
    assert single_trial.candidate.outcome == CandidateOutcome.WINNER.value


def test_repeats_tier_rejects_large_pooled_held_back_drop() -> None:
    req = _request(target_keys=["t"], held_back_keys=["h1", "h2", "h3"])
    # Each held-back case still passes 2/3 (held_ok=True), but pooled held-back
    # trials drop from 9/9 to 6/9 (p = 0.103 <= 0.30).
    out = _run_score(
        base_rows=[
            _trials("t", "fff"),
            _trials("h1", "ppp"),
            _trials("h2", "ppp"),
            _trials("h3", "ppp"),
        ],
        cand_rows=[
            _trials("t", "ppp"),
            _trials("h1", "fpp"),
            _trials("h2", "pfp"),
            _trials("h3", "ppf"),
        ],
        req=req,
    )
    by_name = {t["name"]: t for t in out.candidate.verdict["tiers"]}
    assert by_name["held-back"]["status"] == "passed"
    assert by_name["repeats"]["status"] == "failed"
    assert out.candidate.outcome == CandidateOutcome.REJECTED.value
    reason = out.candidate.verdict["reason"]
    assert "candidate repeat pass rate dropped below baseline" in reason


def test_held_back_single_flake_on_clean_baseline_stays_winner() -> None:
    req = _request(target_keys=["t"], held_back_keys=["h1", "h2"])
    # Clean baseline [100%, 100%, 100%] (6/6) vs one flake [100%, 100%, 50%] (5/6):
    # pooled one-sided exact test p = 0.500 > 0.30, so a clear fix stays WINNER.
    out = _run_score(
        base_rows=[_trials("t", "fff"), _trials("h1", "ppp"), _trials("h2", "ppp")],
        cand_rows=[_trials("t", "ppp"), _trials("h1", "ppf"), _trials("h2", "ppp")],
        req=req,
    )
    assert out.candidate.outcome == CandidateOutcome.WINNER.value
    by_name = {t["name"]: t for t in out.candidate.verdict["tiers"]}
    assert by_name["held-back"]["status"] == "passed"
    assert by_name["repeats"]["status"] == "passed"


def test_repeats_tier_stays_passed_when_target_does_not_improve() -> None:
    req = _request(target_keys=["t"])
    out = _run_score(
        base_rows=[_trials("t", "fff")],
        cand_rows=[_trials("t", "fff")],
        req=req,
    )
    assert out.candidate.outcome == CandidateOutcome.REJECTED.value
    by_name = {t["name"]: t for t in out.candidate.verdict["tiers"]}
    assert by_name["target"]["status"] == "failed"
    assert by_name["repeats"]["status"] == "passed"


def test_held_back_single_flake_within_baseline_spread_stays_winner() -> None:
    req = _request(target_keys=["t"], held_back_keys=["h1", "h2"])
    # Baseline held-back repeats: [50%, 100%, 50%] (4/6).
    # Candidate held-back repeats: [100%, 100%, 50%] (one flake on h2, rate 5/6 > 4/6).
    out = _run_score(
        base_rows=[_trials("t", "fff"), _trials("h1", "ppf"), _trials("h2", "fpp")],
        cand_rows=[_trials("t", "ppp"), _trials("h1", "ppp"), _trials("h2", "ppf")],
        req=req,
    )
    assert out.candidate.outcome == CandidateOutcome.WINNER.value
    by_name = {t["name"]: t for t in out.candidate.verdict["tiers"]}
    assert by_name["repeats"]["status"] == "passed"


def test_recheck_model_lock_allows_baseline_version_model_switch() -> None:
    req = _request(
        target_keys=["a"],
        allowed_models=["gpt-4o"],
        observes_models=True,
        recheck=RecheckSpec(
            source_fix_run_id=uuid.uuid4(),
            source_candidate_id=uuid.uuid4(),
            target_agent_version_id=uuid.uuid4(),
        ),
    )
    base_metrics = _RunSpanMetrics(
        call_scenario_key={"b1": "a"},
        usage={"b1": CallUsage(cost_usd=0.01, llm_spans=1, models=["gpt-4.1"])},
    )
    cand_ok = _RunSpanMetrics(
        call_scenario_key={"c1": "a"},
        usage={"c1": CallUsage(cost_usd=0.01, llm_spans=1, models=["gpt-4.1"])},
    )
    ok_out = _run_score(
        base_rows=[_trials("a", "f")],
        cand_rows=[_trials("a", "p")],
        req=req,
        base_metrics=base_metrics,
        cand_metrics=cand_ok,
    )
    assert ok_out.candidate.outcome == CandidateOutcome.WINNER.value
    ok_tiers = {t["name"]: t for t in ok_out.candidate.verdict["tiers"]}
    assert ok_tiers["model-lock"]["status"] == "passed"
    assert "gpt-4o" in ok_tiers["model-lock"]["detail"]
    assert "gpt-4.1" in ok_tiers["model-lock"]["detail"]

    cand_bad = _RunSpanMetrics(
        call_scenario_key={"c1": "a"},
        usage={"c1": CallUsage(cost_usd=0.01, llm_spans=1, models=["claude-3-opus"])},
    )
    bad_out = _run_score(
        base_rows=[_trials("a", "f")],
        cand_rows=[_trials("a", "p")],
        req=req,
        base_metrics=base_metrics,
        cand_metrics=cand_bad,
    )
    assert bad_out.candidate.outcome == CandidateOutcome.REJECTED.value
    by_name = {t["name"]: t for t in bad_out.candidate.verdict["tiers"]}
    assert by_name["model-lock"]["status"] == "failed"


def test_recheck_model_lock_skips_when_baseline_spans_unreadable() -> None:
    req = _request(
        target_keys=["a"],
        allowed_models=["gpt-4o"],
        observes_models=True,
        recheck=RecheckSpec(
            source_fix_run_id=uuid.uuid4(),
            source_candidate_id=uuid.uuid4(),
            target_agent_version_id=uuid.uuid4(),
        ),
    )
    base_metrics = _RunSpanMetrics(
        call_scenario_key={"b1": "a"},
        usage={},
        usage_unreadable=True,
    )
    cand_metrics = _RunSpanMetrics(
        call_scenario_key={"c1": "a"},
        usage={"c1": CallUsage(cost_usd=0.01, llm_spans=1, models=["gpt-4.1"])},
    )
    out = _run_score(
        base_rows=[_trials("a", "f")],
        cand_rows=[_trials("a", "p")],
        req=req,
        base_metrics=base_metrics,
        cand_metrics=cand_metrics,
    )
    assert out.candidate.outcome == CandidateOutcome.WINNER.value
    by_name = {t["name"]: t for t in out.candidate.verdict["tiers"]}
    assert by_name["model-lock"]["status"] == "skipped"
    assert "baseline run's spans" in by_name["model-lock"]["detail"]


def test_start_recheck_fix_run_copies_model_and_ceiling_constraints() -> None:
    orig_req = _request(
        target_keys=["a"],
        held_back_keys=["h"],
        protected_keys=["m"],
        allowed_models=["gpt-4o", "claude-sonnet-4-5"],
        observes_models=True,
        meters_agent_cost=True,
        reply_latency_margin_pct=15,
        cost_margin_pct=30,
        cost_limit_usd=0.25,
    )
    current_version = SimpleNamespace(
        id=uuid.uuid4(),
        deleted=False,
        version_number=9,
    )
    env = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        workspace_id=None,
        deleted=False,
        state=HostedHarnessJob.State.COMPLETED,
        agent_version=current_version,
        suite_version_id=uuid.uuid4(),
        run_test_id=None,
    )
    original = SimpleNamespace(
        id=uuid.uuid4(),
        state=AgentFixRun.State.READY,
        closed_as="",
        request=orig_req.model_dump(mode="json"),
        environment=env,
        suite_version_id=env.suite_version_id,
        source_run_id=None,
        source_run=None,
        created_at=None,
    )
    winner = SimpleNamespace(
        id=uuid.uuid4(),
        patch_object_key="patches/winner.diff",
        pull_request_url="",
    )
    user = SimpleNamespace(id=uuid.uuid4())

    run_mgr = MagicMock()
    run_mgr.filter.return_value.count.return_value = 1

    def fake_create(**kwargs):
        return SimpleNamespace(
            id=uuid.uuid4(),
            request=kwargs["request"],
            refresh_from_db=MagicMock(),
        )

    run_mgr.create.side_effect = fake_create

    with (
        patch(f"{SERVICE}.fix_winner", return_value=winner),
        patch(f"{SERVICE}.agent_kind", return_value="code"),
        patch(f"{SERVICE}.agent_moved_on", return_value=True),
        patch(f"{SERVICE}.active_fix_blocker", return_value=None),
        patch(f"{SERVICE}.recheck_required_keys", return_value=["a", "h", "m"]),
        patch(f"{SERVICE}.max_executions_per_run", return_value=50),
        patch(f"{SERVICE}.reusable_recheck_baseline", return_value=None),
        patch(f"{SERVICE}.require_harness_call_usage"),
        patch(f"{SERVICE}._estimated_verify_budget_usd", return_value=Decimal("2.50")),
        patch(f"{SERVICE}.transaction.atomic", return_value=nullcontext()),
        patch(f"{SERVICE}.advisory_xact_lock"),
        patch(f"{SERVICE}.enforce_org_epoch_admission"),
        patch(f"{SERVICE}.schedule_epoch_update"),
        patch(f"{SERVICE}.transaction.on_commit"),
        patch(
            f"{SERVICE}.AgentFixRun",
            SimpleNamespace(
                no_workspace_objects=run_mgr,
                State=AgentFixRun.State,
                ACTIVE_STATES=AgentFixRun.ACTIVE_STATES,
            ),
        ),
    ):
        fix_run = start_recheck_fix_run(original, user=user)

    copied = FixRequest.model_validate(fix_run.request)
    assert copied.allowed_models == ["gpt-4o", "claude-sonnet-4-5"]
    assert copied.reply_latency_margin_pct == 15
    assert copied.cost_margin_pct == 30
    assert copied.cost_limit_usd == 0.25
    assert copied.observes_models is True
    assert copied.meters_agent_cost is True
    assert copied.recheck is not None
    assert copied.recheck.source_fix_run_id == original.id


def test_merge_allowed_models_dedups_by_model_key_and_enforces_cap() -> None:
    import pytest

    from simulate.pydantic_schemas.agent_fix import (
        ALLOWED_MODELS_MAX,
        AgentEpochConstraints,
        AgentEpochModelConstraint,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    approved = AgentEpochConstraints(
        model=AgentEpochModelConstraint(
            mode="approved", approved=["gpt-4o", "claude-sonnet-4-5"]
        )
    )
    merged = _merge_allowed_models(["openai/gpt-4o"], approved)
    assert merged == ["openai/gpt-4o", "claude-sonnet-4-5"]

    locked = AgentEpochConstraints(
        model=AgentEpochModelConstraint(mode="locked", approved=["claude-sonnet-4-5"])
    )
    assert _merge_allowed_models(["openai/gpt-4o"], locked) == ["openai/gpt-4o"]

    too_many = [f"model-{i}" for i in range(ALLOWED_MODELS_MAX + 1)]
    with pytest.raises(HostedHarnessError) as exc_info:
        _merge_allowed_models(too_many, locked)
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "fix_verify_too_many_models"


def test_source_run_usage_fail_closed_503_on_trace_store_error() -> None:
    import pytest

    from simulate.selectors.agent_fix import source_run_usage
    from simulate.services.hosted_harness import HostedHarnessError
    from tracer.services.trajectdb.errors import TrajectDbError

    fake_run = SimpleNamespace(id=uuid.uuid4())
    with (
        patch(
            "simulate.selectors.agent_fix._read_usage",
            side_effect=TrajectDbError("down"),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        source_run_usage(fake_run)
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "fix_traces_unreadable"
    assert exc_info.value.retryable is True
