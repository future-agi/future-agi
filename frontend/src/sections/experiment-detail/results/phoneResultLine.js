// The per-row result line the Data grid shows under the Input cell at phone
// width, where the run columns sit off screen: each run named with its
// pass / fail (or its score for a score-only eval), read through the same
// value rules the run columns use.
import {
  choiceRowText,
  formatValue,
} from "src/sections/common/Metrics/metricFormat";
import { gridMetricDef } from "./gridMetricDef";
import { primaryPassMetric } from "./resultsSimple";

/** Height the result line takes under the Input text: two 16px lines + 4px. */
export const PHONE_LINE_RESERVE = 36;

/** The width at which the Data grid's Input cell carries the result line. */
export const PHONE_LINE_QUERY = "(max-width:599.95px)";

/** The runs a result line names: every run the view found. */
const lineRuns = (context) =>
  Object.values(context?.runsById ?? {}).filter((r) => r && !r.not_found);

/**
 * Row height at phone width: a compact row is one Input line, so it grows by
 * the result line's reserve when the line shows; other densities already
 * clamp the Input above the line. Wider screens keep the row height.
 */
export function phoneRowHeight(rowHeight, context, phone) {
  if (!phone || rowHeight == null || context?.density !== "compact")
    return rowHeight;
  if (lineRuns(context).length < 2 || !phoneLineMetric(context?.defsByKey))
    return rowHeight;
  return rowHeight + PHONE_LINE_RESERVE;
}

/** The eval the line reads: the pass/fail eval, else the first eval. */
export function phoneLineMetric(defsByKey) {
  const defs = Object.values(defsByKey ?? {}).filter(
    (d) =>
      d && !String(d.key).startsWith("human:") && !String(d.key).includes(":"),
  );
  return primaryPassMetric(defs) ?? defs[0] ?? null;
}

/** One run's words on one row: `fail`, `pass`, `0.90`, or null for nothing. */
export function phoneRunResult(row, runId, rawDef) {
  const result = row?.results?.[runId];
  if (!rawDef || !result) return null;
  if (result.status === "error") return "error";
  if (result.status === "missing") return "not in run";
  if (result.status === "queued" || result.status === "running")
    return "running";
  const score = result.scores?.[rawDef.key];
  if (score?.status === "skipped") return "skipped";
  if (score?.status === "na") return "N/A";
  if (score?.status === "error") return "score error";
  const def = gridMetricDef(rawDef);
  const override = score?.override;
  const value = override?.value ?? score?.value ?? null;
  const text =
    override || score?.display == null
      ? choiceRowText(def, score) ??
        (value == null ? null : formatValue(def, value, { agg: "value" }))
      : score.display;
  if (text == null) return "not scored";
  return /^(pass|fail)$/i.test(text) ? text.toLowerCase() : text;
}

/** `Baseline #1 fail · Candidate #2 pass`, or null when no run has a word. */
export function phoneResultLine(row, context) {
  const runs = lineRuns(context);
  if (runs.length < 2) return null;
  const def = phoneLineMetric(context?.defsByKey);
  if (!def) return null;
  const ordered = [
    ...runs.filter((r) => r.run_id === context.baselineId),
    ...runs.filter((r) => r.run_id !== context.baselineId),
  ];
  const parts = ordered
    .map((r) => {
      const word = phoneRunResult(row, r.run_id, def);
      if (word == null) return null;
      const who = r.run_id === context.baselineId ? "Baseline" : "Candidate";
      return `${who} ${r.label ?? ""} ${word}`.replace(/\s+/g, " ");
    })
    .filter(Boolean);
  return parts.length ? parts.join(" · ") : null;
}
