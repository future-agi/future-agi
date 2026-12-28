/* Runs of an environment: the list, one run, its calls, and the actions on it. */
import { newId, nowIso } from "../../ids";
import { on, reply } from "../../router";
import {
  ENVIRONMENTS,
  envByRunTest,
  envOfRun,
  newestFirst,
  runById,
} from "../world/environments";
import { membersOf } from "../world/members";
import {
  callsOf,
  countOutcomes,
  percent,
  resultCounts,
  scenarioRowsOf,
  summaryOf,
} from "../world/results";
import { sandboxLog } from "./sandboxLog";
import { analyticsOf } from "./runAnalytics";
import { conversationOf } from "./callTranscript";
import { facetsOf, filterCalls, groupsOf } from "./callFilters";
import { defaultsOf, pin, parse, withEnv, numberOf } from "./shared";
import { executionOf, runListItem } from "./runRow";

const missing = () => reply(404, { detail: "This run was not found." });
export const withRun =
  (handler, name = "test_execution_id") =>
  (request) => {
    const id = request.params[name];
    const env = envOfRun(id);
    return env ? handler(env, runById(id), request) : missing();
  };

const listRuns = ({ params, query }) => {
  const env = envByRunTest(params.run_test_id);
  if (!env)
    return {
      count: 0,
      next: null,
      previous: null,
      results: [],
      total_pages: 1,
      current_page: 1,
    };
  const wanted = query.ids ? new Set(String(query.ids).split(",")) : null;
  const runs = newestFirst(env.runs).filter(
    (run) => !wanted || wanted.has(run.id),
  );
  const limit = Number(query.limit) || 25;
  const page = Number(query.page) || 1;
  const pages = Math.max(1, Math.ceil(runs.length / limit));
  return {
    count: runs.length,
    next: page < pages ? `?page=${page + 1}` : null,
    previous: page > 1 ? `?page=${page - 1}` : null,
    total_pages: pages,
    current_page: page,
    results: runs
      .slice((page - 1) * limit, page * limit)
      .map((run) => runListItem(env, run)),
    covered_scenario_count: env.scenarios.length,
  };
};

const scoringOf = (calls) => {
  const count = (status) =>
    calls.filter((one) => one.scoring_status === status).length;
  return {
    not_applicable: count("not_applicable"),
    pending: count("pending"),
    succeeded: count("succeeded"),
    failed: 0,
    timed_out: 0,
  };
};

export const callsSummary = (calls) => ({
  ...summaryOf(calls),
  scoring: scoringOf(calls),
  live_web_metrics: null,
  has_step_trajectories: false,
});

const mean = (values) => {
  const real = values.filter((v) => v != null);
  return real.length
    ? Math.round((real.reduce((a, b) => a + b, 0) / real.length) * 10) / 10
    : null;
};

const scenarioRow = (env, row) => {
  const first = row.trials[0];
  const failed = row.trials.find((one) => one.outcome === "failed");
  return {
    scenario_key: row.key,
    scenario: first.scenario,
    goal: first.goal,
    result: row.result,
    trials_passed: row.passed,
    trials_scored: row.scored,
    trials_total: row.trials.length,
    trials: row.trials.map((one) => ({
      trial_index: one.trial_index,
      outcome: one.outcome,
      call_execution_id: one.id,
    })),
    metrics: Object.fromEntries(
      [
        "duration_seconds",
        "latency_ms",
        "turn_count",
        "tokens",
        "cost_cents",
      ].map((key) => [key, mean(row.trials.map((one) => one[key]))]),
    ),
    cause: failed?.outcome_reason ?? null,
    csat: mean(row.trials.map((one) => one.csat)),
    csat_status: first.csat_status,
    csat_scored: row.scored,
    evaluations: env.evals.map((one, i) => {
      const cells = row.trials
        .map((trial) => trial.evaluations[i])
        .filter((cell) => cell.passed != null);
      const passed = cells.filter((cell) => cell.passed).length;
      const mean100 = mean(cells.map((cell) => cell.score * 100));
      return {
        id: one.id,
        name: one.name,
        type: "score",
        required: one.required,
        passed,
        failed: cells.length - passed,
        scored: cells.length,
        total: row.trials.length,
        score_mean: mean100 == null ? null : mean100 / 100,
        status: cells.length ? "succeeded" : first.evaluations[i].status,
        reason:
          cells.find((cell) => !cell.passed)?.reason ?? cells[0]?.reason ?? "",
        subject_kind: "task",
        values: {},
      };
    }),
  };
};

const listCalls = withRun((env, run, { query }) => {
  const filters = parse(query.filters, {});
  const calls = filterCalls(callsOf(env, run), query.search, filters);
  const byScenario = query.rows === "scenarios";
  let rows = scenarioRowsOf(calls);
  const counts = resultCounts(rows);
  if (byScenario && filters.result?.length) {
    rows = rows.filter((row) => filters.result.includes(row.result));
  }
  const size = Number(query.page_size) || 100;
  const page = Number(query.page) || 1;
  const all = byScenario ? rows : calls;
  const shown = all.slice((page - 1) * size, page * size);
  return {
    execution: executionOf(env, run),
    summary: callsSummary(calls),
    rows: byScenario ? "scenarios" : "calls",
    count: all.length,
    page,
    page_size: size,
    total_pages: Math.max(1, Math.ceil(all.length / size)),
    results: byScenario ? shown.flatMap((row) => row.trials) : shown,
    scenarios: byScenario ? shown.map((row) => scenarioRow(env, row)) : [],
    result_counts: counts,
    level_labels: {},
    status_counts: countOutcomes(calls),
    groups: groupsOf(
      byScenario ? rows.flatMap((row) => row.trials) : calls,
      query.group_by,
    ),
    facets: facetsOf(callsOf(env, run)),
    evaluation_columns: [
      ...env.evals.map((one) => ({
        id: one.id,
        name: one.name,
        kind: "evaluation",
        subject_kind: "task",
      })),
    ],
  };
});

const runLog = (env, run) => {
  const calls = callsOf(env, run);
  const done = calls.filter((call) => call.completed_at);
  return sandboxLog({
    id: `sample-run-${run.n}`,
    scope: "run",
    title: `Run ${run.n}`,
    startedAt: run.startedAt,
    finishedAt: run.completedAt ?? null,
    outcome: { failed: "failed", cancelled: "stopped" }[run.state],
    steps: [
      { id: "start", name: "Start", lines: [`Started ${env.name}`] },
      {
        id: "scenarios",
        name: "Run scenarios",
        running: !run.completedAt,
        lines: done.map((call) => `${call.scenario}: ${call.outcome}`),
      },
      ...(run.completedAt
        ? [
            {
              id: "score",
              name: "Score",
              lines: [`${done.length} of ${calls.length} scored`],
            },
          ]
        : []),
    ],
  });
};

const findCall = (id) => {
  for (const env of ENVIRONMENTS) {
    for (const run of [...env.runs, ...env.checkRuns]) {
      const call = callsOf(env, run).find((one) => one.id === id);
      if (call) return { env, run, call };
    }
  }
  return null;
};

const callDetail = ({ params }) => {
  const found = findCall(params.call_execution_id);
  if (!found) return reply(404, { detail: "This call was not found." });
  const { env, run, call } = found;
  const { transcript, functionCalls } = conversationOf(env, call);
  const voice = env.type === "voice";
  return {
    ...call,
    status: call.execution_status,
    test_execution_id: run.id,
    scenario_id: call.source_scenario_key,
    simulation_call_type: voice ? "voice" : "text",
    start_time: call.started_at,
    timestamp: call.started_at,
    duration: call.duration_seconds,
    overall_score: call.csat,
    transcript,
    eval_metrics: {},
    eval_outputs: {},
    recordings: {},
    call_summary:
      call.outcome_reason ??
      (call.outcome === "passed" ? call.ideal_outcome : null),
    customer_name: call.persona,
    total_tokens: call.tokens,
    input_tokens: call.tokens == null ? null : Math.round(call.tokens * 0.8),
    output_tokens: call.tokens == null ? null : Math.round(call.tokens * 0.2),
    avg_agent_latency: call.latency_ms ?? 0,
    avg_latency_ms: call.latency_ms,
    agent_talk_percentage: voice && call.duration_seconds ? 54 : null,
    function_calls: functionCalls,
    tool_call_count: functionCalls.length,
    call_actors: [],
    participants: [
      { id: null, name: env.agent.name, role: "agent", channel: null },
      { id: null, name: call.persona, role: "customer", channel: null },
    ],
    has_customer: true,
    trial_state: null,
  };
};

export const reliabilityOf = (env, run) => {
  const calls = callsOf(env, run);
  const rows = scenarioRowsOf(calls);
  const counts = resultCounts(rows);
  const outcomes = countOutcomes(calls);
  const evaluated = outcomes.passed + outcomes.failed;
  const scored = counts.passed + counts.flaky + counts.failed;
  const rate = percent(counts.passed, scored);
  const repeated = run.trials > 1 ? scored : 0;
  return {
    trials: run.trials,
    scenarios: rows.length,
    consistent_pass: counts.passed,
    scenarios_failed: counts.failed,
    scenarios_running: counts.running,
    not_scored: counts.not_scored,
    scenario_pass_rate: rate,
    passed_at_least_once: counts.passed + counts.flaky,
    repeated,
    flaky: counts.flaky,
    flip_rate: repeated ? percent(counts.flaky, repeated) : null,
    k: run.trials > 1 ? run.trials : null,
    inconclusive: 0,
    pass_hat_1: percent(outcomes.passed, evaluated),
    pass_hat_k: run.trials > 1 ? rate : null,
    pass_hat_k_scenarios: repeated,
    pass_hat_k_passed: run.trials > 1 ? counts.passed : 0,
    pass_hat_k_excluded: 0,
    excluded_not_comparable: 0,
    trials_passed: outcomes.passed,
    trials_evaluated: evaluated,
    pass_rate_interval: evaluated
      ? {
          low: Math.max(0, percent(outcomes.passed, evaluated) - 8),
          high: Math.min(100, percent(outcomes.passed, evaluated) + 8),
          effective_n: scored,
          scenarios: scored,
          evaluated,
        }
      : null,
    rows: rows.map((row) => {
      const bad = row.trials.find((one) => one.outcome === "failed");
      const last = env.scenarios
        .find((one) => one.key === row.key)
        ?.subGoals.at(-1);
      return {
        ...countOutcomes(row.trials),
        scenario: row.trials[0].scenario,
        scenario_key: row.key,
        runs: row.trials.length,
        evaluated: row.scored,
        pass_rate: percent(row.passed, row.scored),
        verdict: row.result,
        trials: row.trials.map((one) => ({
          trial_index: one.trial_index,
          outcome: one.outcome,
          call_execution_id: one.id,
        })),
        ...(bad && {
          failure_context: {
            failed_checks: [
              {
                name: last?.what ?? "Task",
                kind: "sub_goal",
                reason: bad.outcome_reason,
              },
            ],
            primary_failure_name: last?.what ?? "Task",
            primary_failure_reason: bad.outcome_reason,
            quote: "",
            quote_role: "agent",
            quote_turn: null,
            sample_call_id: bad.id,
          },
        }),
        already_added: false,
        already_drafted: false,
      };
    }),
  };
};

const kpis = withRun((env, run) => {
  const calls = callsOf(env, run);
  const outcomes = countOutcomes(calls);
  const done = calls.filter((call) => call.duration_seconds != null);
  const avg = (key) => mean(done.map((call) => call[key])) ?? 0;
  return {
    total_calls: calls.length,
    completed_calls: done.length,
    scenario_count: new Set(calls.map((call) => call.source_scenario_key)).size,
    started_at: run.startedAt,
    avg_score: percent(outcomes.passed, done.length) ?? 0,
    avg_response: avg("latency_ms"),
    calls_attempted: done.length,
    connected_calls: done.length,
    calls_connected_percentage: percent(done.length, calls.length) ?? 0,
    scenario_graphs: {},
    agent_type: env.type === "voice" ? "voice" : "text",
    is_inbound: env.type === "voice",
    avg_agent_latency: avg("latency_ms"),
    avg_total_tokens: avg("tokens"),
    avg_chat_latency_ms: avg("latency_ms"),
    avg_turn_count: avg("turn_count"),
    avg_csat_score: avg("csat"),
    failed_calls: outcomes.failed,
    debug_failures_connected_calls: done.length,
    failing_calls: outcomes.failed,
    has_debug_failures_analysis: false,
    total_duration: done.reduce((sum, call) => sum + call.duration_seconds, 0),
  };
});

const resumePlan = withRun((env, run) => ({
  unfinished: callsOf(env, run)
    .filter((call) => call.outcome === "cancelled")
    .map((call) => ({
      scenario_key: call.source_scenario_key,
      scenario_name: call.scenario,
      trial_index: call.trial_index,
    })),
  finished_count: callsOf(env, run).filter(
    (call) => call.duration_seconds != null,
  ).length,
  external_action_tools: [],
}));

// A running run finishes a few calls at a time, so the screens move by themselves.
const TICK = 6000;
const LANES = 5;
export const advance = (env, run) => {
  if (run.state !== "running") return;
  const total =
    membersOf(env, run.suite).filter(
      (one) => !run.only || run.only.includes(one.key),
    ).length * run.trials;
  run.tickAt ??= Date.now();
  const steps = Math.floor((Date.now() - run.tickAt) / TICK);
  if (!steps) return;
  run.tickAt += steps * TICK;
  run.finished = Math.min(total, run.finished + steps);
  run.live = Math.min(LANES, total - run.finished);
  if (run.finished >= total) {
    run.state = "completed";
    run.finished = null;
    run.reason = null;
    run.completedAt = nowIso();
    env.updatedAt = run.completedAt;
  }
};
export const advanceAll = () =>
  ENVIRONMENTS.forEach((env) => env.runs.forEach((run) => advance(env, run)));

const resume = (env, run) => {
  const left = callsOf(env, run).filter((call) => call.outcome === "cancelled");
  run.resumed = [
    ...(run.resumed ?? []),
    { at: nowIso(), by: null, calls: left.length },
  ];
  run.state = "running";
  run.reason = null;
  run.completedAt = null;
  run.live = LANES;
  run.tickAt = Date.now();
  return left;
};

const rerunCalls = withRun((env, run) => {
  const left = resume(env, run);
  return {
    message: `${left.length} calls started`,
    test_execution_id: run.id,
    rerun_type: "call_and_eval",
    total_processed: left.length,
    successful_reruns: left.map((call) => call.id),
    failed_reruns: [],
    success_count: left.length,
    failure_count: 0,
    dispatch_error: null,
  };
});

const cancel = withRun((env, run) => {
  run.state = "cancelled";
  run.reason = "stopped";
  run.completedAt = nowIso();
  return { success: true, message: "Run stopped", test_execution_id: run.id };
});

export const startRun = (env, body = {}) => {
  const now = defaultsOf(env);
  const picks = {
    agent: numberOf(env, "agent", body.agent_version_id, now.agent),
    env: numberOf(
      env,
      "environment",
      body.environment_version_id,
      now.environment,
    ),
    suite: numberOf(env, "suite", body.suite_version_id, now.suite),
  };
  let only = body.scenario_ids ?? null;
  if (body.exclude_scenario_ids) {
    only = membersOf(env, picks.suite)
      .map((one) => one.key)
      .filter((key) => !body.exclude_scenario_ids.includes(key));
  }
  if (body.source_run_id) {
    const wanted = body.only === "flaky" ? ["flaky"] : ["failed", "flaky"];
    only = scenarioRowsOf(callsOf(env, runById(body.source_run_id)))
      .filter((row) => wanted.includes(row.result))
      .map((row) => row.key);
  }
  const run = {
    id: newId("run"),
    n: Math.max(0, ...env.runs.map((one) => one.n)) + 1,
    ...picks,
    trials: Number(body.trials) || 1,
    only,
    state: "running",
    finished: 0,
    live: LANES,
    tickAt: Date.now(),
    startedAt: nowIso(),
    completedAt: null,
    by: "Demo user",
  };
  env.runs.push(run);
  return run;
};

const start = withEnv((env, { body }) => {
  const run = startRun(env, body);
  const count = new Set(
    callsOf(env, run).map((call) => call.source_scenario_key),
  ).size;
  return reply(202, {
    environment_id: env.id,
    job_id: env.id,
    run_id: run.id,
    run_test_id: env.runTestId,
    test_execution_id: run.id,
    scenario_count: count,
    trials: run.trials,
    total_calls: count * run.trials,
    state: "running",
    stage: "running",
    max_credits: null,
    versions: {
      agent: pin(env, "agent", run.agent),
      environment: pin(env, "environment", run.env),
      suite: pin(env, "suite", run.suite),
      split: null,
      locked_version: null,
    },
    warnings: [],
    selection: null,
  });
});

const runPlan = withEnv((env, { query }) => {
  const now = defaultsOf(env);
  const suite = numberOf(env, "suite", query.suite_version_id, now.suite);
  const picked = String(query.scenario_ids ?? "")
    .split(",")
    .filter(Boolean);
  const count = picked.length || membersOf(env, suite).length;
  const trials = Number(query.trials) || 1;
  const calls = count * trials;
  return {
    versions: {
      agent: pin(
        env,
        "agent",
        numberOf(env, "agent", query.agent_version_id, now.agent),
      ),
      environment: pin(
        env,
        "environment",
        numberOf(
          env,
          "environment",
          query.environment_version_id,
          now.environment,
        ),
      ),
      suite: pin(env, "suite", suite),
      split: null,
      locked_version: null,
    },
    warnings: [],
    bundle_cached: true,
    blocked_tools: [],
    runnable: env.status === "completed",
    blocked_code: null,
    held_back: 0,
    conversations: calls,
    readiness_lines: [],
    blockers: [],
    trials,
    calls,
    max_executions: 1000,
    cost: {
      available: true,
      reason: null,
      low: Math.round(calls * 0.7),
      high: Math.round(calls * 1.1),
      per_call_low: 0.7,
      per_call_high: 1.1,
      basis_runs: env.runs.length,
      assumptions: [],
      max_allowed: null,
    },
  };
});

const traces = withRun((env, run) => ({
  results: [],
  count: 0,
  test_execution_id: run.id,
}));

const moving = (spec, handler) =>
  on(spec, (request) => {
    advanceAll();
    return handler(request);
  });

const costOf = (env, run) => {
  const { credits, state } = executionOf(env, run).cost;
  const calls = callsOf(env, run).filter((c) => c.duration_seconds != null);
  const line = (action, share, unit) => ({
    action,
    quantity: calls.length,
    unit,
    rate: calls.length
      ? Math.round((credits * share * 100) / calls.length) / 100
      : 0,
    credits: Math.round(credits * share * 10) / 10,
    share,
  });
  return {
    credits_total: credits,
    state: state === "final" ? "final" : "provisional",
    final_reason: null,
    by_action: [
      line("simulation", 0.6, "call"),
      line("evaluations", 0.4, "call"),
    ],
    not_in_total: [
      {
        item: "Agent model",
        status: "customer_hosted",
        amount: null,
        currency: null,
      },
    ],
    history: run.completedAt
      ? [{ at: run.completedAt, event: "Run finished", credits }]
      : [],
  };
};

/* Proposed: PUT …/comparison-mark/ {kind: "bridge" | "baseline" | null}. */
const markRun = withRun((env, run, { body }) => {
  run.mark = body.kind
    ? { kind: body.kind, marked_at: nowIso(), marked_by: "Demo user" }
    : null;
  return { comparison_mark: run.mark };
});

const runTest = ({ params }) => {
  const env = envByRunTest(params.run_test_id);
  if (!env) return reply(404, { detail: "This run was not found." });
  return {
    id: env.runTestId,
    name: env.name,
    description: env.description,
    agent_definition: env.agent.id,
    source_type: "agent_definition",
    enable_tool_evaluation: true,
    scenarios: [],
    simulate_eval_configs: env.evals.map((one) => one.id),
    evals_detail: env.evals.map((one) => ({
      id: one.id,
      name: one.name,
      config: {},
      mapping: {},
      status: "completed",
      eval_type: "score",
      regradable: true,
      editable: true,
    })),
    created_at: env.createdAt,
    updated_at: env.updatedAt,
    deleted: false,
  };
};

export const runRoutes = [
  on(
    "put /simulate/v3/test-executions/{test_execution_id}/comparison-mark/",
    markRun,
  ),
  on("get /simulate/run-tests/{run_test_id}/", runTest),
  moving("get /simulate/run-tests/{run_test_id}/executions/", listRuns),
  moving(
    "get /simulate/v3/test-executions/{test_execution_id}/calls/",
    listCalls,
  ),
  moving("get /simulate/v3/call-executions/{call_execution_id}/", callDetail),
  moving(
    "get /simulate/v3/test-executions/{test_execution_id}/reliability/",
    withRun(reliabilityOf),
  ),
  moving(
    "get /simulate/v3/test-executions/{test_execution_id}/analytics/",
    withRun((env, run) => ({
      ...analyticsOf(env, run),
      reliability: reliabilityOf(env, run),
    })),
  ),
  on(
    "get /simulate/test-executions/{test_execution_id}/grader-agreement/",
    withRun((env, run) => ({ test_execution_id: run.id, graders: [] })),
  ),
  moving("get /simulate/test-executions/{test_execution_id}/kpis/", kpis),
  on(
    "get /simulate/v3/test-executions/{test_execution_id}/resume-plan/",
    resumePlan,
  ),
  on(
    "get /simulate/v3/test-executions/{test_execution_id}/sandbox-logs/",
    withRun(runLog),
  ),
  on("get /simulate/v3/test-executions/{test_execution_id}/traces/", traces),
  // No hand-offs between workers in the sample agents.
  on("get /simulate/v3/call-executions/{call_execution_id}/workers/", () =>
    reply(204, null),
  ),
  on(
    "get /simulate/v3/test-executions/{test_execution_id}/cost/",
    withRun(costOf),
  ),
  on(
    "post /simulate/test-executions/{test_execution_id}/rerun-calls/",
    rerunCalls,
  ),
  on("post /simulate/test-executions/{test_execution_id}/cancel/", cancel),
  on("post /simulate/api/harness-environments/{id}/run/", start),
  on("get /simulate/api/harness-environments/{id}/run-plan/", runPlan),
];
