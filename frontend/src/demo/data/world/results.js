/* What happened on each call. A call's result depends only on the scenario and
   the agent version, so the run list, run page, compare and history agree. */
import { MINUTE, chance, uid } from "../../ids";
import { membersOf } from "./members";
import { versionOf } from "./environments";

const LIVE = new Set(["queued", "in_progress"]);
const NOT_SCORED = new Set(["queued", "in_progress", "cancelled", "error"]);

const outcomeOf = (env, run, scenario, trial, place) => {
  // An epoch's check run says how many trials of each scenario passed.
  if (run.passes)
    return trial <= run.passes[scenario.key] ? "passed" : "failed";
  if (run.finished != null && place >= run.finished) {
    if (run.state !== "running") return "cancelled";
    return place < run.finished + (run.live ?? 0) ? "in_progress" : "queued";
  }
  const { level = 0.7 } = versionOf(env, "agent", run.agent);
  // The newest refund policy catches the agent out on three edited cases.
  const stricter =
    env.key === "store" &&
    run.env === 4 &&
    scenario.useCase.startsWith("Refund")
      ? 0.12
      : 0;
  const wobble = (chance(`${scenario.key}:${run.agent}:${trial}`) - 0.5) * 0.16;
  return scenario.hard + stricter + wobble <= level ? "passed" : "failed";
};

const subGoalResults = (scenario, outcome) =>
  scenario.subGoals.map((goal, i) => {
    const last = i === scenario.subGoals.length - 1;
    const passed = NOT_SCORED.has(outcome)
      ? null
      : outcome === "passed" || !last;
    return {
      name: goal.name,
      display_name: goal.what,
      passed,
      ...(passed === null
        ? { verdict: "pending", result: "unmeasured" }
        : { verdict: passed ? "passed" : "failed" }),
      reason: passed === false ? scenario.failure : "",
      evidence: passed === false ? [scenario.failure] : [],
      subject_kind: "task",
    };
  });

const evaluationsOf = (env, scenario, outcome, seed) =>
  env.evals.map((one, i) => {
    if (NOT_SCORED.has(outcome)) {
      return {
        id: one.id,
        name: one.name,
        type: "score",
        value: null,
        score: null,
        passed: null,
        reason: "",
        status: LIVE.has(outcome) ? "pending" : "skipped",
        required: one.required,
        subject_kind: "task",
      };
    }
    // The first eval always agrees with the result; the others mostly do.
    const good =
      outcome === "passed" || (i > 0 && chance(`${seed}:${i}`) > 0.45);
    const score = good
      ? 0.82 + chance(`${seed}:${i}:s`) * 0.17
      : 0.12 + chance(`${seed}:${i}:s`) * 0.3;
    return {
      id: one.id,
      name: one.name,
      type: "score",
      value: { score: Math.round(score * 100) / 100 },
      score: Math.round(score * 100) / 100,
      passed: good,
      reason: good ? `${scenario.outcome}` : scenario.failure,
      status: "succeeded",
      required: one.required,
      subject_kind: "task",
    };
  });

export const personaDetails = (persona) => ({
  name: persona.name,
  voice: persona.accent,
  age: persona.age,
  traits: [persona.personality, persona.style],
});

const buildCall = (env, run, scenario, trial, place) => {
  const id = uid(`${run.id}:${scenario.key}:${trial}`);
  const outcome = outcomeOf(env, run, scenario, trial, place);
  const done = !NOT_SCORED.has(outcome);
  const voice = env.type === "voice";
  const n = (name, from, to) =>
    Math.round(from + chance(`${id}:${name}`) * (to - from));
  const started =
    Date.parse(run.startedAt) + Math.floor(place / 8) * 2.5 * MINUTE;
  const seconds = done ? (voice ? n("s", 70, 260) : n("s", 24, 110)) : null;
  const tokens = done ? n("tok", 1900, 6200) : null;
  const llm = done ? Math.round(tokens * 0.03) / 100 : null;
  const cost = done ? llm + (voice ? seconds * 0.06 : 0) : null;
  return {
    id,
    scenario: scenario.name,
    scenario_details: scenario.situation,
    goal: scenario.useCase,
    ideal_outcome: scenario.outcome,
    conversation_branch: null,
    persona: scenario.persona.name,
    persona_attribution: null,
    persona_details: personaDetails(scenario.persona),
    sub_goals: scenario.subGoals.map((goal) => goal.what),
    sub_goal_results: subGoalResults(scenario, outcome),
    harness_outcome_status: done ? outcome : null,
    source_scenario_key: scenario.key,
    trial_index: trial,
    attempt_number: 1,
    outcome,
    required_evals_failed: outcome === "failed" ? [env.evals[0].name] : [],
    outcome_reason: outcome === "failed" ? scenario.failure : null,
    execution_status:
      { queued: "pending", in_progress: "ongoing", cancelled: "cancelled" }[
        outcome
      ] ?? "completed",
    modality: voice ? "voice" : "text",
    provider: voice ? "vapi" : null,
    started_at:
      outcome === "queued" || outcome === "cancelled"
        ? null
        : new Date(started).toISOString(),
    completed_at: done
      ? new Date(started + seconds * 1000).toISOString()
      : null,
    duration_seconds: seconds,
    latency_ms: done ? n("l", 620, 1900) : null,
    avg_stop_time_after_interruption: voice && done ? n("st", 220, 800) : null,
    ai_interruption_count: voice && done ? n("ai", 0, 3) : null,
    turn_count: done ? n("t", 6, 16) : null,
    tokens,
    cost_cents: done ? Math.round(cost * 100) / 100 : null,
    cost_breakdown_cents: {
      stt: voice && done ? Math.round(seconds * 2) / 100 : null,
      llm,
      tts: voice && done ? Math.round(seconds * 4) / 100 : null,
      storage: null,
      customer: null,
    },
    csat: done
      ? outcome === "passed"
        ? n("c", 78, 98) / 10
        : n("c", 20, 55) / 10
      : null,
    ended_reason: done ? "customer_ended" : null,
    error_message: null,
    evaluations: evaluationsOf(env, scenario, outcome, id),
    scoring_status: done
      ? "succeeded"
      : LIVE.has(outcome)
        ? "pending"
        : "not_applicable",
    csat_status: done
      ? "succeeded"
      : LIVE.has(outcome)
        ? "pending"
        : "not_applicable",
    csat_reason: null,
    failure_domain: outcome === "failed" ? "agent" : null,
    failure_code: null,
    background_noise: null,
    background_noise_label: null,
    background_noise_on: voice ? false : null,
  };
};

const cache = new Map();
/** Every call of a run, scenario by scenario. */
export const callsOf = (env, run) => {
  const key = `${run.id}:${run.state}:${run.finished ?? "all"}`;
  if (!cache.has(key)) {
    const scenarios = membersOf(env, run.suite).filter(
      (one) => !run.only || run.only.includes(one.key),
    );
    cache.set(
      key,
      scenarios.flatMap((scenario, i) =>
        Array.from({ length: run.trials }, (_, t) =>
          buildCall(env, run, scenario, t + 1, i * run.trials + t),
        ),
      ),
    );
  }
  return cache.get(key);
};

export const countOutcomes = (calls) => {
  const counts = {
    queued: 0,
    in_progress: 0,
    passed: 0,
    failed: 0,
    error: 0,
    cancelled: 0,
    inconclusive: 0,
    no_score: 0,
  };
  calls.forEach((call) => {
    counts[call.outcome] += 1;
  });
  return counts;
};

export const percent = (part, whole) =>
  whole ? Math.round((part / whole) * 1000) / 10 : null;

const stats = (values, total) => {
  const sorted = values.filter((v) => v != null).sort((a, b) => a - b);
  const at = (p) =>
    sorted.length
      ? sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * p))]
      : null;
  const sum = sorted.reduce((all, v) => all + v, 0);
  return {
    average: sorted.length
      ? Math.round((sum / sorted.length) * 100) / 100
      : null,
    p50: at(0.5),
    p75: at(0.75),
    p90: at(0.9),
    p95: at(0.95),
    p99: at(0.99),
    measured: sorted.length,
    total,
    sum,
  };
};
const plain = ({ sum: _sum, ...rest }) => rest;
const withTotal = ({ sum, ...rest }) => ({
  ...rest,
  total_value: rest.measured ? Math.round(sum * 100) / 100 : null,
});

/** The totals block the run page, compare and groups all carry. */
export const summaryOf = (calls) => {
  const outcomes = countOutcomes(calls);
  const measured = outcomes.passed + outcomes.failed;
  const of = (key) =>
    stats(
      calls.map((call) => call[key]),
      calls.length,
    );
  return {
    total: calls.length,
    outcomes,
    measured,
    pass_rate: percent(outcomes.passed, measured),
    duration: plain(of("duration_seconds")),
    latency: plain(of("latency_ms")),
    tokens: withTotal(of("tokens")),
    cost_cents: withTotal(of("cost_cents")),
  };
};

/** One line per scenario, with its trials. */
export const scenarioRowsOf = (calls) => {
  const byKey = new Map();
  calls.forEach((call) => {
    const list = byKey.get(call.source_scenario_key) ?? [];
    list.push(call);
    byKey.set(call.source_scenario_key, list);
  });
  return [...byKey.values()].map((trials) => {
    const passed = trials.filter((one) => one.outcome === "passed").length;
    const scored = trials.filter((one) => !NOT_SCORED.has(one.outcome)).length;
    const live = trials.some((one) => LIVE.has(one.outcome));
    return {
      key: trials[0].source_scenario_key,
      trials,
      passed,
      scored,
      result: live
        ? "running"
        : !scored
          ? "not_scored"
          : passed === scored
            ? "passed"
            : passed
              ? "flaky"
              : "failed",
    };
  });
};

export const resultCounts = (rows) => {
  const counts = { passed: 0, flaky: 0, failed: 0, running: 0, not_scored: 0 };
  rows.forEach((row) => {
    counts[row.result] += 1;
  });
  return counts;
};

/** Scenarios that passed every trial, over those with a score. */
export const scenarioPassRate = (counts) =>
  percent(counts.passed, counts.passed + counts.flaky + counts.failed);
