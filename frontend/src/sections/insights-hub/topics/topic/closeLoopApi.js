import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { askSeed } from "src/sections/projects/Insights/insightsScope";
import { datePresetOf } from "src/sections/projects/observeScope";
import { ANSWER_TYPES } from "src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads";
import {
  choiceCost,
  creditsPerAnswer,
  defaultChoice,
} from "src/sections/projects/LLMTracing/InstantEval/page/askPopulation";
import {
  estimateAsk,
  startAskRun,
} from "src/sections/projects/LLMTracing/InstantEval/useInstantEval";

// The fix plan's Create eval step: a yes/no question asked of the report's
// sessions now, then of every new session by a live eval task. Whether the
// step is done is read back from the project's eval tasks, by the live task's
// name, never kept in the page.

export const UNIT = "sessions";

/** The question the Create eval step asks of each session. */
export const evalQuestion = (name) => `Did this session involve “${name}”?`;

// createContinuousTask (InstantEval/useInstantEval.js) names a live task
// "Instant eval (live) · <question>", cut to the name field's 255 characters.
const LIVE_TASK_PREFIX = "Instant eval (live)";
export const liveTaskName = (question) =>
  `${LIVE_TASK_PREFIX} · ${question}`.slice(0, 255);

const LIST_PAGE_SIZE = 50;
const ENDED = new Set(["deleted", "failed"]);
const result = (response) => response?.data?.result;

/**
 * The live session task that asks `question` in this project, or null. The
 * list's name filter matches part of a name, so the exact name is checked
 * here; a reused question keeps the casing it was first saved with.
 */
export async function readEvalStep({ projectId, question, signal }) {
  const name = liveTaskName(question);
  const response = await axios.get(endpoints.project.getEvalTaskList(), {
    params: {
      project_id: projectId,
      name,
      page_number: 0,
      page_size: LIST_PAGE_SIZE,
    },
    signal,
  });
  const rows = result(response)?.table || [];
  return (
    rows.find(
      (task) =>
        task.run_type === "continuous" &&
        task.row_type === UNIT &&
        !ENDED.has(task.status) &&
        String(task.name || "").toLowerCase() === name.toLowerCase(),
    ) || null
  );
}

export const evalStepKey = (projectId, question) => [
  "topics-close-loop",
  "eval",
  projectId,
  question,
];

/** The Create eval step's state: its live task, or null while undone. */
export function useEvalStep({ projectId, question, enabled = true }) {
  return useQuery({
    queryKey: evalStepKey(projectId, question),
    enabled: Boolean(projectId && question) && enabled,
    queryFn: ({ signal }) => readEvalStep({ projectId, question, signal }),
    staleTime: 30_000,
    retry: 1,
    meta: { errorHandled: true },
  });
}

/**
 * The report's scope as Instant eval reads it: its filters (window in), date
 * preset and label. Null for a fixed set of rows or all time, which have no
 * window to ask about.
 */
export function evalScope(run) {
  const seed = askSeed(run?.scope, UNIT);
  if (!seed) return null;
  return {
    filters: seed.filters,
    datePreset: datePresetOf(seed.dateOption),
    label: seed.label,
  };
}

/** The server's count and cost for the scope, as a start would read it. */
export function useEvalEstimate({ projectId, scope, enabled = true }) {
  return useQuery({
    queryKey: [
      "topics-close-loop",
      "estimate",
      projectId,
      JSON.stringify(scope),
    ],
    enabled: Boolean(projectId && scope) && enabled,
    queryFn: ({ signal }) =>
      estimateAsk({
        projectId,
        unit: UNIT,
        filters: scope.filters,
        datePreset: scope.datePreset,
        label: scope.label,
        signal,
      }),
    staleTime: 60_000,
    retry: 1,
    meta: { errorHandled: true },
  });
}

/**
 * What the step would read now, from the server's estimate: the sessions in
 * scope, the sample it reads (null: every one), the rows and credits of that
 * read (credits null where answers aren't billed) and each later answer's
 * rate.
 */
export function evalPlan(estimate) {
  if (!estimate) return null;
  const size = defaultChoice(estimate);
  const cost = choiceCost(estimate, size, 1);
  return {
    population: estimate.population ?? 0,
    size,
    rows: cost?.rows ?? 0,
    credits: cost?.credits ?? null,
    perAnswer: creditsPerAnswer(estimate),
    allowed: Boolean(cost?.allowed),
    creditLimited: Boolean(cost?.creditLimited),
  };
}

/** Start the question over the report's scope, as confirmed in the drawer. */
export const startEvalRun = ({ projectId, question, scope, plan }) =>
  startAskRun({
    projectId,
    unit: UNIT,
    questions: [{ question, answerType: ANSWER_TYPES.YES_NO }],
    filters: scope.filters,
    sampleSize: plan.size,
    confirm: true,
    confirmedRows: plan.rows,
    datePreset: scope.datePreset,
    label: scope.label,
  });
