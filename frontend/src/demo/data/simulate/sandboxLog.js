/* The log of a sandbox: a build, or an epoch. */
import { MINUTE } from "../../ids";

/** @param spec steps: [{ id, name, at?, running?, lines }]; finishedAt null while live */
export const sandboxLog = ({
  id,
  scope,
  title,
  startedAt,
  finishedAt,
  outcome,
  steps,
}) => {
  const started = Date.parse(startedAt);
  const live = !finishedAt;
  const total = live ? null : Date.parse(finishedAt) - started;
  const each = total ? total / steps.length : 2 * MINUTE;
  const rows = steps.map((step, i) => {
    const start = step.at ? Date.parse(step.at) - started : i * each;
    return {
      id: step.id,
      name: step.name,
      summary: step.running ? "In progress" : "Done",
      status: step.running ? "running" : "done",
      start_ms: start,
      duration_ms: step.running ? null : each,
      duration_share_pct: Math.round(100 / steps.length),
      error_count: 0,
      warning_count: 0,
      entries: step.lines.map((text, n) => {
        const at = start + n * 1000;
        return {
          id: `${step.id}-${n}`,
          ts: new Date(started + at).toISOString(),
          ts_ms: at,
          level: "info",
          source: "system",
          message: text,
          world: null,
          trial_key: null,
          turn_index: null,
          detail: null,
        };
      }),
    };
  });
  const entries = rows.reduce((sum, row) => sum + row.entries.length, 0);
  return {
    sandbox_id: id,
    scope,
    title,
    available: true,
    unavailable_reason: null,
    live,
    outcome: live ? "running" : outcome ?? "passed",
    status_line: live ? "Running" : "Finished",
    exit_code: live ? null : 0,
    cpu: 2,
    memory_gb: 4,
    disk_gb: 10,
    kept_days: 30,
    total_duration_ms: total,
    slowest_step_id: rows[0]?.id ?? null,
    error_count: 0,
    warning_count: 0,
    started_at: startedAt,
    finished_at: finishedAt,
    cleaned_at: null,
    host: null,
    span: null,
    trial_spans: {},
    turn_error_markers: {},
    truncated: false,
    total_entries: entries,
    returned_entries: entries,
    next_cursor: null,
    steps: rows,
  };
};
