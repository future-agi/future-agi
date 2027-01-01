// Judge model generation parameters for LLM-as-a-judge and Agent evals.
//
// The judge call honors these keys (the backend forwards them to the judge's
// model call), so the editor offers only these and the save payload carries
// only these. Keep in sync with JUDGE_MODEL_PARAM_KEYS in
// futureagi/agentic_eval/core/utils/reasoning_capabilities.py (#18566).
import { parseReasoningEffort } from "src/components/model-picker/reasoningCapabilities";
import { isDecisionModel } from "./decisionModels";
import { FAGI_MODEL_VALUES } from "../components/evaluatorModels";

export const JUDGE_NUMERIC_PARAM_KEYS = ["temperature", "max_tokens"];
export const JUDGE_MODEL_PARAM_KEYS = [
  "temperature",
  "max_tokens",
  "reasoning_effort",
];

// Future AGI's built-in judges and decision (Jev) models run with their own
// fixed settings, so the control is not offered for them.
export const judgeModelSupportsParams = (model) =>
  typeof model === "string" &&
  model.length > 0 &&
  !FAGI_MODEL_VALUES.has(model) &&
  !model.startsWith("turing_") &&
  !isDecisionModel(model);

// Keep only honored keys: finite numeric values (`0` is real) for numeric keys,
// and canonical reasoning_effort levels (null / auto omitted).
// Returns null when nothing is left so callers never save an empty override.
export function pickJudgeModelParams(params) {
  if (!params || typeof params !== "object") return null;
  const picked = {};
  for (const key of JUDGE_NUMERIC_PARAM_KEYS) {
    const value = params[key];
    if (typeof value === "number" && Number.isFinite(value)) {
      picked[key] = value;
    }
  }
  const effort = parseReasoningEffort(params.reasoning_effort);
  if (effort) {
    picked.reasoning_effort = effort;
  }
  return Object.keys(picked).length ? picked : null;
}
