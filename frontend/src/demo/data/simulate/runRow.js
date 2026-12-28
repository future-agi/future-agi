/* One run, as the runs list and the run page read it. */
import { newestFirst } from "../world/environments";
import { membersOf } from "../world/members";
import {
  callsOf,
  countOutcomes,
  percent,
  resultCounts,
  scenarioPassRate,
  scenarioRowsOf,
  summaryOf,
} from "../world/results";
import { pin } from "./shared";

const numbersOf = (env, run) => {
  const calls = callsOf(env, run);
  const outcomes = countOutcomes(calls);
  const counts = resultCounts(scenarioRowsOf(calls));
  return { calls, outcomes, counts, rate: scenarioPassRate(counts) };
};

const previousOf = (env, run) =>
  newestFirst(env.runs).find(
    (one) => one.n < run.n && one.state === "completed",
  );

const round = (value) => (value == null ? null : Math.round(value * 10) / 10);

/** The pass figures every run row carries. */
export const runStats = (env, run) => {
  const { outcomes, counts, rate } = numbersOf(env, run);
  const measured = outcomes.passed + outcomes.failed;
  const previous = previousOf(env, run);
  const before = previous ? numbersOf(env, previous) : null;
  const passRate = percent(outcomes.passed, measured);
  return {
    graded_passed: outcomes.passed,
    graded_measured: measured,
    graded_pass_rate: passRate,
    trials_passed: outcomes.passed,
    trials_evaluated: measured,
    trials_inconclusive: 0,
    trials_excluded_not_comparable: 0,
    trial_pass_rate: passRate,
    scenarios_passed: counts.passed,
    scenarios_flaky: counts.flaky,
    scenarios_failed: counts.failed,
    scenarios_running: counts.running,
    scenarios_not_scored: counts.not_scored,
    scenario_pass_rate: rate,
    previous_run_id: previous?.id ?? null,
    delta_scenario_pass_rate:
      before && rate != null ? round(rate - before.rate) : null,
    delta_trial_pass_rate:
      before && passRate != null
        ? round(
            passRate -
              percent(
                before.outcomes.passed,
                before.outcomes.passed + before.outcomes.failed,
              ),
          )
        : null,
    delta_flaky: before ? counts.flaky - before.counts.flaky : null,
  };
};

const LIST_STATUS = {
  completed: "Completed",
  failed: "Failed",
  running: "Running",
  cancelled: "Cancelled",
  pending: "Pending",
};

const secondsOf = (run) =>
  run.completedAt
    ? Math.round(
        (Date.parse(run.completedAt) - Date.parse(run.startedAt)) / 1000,
      )
    : Math.round((Date.now() - Date.parse(run.startedAt)) / 1000);

const unfinishedOf = (run, outcomes, total) =>
  outcomes.cancelled
    ? {
        count: outcomes.cancelled,
        total,
        reasons: [{ reason: run.reason ?? "other", count: outcomes.cancelled }],
        resumable: true,
      }
    : null;

const defaultBaselineOf = (env, run) => {
  const base = previousOf(env, run);
  if (!base) return null;
  const { counts, rate, outcomes } = numbersOf(env, base);
  return {
    id: base.id,
    run_number: base.n,
    graded_pass_rate: percent(
      outcomes.passed,
      outcomes.passed + outcomes.failed,
    ),
    scenario_pass_rate: rate,
    scenarios_flaky: counts.flaky,
  };
};

export const runListItem = (env, run) => {
  const { calls, outcomes } = numbersOf(env, run);
  const scored = outcomes.passed + outcomes.failed;
  const keys = [...new Set(calls.map((call) => call.source_scenario_key))];
  return {
    ...runStats(env, run),
    id: run.id,
    status: LIST_STATUS[run.state],
    scenarios: `${keys.length} scenarios`,
    start_time: run.startedAt,
    completed_at: run.completedAt,
    duration: secondsOf(run),
    success_rate: percent(outcomes.passed, scored) ?? 0,
    calls: calls.length,
    calls_attempted: scored,
    connected_calls: scored,
    calls_connected_percentage: percent(scored, calls.length) ?? 0,
    total_chats: calls.length,
    total_calls: calls.length,
    completed_calls: scored,
    failed_calls: outcomes.failed,
    pending_calls: outcomes.queued + outcomes.in_progress,
    agent_type: env.type === "voice" ? "voice" : "text",
    agent_version: `v${run.agent}`,
    agent_definition: env.agent.name,
    source_type: "agent_definition",
    scenario_keys: keys,
    selected_scenarios: keys.length,
    trials: run.trials,
    outcome_passed: outcomes.passed,
    outcome_failed: outcomes.failed,
    outcome_errored: 0,
    outcome_skipped: 0,
    outcome_cancelled: outcomes.cancelled,
    outcome_no_score: 0,
    outcome_status:
      run.state === "running"
        ? "running"
        : run.state === "cancelled"
          ? "cancelled"
          : outcomes.failed
            ? "failed"
            : "passed",
    pass_rate: scored ? Math.round((outcomes.passed / scored) * 100) : null,
    scored,
    environment_version: pin(env, "environment", run.env),
    suite_version: pin(env, "suite", run.suite),
    pinned_agent_version: pin(env, "agent", run.agent),
    agent_differs: false,
    comparison_mark: run.mark ?? null,
    stop: null,
    split: null,
    locked_version: null,
    unfinished: unfinishedOf(run, outcomes, calls.length),
    status_reason: run.reason ?? null,
    capacity_queue: null,
    run_number: run.n,
    default_baseline: defaultBaselineOf(env, run),
  };
};

const COST_PER_CALL = 0.9;

/** The `execution` block of the run page and of Compare. */
export const executionOf = (env, run) => {
  const { calls, outcomes, counts, rate } = numbersOf(env, run);
  const scored = outcomes.passed + outcomes.failed;
  const suite = membersOf(env, run.suite);
  const failed = new Set(
    calls
      .filter((call) => call.outcome === "failed")
      .map((call) => call.source_scenario_key),
  );
  const credits = Math.round(scored * COST_PER_CALL * 10) / 10;
  return {
    id: run.id,
    run_test_id: env.runTestId,
    name: env.name,
    status: run.state,
    started_at: run.startedAt,
    completed_at: run.completedAt,
    evals_updated_at: run.completedAt,
    ordinal: run.n,
    agent_version: `v${run.agent}`,
    environment_version: pin(env, "environment", run.env),
    suite_version: pin(env, "suite", run.suite),
    pinned_agent_version: pin(env, "agent", run.agent),
    agent_differs: false,
    comparison_mark: run.mark ?? null,
    capability_snapshot: null,
    readiness_selection: null,
    split: null,
    locked_version: null,
    build_notice: null,
    stop: null,
    status_reason: run.reason ?? null,
    selected_scenario_keys: [
      ...new Set(calls.map((call) => call.source_scenario_key)),
    ],
    trials: run.trials,
    connected_calls: scored,
    seed: "42",
    agent_type: env.type === "voice" ? "voice" : "text",
    resume: {
      resumable: Boolean(outcomes.cancelled),
      finished: scored,
      unfinished: outcomes.cancelled,
      history: run.resumed ?? [],
    },
    summary: summaryOf(calls),
    fix_run: null,
    must_pass_failed: suite
      .filter((one) => one.mustPass && failed.has(one.key))
      .map((one) => one.name),
    regrade_available: null,
    capacity_queue: null,
    scenarios_total:
      counts.passed +
      counts.flaky +
      counts.failed +
      counts.running +
      counts.not_scored,
    scenarios_passed: counts.passed,
    scenarios_flaky: counts.flaky,
    scenarios_failed: counts.failed,
    scenarios_running: counts.running,
    scenarios_not_scored: counts.not_scored,
    scenario_pass_rate: rate,
    cost: {
      credits,
      basis: "list_rate",
      state: run.state === "running" ? "running" : "final",
      max_credits: null,
      limit_reached_at: null,
      stopped_by: null,
      not_started: 0,
      final_credits: run.state === "running" ? null : credits,
      cost_final_at: run.completedAt,
      cost_adjusted_at: null,
      late_usage_credits: null,
    },
  };
};
