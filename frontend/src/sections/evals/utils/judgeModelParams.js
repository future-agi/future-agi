// Judge model generation parameters for LLM-as-a-judge evals.
//
// The judge call honors exactly these keys (the backend forwards them to the
// judge's model call), so the editor offers only these and the save payload
// carries only these. Keep in sync with JUDGE_MODEL_PARAM_KEYS in
// futureagi/agentic_eval/core_evals/fi_evals/llm/custom_prompt_evaluator/evaluator.py.
import { isDecisionModel } from "./decisionModels";
import { FAGI_MODEL_VALUES } from "../components/evaluatorModels";

export const JUDGE_MODEL_PARAM_KEYS = ["temperature", "max_tokens"];

// Future AGI's built-in judges and decision (Jev) models run with their own
// fixed settings, so the control is not offered for them.
export const judgeModelSupportsParams = (model) =>
  typeof model === "string" &&
  model.length > 0 &&
  !FAGI_MODEL_VALUES.has(model) &&
  !model.startsWith("turing_") &&
  !isDecisionModel(model);

// Keep only honored keys with finite numeric values; `0` is a real value.
// Returns null when nothing is left so callers never save an empty override.
export function pickJudgeModelParams(params) {
  if (!params || typeof params !== "object") return null;
  const picked = {};
  for (const key of JUDGE_MODEL_PARAM_KEYS) {
    const value = params[key];
    if (typeof value === "number" && Number.isFinite(value)) {
      picked[key] = value;
    }
  }
  return Object.keys(picked).length ? picked : null;
}
