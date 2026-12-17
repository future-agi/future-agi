import { useInstantEvalHistory } from "src/sections/projects/LLMTracing/InstantEval/useInstantEval";
import { askWhyAnswer } from "./askWhy";
import { ASK_ANSWER } from "./whyApi";

// The "Ask questions" group of Measure: the project's recent Ask questions,
// each as the share of one of its answers ("No" when it has one), which
// the explainer can explain over the page's own days.

/** How many recent questions the group lists. */
export const ASK_MEASURES_SHOWN = 4;

const NO_CONFIGS = Object.freeze({});
const isText = (value) => typeof value === "string" && value.trim() !== "";

/**
 * The questions of `runs` (historyRun's shape), newest run first, as
 * measures: `{ type, id, taskId, configId, answer, label }`, the label
 * "“Did the agent resolve it?” · No". A question with no answer to explain
 * is left out, and each question once.
 */
export function askMeasures(runs, limit = ASK_MEASURES_SHOWN) {
  const seen = new Set();
  const found = [];
  (Array.isArray(runs) ? runs : []).forEach((run) => {
    if (!isText(run?.taskId)) return;
    (Array.isArray(run.items) ? run.items : []).forEach((item) => {
      const question = isText(item?.question) ? item.question.trim() : "";
      if (!isText(item?.configId) || !question || seen.has(question)) return;
      const labels = Array.isArray(item.labels) ? item.labels : [];
      const answer = askWhyAnswer(labels) || labels.find(isText) || "";
      if (!answer) return;
      seen.add(question);
      found.push({
        type: ASK_ANSWER,
        id: `${run.taskId}:${item.configId}:${answer}`,
        taskId: run.taskId,
        configId: item.configId,
        answer,
        label: `“${question}” · ${answer}`,
      });
    });
  });
  return found.slice(0, limit);
}

/**
 * The body that explains an Ask question's answer over a saved
 * explanation's days: the same project and window, the share of `measure`'s
 * answer among the rows its run answered.
 */
export function askMeasureRequest(explanation, measure) {
  const window = explanation?.request?.window ?? {};
  return {
    project_id: String(explanation?.project_id ?? ""),
    metric: {
      type: ASK_ANSWER,
      task_id: measure.taskId,
      config_id: measure.configId,
      label: measure.answer,
    },
    start: window.start,
    end: window.end,
    bucket: window.bucket ?? "hour",
  };
}

/**
 * The project's recent Ask questions as measures, read while `enabled`:
 * `{ measures, isLoading }`.
 */
export function useAskMeasures(projectId, { enabled = true } = {}) {
  const history = useInstantEvalHistory(projectId, NO_CONFIGS, { enabled });
  return {
    measures: askMeasures(history.runs),
    isLoading: history.isLoading,
  };
}
