/* Two to eight runs side by side. The first one is the baseline. */
import { on, reply } from "../../router";
import { runById } from "../world/environments";
import { revisionIn } from "../world/members";
import {
  callsOf,
  percent,
  resultCounts,
  scenarioRowsOf,
} from "../world/results";
import { facetsOf, filterCalls, groupKeys, groupOf } from "./callFilters";
import { executionOf } from "./runRow";
import { callsSummary } from "./runs";
import { parse, withEnv } from "./shared";

const MEASURES = {
  duration: ["duration_seconds", false],
  csat: ["csat", true],
  turns: ["turn_count", null],
  latency: ["latency_ms", false],
  tokens: ["tokens", null],
};

const change = (now, was, higherIsBetter) => {
  if (now == null || was == null || now === was) return null;
  const up = now > was;
  return {
    up,
    better: higherIsBetter == null ? null : up === higherIsBetter,
    change: Math.round(Math.abs(now - was) * 100) / 100,
  };
};

const diffOf = (call, base) => {
  if (!base) return null;
  const goals = (one) =>
    one.sub_goal_results.filter((goal) => goal.passed).length;
  return {
    was: base.outcome,
    sub_goals: change(goals(call), goals(base), true),
    measures: Object.fromEntries(
      Object.entries(MEASURES).map(([key, [field, better]]) => [
        key,
        change(call[field], base[field], better),
      ]),
    ),
    evals: Object.fromEntries(
      call.evaluations.map((one, i) => [
        one.id,
        change(one.score, base.evaluations[i]?.score, true),
      ]),
    ),
  };
};

const RANK = { failed: 0, flaky: 1, passed: 2 };
const movementOf = (results, runs) => {
  const from = RANK[results[runs[0].id].result];
  const steps = runs
    .slice(1)
    .map((run) => RANK[results[run.id].result])
    .filter((v) => v != null);
  if (from == null || !steps.length) return "inconclusive";
  const up = steps.some((v) => v > from);
  const down = steps.some((v) => v < from);
  if (up && down) return "mixed";
  return up ? "improved" : down ? "regressed" : "same";
};
const ORDER = ["regressed", "mixed", "improved", "inconclusive", "same"];

const compare = withEnv((env, { query }) => {
  const runs = String(query.runs || "")
    .split(",")
    .map(runById)
    .filter(Boolean);
  if (runs.length < 2) return reply(400, { detail: "Pick at least two runs." });
  const [baseline] = runs;
  const filters = parse(query.filters, {});
  const calls = new Map(
    runs.map((run) => [
      run.id,
      filterCalls(callsOf(env, run), query.search, filters),
    ]),
  );
  const byRun = new Map(
    runs.map((run) => [
      run.id,
      new Map(scenarioRowsOf(calls.get(run.id)).map((row) => [row.key, row])),
    ]),
  );
  const keys = env.scenarios
    .map((one) => one.key)
    .filter((key) => runs.some((run) => byRun.get(run.id).has(key)));

  const rows = keys.map((key) => {
    const scenario = env.scenarios.find((one) => one.key === key);
    const results = Object.fromEntries(
      runs.map((run) => {
        const row = byRun.get(run.id).get(key);
        return [
          run.id,
          {
            result: row?.result ?? "not_run",
            trials_passed: row?.passed ?? 0,
            trials_scored: row?.scored ?? 0,
            trials_run: row?.trials.length ?? 0,
            cause:
              row?.trials.find((one) => one.outcome === "failed")
                ?.outcome_reason ?? null,
          },
        ];
      }),
    );
    const trials = Math.max(
      ...runs.map((run) => byRun.get(run.id).get(key)?.trials.length ?? 0),
    );
    const first = runs
      .map((run) => byRun.get(run.id).get(key)?.trials[0])
      .find(Boolean);
    return {
      row_id: key,
      scenario_key: key,
      scenario: scenario.name,
      use_case: scenario.useCase,
      persona: scenario.persona.name,
      persona_details: first.persona_details,
      situation: scenario.situation,
      ideal_outcome: scenario.outcome,
      trials: Array.from({ length: trials }, (_, i) => ({
        trial_index: i + 1,
        calls: Object.fromEntries(
          runs.map((run) => {
            const call = byRun.get(run.id).get(key)?.trials[i];
            const base = byRun.get(baseline.id).get(key)?.trials[i];
            return [
              run.id,
              call
                ? [
                    {
                      ...call,
                      diff: run === baseline ? null : diffOf(call, base),
                    },
                  ]
                : [],
            ];
          }),
        ),
      })),
      movement: movementOf(results, runs),
      results,
      edited_run_ids: runs
        .slice(1)
        .filter(
          (run) =>
            revisionIn(env, run.suite, key) !==
            revisionIn(env, baseline.suite, key),
        )
        .map((run) => run.id),
      unverified_run_ids: [],
    };
  });

  const latest = runs.at(-1);
  const statusCounts = {
    all: rows.length,
    ...resultCounts([...byRun.get(latest.id).values()]),
  };
  const wanted = filters.scenario_result ?? filters.result;
  const kept = wanted?.length
    ? rows.filter((row) =>
        runs.some((run) => wanted.includes(row.results[run.id].result)),
      )
    : rows;
  if (query.ordering !== "scenario") {
    kept.sort((a, b) => ORDER.indexOf(a.movement) - ORDER.indexOf(b.movement));
  }
  const by = query.group_by || "goal";
  const goals = [
    ...new Set(
      kept.flatMap((row) => {
        const call = Object.values(row.trials[0].calls).flat()[0];
        return groupKeys(call, by);
      }),
    ),
  ];
  const size = Number(query.page_size) || 25;
  const page = Number(query.page) || 1;
  // A group's rows stay together, so paging follows the groups.
  const inGroup = (row, goal) =>
    groupKeys(Object.values(row.trials[0].calls).flat()[0], by).includes(goal);
  const sorted = goals.flatMap((goal) =>
    kept.filter((row) => inGroup(row, goal)),
  );
  const shown = [...new Set(sorted)].slice((page - 1) * size, page * size);

  return {
    baseline_execution_id: baseline.id,
    runs: runs.map((run) => {
      const mine = calls.get(run.id);
      const counts = resultCounts([...byRun.get(run.id).values()]);
      const scored = counts.passed + counts.flaky + counts.failed;
      const summary = callsSummary(mine);
      return {
        execution: executionOf(env, run),
        is_baseline: run === baseline,
        comparability: { comparable: true, reasons: [] },
        summary,
        status_counts: summary.outcomes,
        histograms: {},
        scenario_pass_rate: percent(counts.passed, scored),
        scenario_result_counts: { ...counts, scored },
      };
    }),
    evaluation_columns: env.evals.map((one) => ({
      id: one.id,
      name: one.name,
      kind: "evaluation",
      subject_kind: "task",
    })),
    facets: facetsOf(runs.flatMap((run) => callsOf(env, run))),
    level_labels: {},
    changed_count: rows.filter((row) => row.movement !== "same").length,
    scenario_status_counts: statusCounts,
    count: kept.length,
    page,
    page_size: size,
    total_pages: Math.max(1, Math.ceil(kept.length / size)),
    groups: goals.map((goal) => {
      const mine = kept.filter((row) => inGroup(row, goal));
      return {
        key: goal,
        label: goal,
        row_ids: mine
          .filter((row) => shown.includes(row))
          .map((row) => row.row_id),
        row_count: mine.length,
        runs: Object.fromEntries(
          runs.map((run) => [
            run.id,
            groupOf(
              goal,
              calls
                .get(run.id)
                .filter((call) => groupKeys(call, by).includes(goal)),
            ),
          ]),
        ),
      };
    }),
    rows: shown,
  };
});

export const compareRoutes = [
  on("get /simulate/api/harness-environments/{id}/compare-runs/", compare),
];
