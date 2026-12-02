/* Demo answers for Insights and Instant eval in the hosted prototype. Insights
   serves a finished report (from fixtures); Instant eval serves one finished
   run over the project's demo traces, with rows the Ask page charts itself. */
import configsFixture from "./fixtures/insights_configs.json";
import runFixture from "./fixtures/insights_run_sessions_failures_omega.json";
import unitsFixture from "./fixtures/insights_run_sessions_failures_units_enriched.json";
import askFixture from "./fixtures/insights_ask_answer.json";
import { tracesOf } from "./tracing";

const ok = (result) => ({ status: true, result });
const id = (path, offset = 0) => path.split("/").filter(Boolean).slice(-1 - offset)[0];

/* ---------- Insights ---------- */
const sessionsConfig = configsFixture.result.configs[1];
const RUN_ID = runFixture.result.id;
const configFor = (projectId) => ({
  ...sessionsConfig,
  project_id: projectId,
  latest_run: { ...sessionsConfig.latest_run, id: RUN_ID },
});
const runFor = (projectId) => ({ ...runFixture.result, config_id: sessionsConfig.id, project_id: projectId });

export const insights = {
  configs: (q) => ok({ configs: [configFor(q.project_id)] }),
  config: (q) => ok(configFor(q.project_id)),
  run: (q) => ok(runFor(q.project_id)),
  units: (q) => {
    const all = unitsFixture.result.units;
    const off = Number(q.offset) || 0;
    const lim = Number(q.limit) || 50;
    return ok({ ...unitsFixture.result, units: all.slice(off, off + lim), total: all.length });
  },
  ask: () => askFixture,
  estimate: (q, b) => ok({ population: 108, population_is_lower_bound: false, sample_size: Math.min(108, Number(b.sample_size) || 108), window: null, sample_ids: [], credits_estimate: 0.4, credit_limited: false, credits_left: null, credit_max_sample: null, credit_message: null }),
  start: (q, b) => ok(runFor(b.project_id)),
  empty: () => ok({}),
};

/* ---------- Instant eval ---------- */
const QUESTION_ID = "demo-ie-question-1";
const TASK_ID = "demo-ie-run-1";
const QUESTION = "Did the agent resolve the caller's request?";
const rowsOf = (pid) =>
  tracesOf(pid).map((t, i) => {
    const failed = t.status === "ERROR";
    const unsure = i % 7 === 5;
    return {
      id: t.trace_id,
      time: t.start_time,
      user_id: `caller_${(i % 6) + 1}`,
      end_user_id: `end-user-${(i % 6) + 1}`,
      label: t.input,
      excerpt: t.input,
      trace_id: t.trace_id,
      facets: { model: ["gpt-4o-mini", "gpt-4o", "claude-3-5-sonnet"][i % 3], turns: 1 + (i % 5), duration_ms: t.latency, error: failed },
      answers: {
        [QUESTION_ID]: {
          answer: failed ? "No" : "Yes",
          confidence: unsure ? 0.55 : 0.9,
          explanation: failed ? "The agent said it could not help and never offered another route." : "The agent started the request and told the caller what happens next.",
          status: "completed",
        },
      },
    };
  });

const summaryFor = (pid) => {
  const rows = rowsOf(pid);
  const no = rows.filter((r) => r.answers[QUESTION_ID].answer === "No").length;
  const times = rows.map((r) => new Date(r.time).getTime());
  return {
    task_id: TASK_ID, status: "completed", unit: "traces", total: rows.length, answered: rows.length, failed: 0, pending: 0, not_read: 0,
    preparing: false, rate_per_min: null, eta_s: null, sample: null, credits_used: 0.4,
    started_at: new Date(Math.min(...times)).toISOString(), finished_at: new Date(Math.max(...times) + 60000).toISOString(),
    questions: [{ config_id: QUESTION_ID, question: QUESTION, answer_type: "yes_no", labels: ["Yes", "No"] }],
    counts: { [QUESTION_ID]: { Yes: rows.length - no, No: no } },
    window: { from: new Date(Math.min(...times)).toISOString(), to: new Date(Math.max(...times)).toISOString() },
    created_by: "Demo user",
  };
};

export const instantEval = {
  runs: () => ok({
    runs: [{ task_id: TASK_ID, name: "Ask · Did the agent resolve the request", status: "completed", run_type: "historical", created_at: "2026-11-07T08:50:00Z", unit: "traces", reads: "rows", rows: 24, sessions: null, config_ids: [QUESTION_ID], questions: [QUESTION], counts: { [QUESTION_ID]: { Yes: 19, No: 5 } }, answered: 24, pending: 0, last_activity_at: "2026-11-07T08:52:00Z" }],
    has_more: false,
  }),
  summary: (q) => ok(summaryFor(q.project_id)),
  rows: (q) => {
    const rows = rowsOf(q.project_id);
    return ok({ rows, next_cursor: null, total: rows.length });
  },
  estimate: () => ok({ rows: 24, credits_estimate: 0.4, credit_limited: false, credits_left: null, sample_size: 24, population: 24, population_is_lower_bound: false }),
  start: () => ok({ task_id: TASK_ID, eval_task_id: TASK_ID, status: "pending" }),
  control: () => ok({ status: "completed" }),
  exportCsv: (q) => {
    const rows = rowsOf(q.project_id);
    return new Blob([["trace,answer", ...rows.map((r) => `${r.id},${r.answers[QUESTION_ID].answer}`)].join("\n")], { type: "text/csv" });
  },
};
export { id as lastSegment };
