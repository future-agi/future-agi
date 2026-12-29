import { evalDisplayName } from "src/sections/develop-detail/Experiment/variableMapping";

// One name for an evaluator on every compare surface (Matrix and Data chips,
// column headers, legends, tooltips): the saved display name, else the id
// in words (`answer_correctness` → `Answer correctness`).

const SAVED_KEYS = ["display_name", "displayName", "label", "title"];
const ID_KEYS = ["name", "eval_name", "evalName", "template_name", "key", "id"];

const text = (v) => (typeof v === "string" ? v.trim() : "");

/**
 * @param {string|{display_name?: string, displayName?: string,
 *   label?: string, name?: string, eval_name?: string, id?: string}|null}
 *   evaluator  an id, or an evaluator / metric object
 * @returns {string} `Answer correctness`; `""` when nothing names it
 */
export function evaluatorLabel(evaluator) {
  if (evaluator == null) return "";
  if (typeof evaluator !== "object")
    return evalDisplayName(String(evaluator).trim());
  const id = ID_KEYS.map((k) => text(evaluator[k])).find(Boolean) ?? "";
  const saved = SAVED_KEYS.map((k) => text(evaluator[k])).find(Boolean) ?? "";
  // A "display name" that is only the id again is not a saved name.
  if (saved && saved !== id) return saved;
  return evalDisplayName(saved || id);
}

export default evaluatorLabel;
