import { EVAL_STATUS, getEvalNonScoreStatus } from "src/utils/evalStatus";

// Eval output is JSON text such as {"score": 1, "choice": "Pass"}; older rows
// can hold the same dict written with single quotes.
const readOutput = (value) => {
  if (value && typeof value === "object") return value;
  if (typeof value !== "string") return null;
  const text = value.trim();
  if (!text.startsWith("{") && !text.startsWith("[")) return null;
  try {
    return JSON.parse(text);
  } catch {
    try {
      return JSON.parse(text.replace(/'/g, '"'));
    } catch {
      return null;
    }
  }
};

const choiceText = (value) => {
  if (Array.isArray(value)) {
    const parts = value
      .map((part) =>
        part && typeof part === "object" ? choiceText(part) : String(part),
      )
      .filter(Boolean);
    return parts.length ? parts.join(", ") : null;
  }
  if (!value || typeof value !== "object") return null;
  const choice = value.choice ?? value.choices;
  if (Array.isArray(choice)) return choiceText(choice);
  return typeof choice === "string" && choice ? choice : null;
};

const hasValue = (value) => value != null && value !== "";

/** Score, readable result and lifecycle of one row. A direct score wins;
 * otherwise the score and choice come from the eval's JSON output, the same
 * way the task Logs table reads span evals. */
export const readSessionEval = (item) => {
  const detail = item.detail || {};
  const resultOutput = readOutput(item.result);
  const output = readOutput(detail.output_str) ?? resultOutput;
  const outputScore =
    output && typeof output.score === "number" ? output.score : null;
  const score = item.score ?? outputScore;
  const label =
    choiceText(output) ?? (resultOutput ? null : item.result || null);
  const errored = item.status === "error" || item.eval_status === "errored";
  const settled =
    errored ||
    score != null ||
    Boolean(label) ||
    Boolean(item.reason) ||
    [
      detail.output_bool,
      detail.output_float,
      detail.output_str,
      detail.error_message,
    ].some(hasValue);
  // The API names queued, running and skipped rows when it knows; a row with
  // no score, result, reason or error has not been scored yet.
  const lifecycle =
    getEvalNonScoreStatus(item.eval_status || item.status) ||
    (settled ? null : EVAL_STATUS.PENDING);
  return { score, label, errored, lifecycle };
};
