/* The run's Analytics tab, computed from its calls. */
import { newestFirst } from "../world/environments";
import {
  callsOf,
  countOutcomes,
  percent,
  scenarioRowsOf,
  summaryOf,
} from "../world/results";
import { conversationOf } from "./callTranscript";

const share = (part, whole) =>
  whole ? Math.round((part / whole) * 1000) / 10 : 0;
const binned = (values, edges, label, danger) =>
  edges.slice(0, -1).map((low, i) => ({
    label: label(low, edges[i + 1]),
    lower: low,
    upper: edges[i + 1],
    count: values.filter(
      (v) =>
        v >= low &&
        (v < edges[i + 1] || (i === edges.length - 2 && v <= edges[i + 1])),
    ).length,
    danger: danger(low),
  }));

const breakdown = (key, label, segments) => {
  const total = segments.reduce((sum, [, count]) => sum + count, 0);
  const rows = segments
    .filter(([, count]) => count)
    .map(([name, count, statuses]) => ({
      label: name,
      count,
      share: share(count, total),
      ...(statuses && { statuses }),
    }));
  return {
    key,
    label,
    total,
    segments: rows,
    headline: rows[0] ?? { label: "None", count: 0, share: 0 },
  };
};

export const analyticsOf = (env, run) => {
  const calls = callsOf(env, run);
  const done = calls.filter((call) => call.duration_seconds != null);
  const summary = summaryOf(calls);
  const outcomes = countOutcomes(calls);
  const rate = summary.pass_rate;
  const metric = (key, label, value, unit, measured = done.length) => ({
    key,
    label,
    value,
    unit,
    measured,
    total: calls.length,
    note: "",
    no_score: false,
  });
  const csats = done.map((call) => call.csat);
  const latencies = done.map((call) => call.latency_ms);
  const satisfied = csats.filter((v) => v >= 8).length;
  const target = 1500;
  const slow = latencies.filter((v) => v >= target).length;
  const slot = (key) => ({
    average: summary[key].average,
    measured: summary[key].measured,
    max: summary[key].p99,
    p50: summary[key].p50,
    p90: summary[key].p90,
    p99: summary[key].p99,
  });
  const tools = new Map();
  done.forEach((call) =>
    conversationOf(env, call).functionCalls.forEach((one) =>
      tools.set(one.name, (tools.get(one.name) ?? 0) + 1),
    ),
  );
  const volume = [...tools].map(([name, invocations]) => ({
    name,
    invocations,
    measured: invocations,
    failures: 0,
    failure_rate: 0,
    failure_label: "",
  }));
  const ranked = (key) =>
    [...done]
      .sort((a, b) => b[key] - a[key])
      .slice(0, 8)
      .map((call, i) => ({
        rank: i + 1,
        id: call.id,
        label: call.scenario,
        axis_label: call.scenario,
        value: call[key],
        modality: call.modality,
        provider: call.provider,
      }));
  const previous = newestFirst(env.runs).find(
    (one) => one.n < run.n && one.state === "completed",
  );
  const before = new Map(
    previous
      ? scenarioRowsOf(callsOf(env, previous)).map((row) => [
          row.key,
          row.result,
        ])
      : [],
  );
  const shared = scenarioRowsOf(calls).filter(
    (row) => before.has(row.key) && row.scored,
  );
  const cost = summary.cost_cents.total_value;
  const voice = env.type === "voice";
  const average = (key) => {
    const values = done.map((call) => call[key]).filter((v) => v != null);
    return values.length
      ? Math.round((values.reduce((a, b) => a + b, 0) / values.length) * 10) /
          10
      : null;
  };
  const costPart = (key) => {
    const values = done
      .map((call) => call.cost_breakdown_cents[key])
      .filter((v) => v != null);
    return {
      total: values.length
        ? Math.round(values.reduce((a, b) => a + b, 0) * 100) / 100
        : null,
      measured: values.length,
      calls: calls.length,
    };
  };
  const costParts = Object.fromEntries(
    ["stt", "llm", "tts", "storage", "customer"].map((key) => [
      key,
      costPart(key),
    ]),
  );
  const costSum = ["llm", "tts", "stt"].reduce(
    (sum, key) => sum + (costParts[key].total ?? 0),
    0,
  );
  const goodCalls = done.filter((call) =>
    call.evaluations.every((one) => one.passed),
  ).length;
  return {
    dashboard: {
      metrics: [
        metric("pass_rate", "Pass rate", rate, "percent", summary.measured),
        metric(
          "csat",
          "CSAT",
          csats.length
            ? Math.round(
                (csats.reduce((a, b) => a + b, 0) / csats.length) * 10,
              ) / 10
            : null,
          "number",
        ),
        metric("trial_pass", "Trial pass", rate, "percent", summary.measured),
        metric("drop_off", "Drop-off", done.length ? 0 : null, "percent"),
        metric(
          "cost_per_pass",
          "Cost / pass",
          outcomes.passed ? cost / outcomes.passed : null,
          "cents",
        ),
        metric("total", "Total calls", calls.length, "number"),
        metric("agent_latency", "Agent latency", summary.latency.average, "ms"),
        ...(voice
          ? [
              metric(
                "stop",
                "Agent stop latency",
                average("avg_stop_time_after_interruption"),
                "ms",
              ),
            ]
          : []),
        metric("duration", "Avg duration", summary.duration.average, "seconds"),
        metric("turns", "Avg turns", average("turn_count"), "number"),
      ],
      breakdowns: [
        breakdown("goal_outcome", "Goal outcome", [
          ["Passed", outcomes.passed, ["passed"]],
          ["Failed", outcomes.failed, ["failed"]],
          [
            "Not finished",
            outcomes.cancelled + outcomes.queued + outcomes.in_progress,
            ["cancelled"],
          ],
        ]),
        breakdown("disconnection", "How calls ended", [
          ["Customer ended the call", done.length],
          ["Not finished", calls.length - done.length],
        ]),
      ],
      voice_slos: [],
      interruptions: { total: null, measured: 0, average: null },
      series: done.slice(0, 40).map((call) => ({
        label: call.scenario,
        started_at: call.started_at,
        calls: 1,
        latency_ms: call.latency_ms,
        duration_ms: call.duration_seconds * 1000,
        llm_cents: call.cost_breakdown_cents.llm,
        tts_cents: call.cost_breakdown_cents.tts,
        stt_cents: call.cost_breakdown_cents.stt,
        storage_cents: null,
      })),
      series_limit: 40,
      series_mode: "calls",
      agent_latency_percentiles: [50, 90, 99].map((p) => ({
        percentile: p,
        value: summary.latency[`p${p}`],
      })),
      latency_percentiles: [50, 90, 99].map((p) => ({
        percentile: p,
        value: summary.latency[`p${p}`],
      })),
      distributions: [
        { key: "latency_ms", ...slot("latency") },
        { key: "duration_seconds", ...slot("duration") },
      ],
      csat: {
        bins: binned(
          csats,
          [0, 2, 4, 6, 8, 10],
          (a, b) => `${a}-${b}`,
          (low) => low < 4,
        ),
        measured: csats.length,
        total: calls.length,
        satisfied,
        satisfied_percent: percent(satisfied, csats.length),
        agreement: {
          compared: csats.length,
          agreed: csats.length,
          percent: csats.length ? 100 : null,
        },
      },
      agent_response_time: {
        bins: binned(
          latencies,
          [500, 800, 1100, 1500, 2000],
          (a, b) => `${a}-${b} ms`,
          (low) => low >= target,
        ),
        measured: latencies.length,
        total: calls.length,
        target_ms: target,
        p50: summary.latency.p50,
        p95: summary.latency.p95,
        at_or_above_target: slow,
        at_or_above_target_percent: percent(slow, latencies.length),
      },
      pipeline_cost: [
        ["llm", "LLM"],
        ["tts", "TTS"],
        ["stt", "STT"],
      ].map(([key, label]) => ({
        key,
        label,
        total_cents: costParts[key].total,
        share: costParts[key].total
          ? share(costParts[key].total, costSum)
          : null,
      })),
      tools: {
        total_invocations: volume.reduce(
          (sum, one) => sum + one.invocations,
          0,
        ),
        total_tools: volume.length,
        volume,
        failures: volume,
      },
      slowest_tasks: ranked("duration_seconds"),
      most_expensive_tasks: ranked("cost_cents"),
      unavailable_features: [],
      evaluation_summary: {
        graders: env.evals.length,
        passed: goodCalls,
        measured: done.length,
        pass_rate: percent(goodCalls, done.length),
        errored_checks: 0,
      },
      use_case_risk: [...new Set(calls.map((call) => call.goal))].map(
        (goal) => ({
          ...countOutcomes(calls.filter((call) => call.goal === goal)),
          scenario: goal,
        }),
      ),
      run_health: {
        show_banner: false,
        attempted: done.length,
        ran_cleanly: done.length,
        connected: done.length,
        errored: 0,
        not_evaluated: 0,
        eval_errors: 0,
      },
      comparison: {
        available: Boolean(previous),
        previous_execution_id: previous?.id ?? null,
        shared_scenarios: shared.length,
        newly_passing: shared
          .filter(
            (row) =>
              row.result === "passed" && before.get(row.key) !== "passed",
          )
          .map((row) => row.trials[0].scenario),
        newly_failing: shared
          .filter(
            (row) =>
              row.result === "failed" && before.get(row.key) === "passed",
          )
          .map((row) => row.trials[0].scenario),
      },
      goal_count: new Set(calls.map((call) => call.goal)).size,
    },
    execution: {
      id: run.id,
      name: env.name,
      started_at: run.startedAt,
      completed_at: run.completedAt,
    },
    summary: {
      ...summary,
      trials_passed: outcomes.passed,
      trials_evaluated: summary.measured,
      trials_inconclusive: 0,
      trials_excluded_not_comparable: 0,
      trial_pass_rate: rate,
      evaluators: env.evals.length,
      outcome_status:
        run.state === "running"
          ? "running"
          : outcomes.failed
            ? "failed"
            : "passed",
    },
    scenario_risk: scenarioRowsOf(calls)
      .filter((row) => row.scored)
      .map((row) => ({
        ...summaryOf(row.trials),
        scenario: row.trials[0].scenario,
        scenario_key: row.key,
      }))
      .sort((a, b) => a.pass_rate - b.pass_rate),
    turn_distribution: [...Map.groupBy(done, (call) => call.turn_count)]
      .sort(([a], [b]) => a - b)
      .map(([turn_count, list]) => ({ ...countOutcomes(list), turn_count })),
    evaluations: env.evals.map((one) => {
      const scored = done.map((call) =>
        call.evaluations.find((result) => result.id === one.id),
      );
      const passed = scored.filter((result) => result.passed).length;
      return {
        id: one.id,
        name: one.name,
        passed,
        failed: scored.length - passed,
        measured: scored.length,
        errored: 0,
        input_missing: 0,
        missing: calls.length - scored.length,
        pass_rate: percent(passed, scored.length),
        average_score: scored.length
          ? Math.round(
              (scored.reduce((sum, result) => sum + result.score, 0) /
                scored.length) *
                100,
            ) / 100
          : null,
        required: Boolean(one.required),
      };
    }),
    failure_breakdown: [
      ...Map.groupBy(
        calls.filter((call) => call.outcome === "failed"),
        (call) => call.outcome_reason,
      ),
    ].map(([reason, list]) => ({
      reason,
      failures: list.length,
      share: share(list.length, outcomes.failed),
    })),
    distributions: {
      duration_seconds: summary.duration,
      latency_ms: summary.latency,
      tokens: summary.tokens,
      cost_cents: summary.cost_cents,
    },
    cost_breakdown_cents: costParts,
    provider_breakdown: voice ? [{ ...summary, provider: "vapi" }] : [],
    modality_breakdown: [{ ...summary, modality: voice ? "voice" : "text" }],
    trends: newestFirst(env.runs)
      .filter((one) => one.n <= run.n)
      .slice(0, 10)
      .reverse()
      .map((one) => ({
        ...summaryOf(callsOf(env, one)),
        execution_id: one.id,
        started_at: one.startedAt,
        excluded_not_comparable: 0,
      })),
  };
};
