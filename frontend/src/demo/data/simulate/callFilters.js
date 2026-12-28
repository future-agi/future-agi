/* Search, filters and grouping for a list of calls. */
import {
  percent,
  resultCounts,
  scenarioRowsOf,
  summaryOf,
} from "../world/results";
import { has } from "./shared";

const READ = {
  goal: (call) => [call.goal],
  sub_goal: (call) => call.sub_goals,
  status: (call) => [call.outcome],
  persona: (call) => [call.persona],
  age: (call) => [call.persona_details.age],
  attack: () => [],
  task: (call) => [call.goal],
  scenario: (call) => [call.scenario],
};

export const filterCalls = (calls, search, filters = {}) =>
  calls.filter(
    (call) =>
      (has(call.scenario, search) ||
        has(call.goal, search) ||
        has(call.persona, search)) &&
      Object.entries(filters).every(
        ([key, wanted]) =>
          !READ[key] ||
          !wanted?.length ||
          READ[key](call).some((value) => wanted.includes(value)),
      ),
  );

const facet = (calls, read) => {
  const counts = new Map();
  calls.forEach((call) =>
    read(call).forEach((value) =>
      counts.set(value, (counts.get(value) ?? 0) + 1),
    ),
  );
  return [...counts].map(([value, count]) => ({ value, count }));
};

export const facetsOf = (calls) => ({
  goal: facet(calls, READ.goal),
  sub_goal: facet(calls, READ.sub_goal),
  actor: [],
  status: facet(calls, READ.status),
  persona: facet(calls, READ.persona),
  age: facet(calls, READ.age),
  attack: [],
  task: facet(calls, READ.task),
});

const mean = (values) => {
  const real = values.filter((v) => v != null);
  return real.length
    ? Math.round((real.reduce((a, b) => a + b, 0) / real.length) * 10) / 10
    : null;
};

export const groupOf = (key, calls) => ({
  ...summaryOf(calls),
  key,
  label: key,
  result_ids: calls.map((call) => call.id),
  aggregates: {
    csat: mean(calls.map((call) => call.csat)),
    turns: mean(calls.map((call) => call.turn_count)),
    latency_ms: mean(calls.map((call) => call.latency_ms)),
    avg_stop_time_after_interruption: mean(
      calls.map((call) => call.avg_stop_time_after_interruption),
    ),
    ai_interruptions: mean(calls.map((call) => call.ai_interruption_count)),
    tokens: mean(calls.map((call) => call.tokens)),
    evaluations: Object.fromEntries(
      (calls[0]?.evaluations ?? []).map((one, i) => {
        const cells = calls
          .map((call) => call.evaluations[i])
          .filter((cell) => cell.passed != null);
        const passed = cells.filter((cell) => cell.passed).length;
        return [
          one.id,
          {
            scored: cells.length,
            score_sum: cells.reduce((sum, cell) => sum + cell.score, 0),
            measured: cells.length,
            passed,
            failed: cells.length - passed,
            pass_rate: percent(passed, cells.length),
            average: mean(cells.map((cell) => cell.score * 100)),
          },
        ];
      }),
    ),
  },
  scenario_keys: [...new Set(calls.map((call) => call.source_scenario_key))],
  result_counts: resultCounts(scenarioRowsOf(calls)),
  matched_result_counts: resultCounts(scenarioRowsOf(calls)),
});

export const groupKeys = (call, by = "goal") => (READ[by] ?? READ.goal)(call);

export const groupsOf = (calls, by) => {
  if (!by || by === "none") return [];
  const groups = new Map();
  calls.forEach((call) =>
    groupKeys(call, by).forEach((key) => {
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(call);
    }),
  );
  return [...groups].map(([key, list]) => groupOf(key, list));
};
