import { useInstantEvalHistory } from "src/sections/projects/LLMTracing/InstantEval/useInstantEval";
import { askWhyAnswer } from "./askWhy";
import { ASK_ANSWER, askExplanationRequest } from "./whyApi";

// The "Ask questions" group of Measure: the project's recent Ask questions,
// each as the share of one of its answers ("No" when it has one), which
// the explainer explains over the days the question's run read (its rows
// sit there), or the page's own days when the run does not say.

/** How many recent questions the group lists. */
export const ASK_MEASURES_SHOWN = 4;

const NO_CONFIGS = Object.freeze({});
const isText = (value) => typeof value === "string" && value.trim() !== "";

// How many rows the run answered the question for, from its answer split
// (`counts[configId]`, label → rows), else the run's own answered count;
// null when it says neither. Errors and skips ("__"-named) are not answers.
function answeredRows(run, configId) {
  const counts = run?.counts?.[configId];
  if (counts && typeof counts === "object") {
    const rows = Object.entries(counts).reduce(
      (sum, [label, n]) =>
        label.startsWith("__") || !(n > 0) ? sum : sum + n,
      0,
    );
    if (rows > 0) return rows;
  }
  return Number(run?.answered) > 0 ? Number(run.answered) : null;
}

// The run's days as `{ from, to }` in ms, or null when it does not say.
function runDays(run) {
  const from = Date.parse(run?.window?.from);
  const to = Date.parse(run?.window?.to);
  return Number.isFinite(from) && Number.isFinite(to) && to > from
    ? { from, to }
    : null;
}

/**
 * The questions of `runs` (historyRun's shape), newest run first, as
 * measures: `{ type, id, taskId, configId, answer, label, days, rows }`,
 * the label "“Did the agent resolve it?” · No", `days` the run's own
 * `{ from, to }` (or null) and `rows` how many rows it answered (or null).
 * A question with no answer to explain is left out, and each question once.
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
        days: runDays(run),
        rows: answeredRows(run, item.configId),
      });
    });
  });
  return found.slice(0, limit);
}

/**
 * The body that explains an Ask question's answer: the share of
 * `measure`'s answer among the rows its run answered, over the days the
 * run read, in whole hours (whole days for a question answered only a few
 * times an hour), as the Ask page's own "Why" asks it. A run that does not
 * say its days is asked over the saved explanation's.
 */
export function askMeasureRequest(explanation, measure) {
  const projectId = String(explanation?.project_id ?? "");
  if (measure?.days) {
    return askExplanationRequest({
      projectId,
      taskId: measure.taskId,
      configId: measure.configId,
      answer: measure.answer,
      from: measure.days.from,
      to: measure.days.to,
      rows: measure.rows ?? undefined,
    });
  }
  const window = explanation?.request?.window ?? {};
  return {
    project_id: projectId,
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
