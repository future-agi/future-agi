/*
  The small rules the RL screens share, kept out of the component files so they
  can be tested on their own.
*/
import { ENV_STATUS } from "src/sections/simulate/environments/myEnvironments.constants";

import type { RlStageId } from "./rlTraining.constants";

// The URL param that holds the open step on the Train with RL tab.
export const RL_STAGE_PARAM = "stage";

export function estimateRun(tasks: number, perTask: number, rounds: number, creditsPerAttempt: number) {
  const attempts = Math.max(0, tasks) * Math.max(0, perTask) * Math.max(0, rounds);
  return { attempts, credits: Math.round(attempts * creditsPerAttempt) };
}

export type ExamAnswer = "better" | "not_better" | "too_close" | "no_baseline";

/*
  Step 9's answer from two pass rates (0-1) on `tasks` exam tasks. A gap of one
  task or less is too close to call, whichever way it goes.
*/
export function examAnswer(baseline: number | null, trained: number | null, tasks: number): ExamAnswer {
  if (baseline == null) return "no_baseline";
  if (trained == null) return "not_better";
  const gapTasks = Math.abs(trained - baseline) * Math.max(0, tasks);
  if (tasks > 0 && gapTasks <= 1 + 1e-9) return "too_close";
  return trained > baseline ? "better" : "not_better";
}

export interface RlEnvRow {
  id: string;
  name?: string | null;
  status?: string | null;
  design?: boolean;
  agentType?: string | null;
  agent?: unknown;
  scenarios?: number | null;
  domain?: string | null;
}

const BUILDING = new Set<string>([ENV_STATUS.AWAITING_APPROVAL, ENV_STATUS.READING, ENV_STATUS.BUILDING]);
const BUILD_STOPPED = new Set<string>([ENV_STATUS.FAILED, ENV_STATUS.CANCELLED]);

export const isVoiceRow = (row: Pick<RlEnvRow, "agentType">) => String(row.agentType ?? "").toLowerCase() === "voice";

// An agent the list or the detail actually sent (not absent, not null).
export function hasOwnAgent(agent: unknown) {
  return Boolean(agent) && typeof agent === "object";
}

export interface NextStepFacts {
  // null while the versions list is still loading.
  locked: boolean | null;
  // A way to connect is chosen, or one is recommended and allowed (derived from the environment).
  routeReady: boolean;
  hasTry: boolean;
  keyMade: boolean;
  firstAttempt: boolean;
}

export type NextStep =
  | { kind: "blocked"; label: string }
  | { kind: "loading"; label: string }
  | { kind: "step"; label: string; stage: RlStageId };

/*
  The first step that is not done, for one row of the RL training page. Voice
  and building come from the row itself; the lock from the versions list (live);
  the rest from what this browser session has done (the session store) until
  the RL access API lands. Nothing here is invented from the row's position.
*/
export function nextStepFor(row: RlEnvRow, facts: NextStepFacts): NextStep {
  if (isVoiceRow(row)) return { kind: "blocked", label: "Voice: not yet" };
  if (row.design || BUILDING.has(String(row.status ?? ""))) return { kind: "blocked", label: "Still building" };
  if (BUILD_STOPPED.has(String(row.status ?? ""))) return { kind: "blocked", label: "Build didn't finish" };
  if (!facts.routeReady) return { kind: "step", label: "Bring your agent", stage: "agent" };
  if (!facts.hasTry) return { kind: "step", label: "Try a task", stage: "try" };
  if (facts.locked == null) return { kind: "loading", label: "Checking the lock…" };
  if (!facts.locked) return { kind: "step", label: "Split and lock", stage: "split" };
  if (!facts.keyMade) return { kind: "step", label: "Make a trainer key", stage: "ready" };
  if (!facts.firstAttempt) return { kind: "step", label: "Waiting for first attempt", stage: "train" };
  return { kind: "step", label: "Run the exam", stage: "exam" };
}

const pctOf = (n: number) => `${Math.round(n * 100)}%`;

// Step 9's banner, in the plan's words.
export function answerCopy(answer: ExamAnswer, baseline: number | null, trained: number | null, tasks: number) {
  const b = baseline == null ? "-" : pctOf(baseline);
  const t = trained == null ? "-" : pctOf(trained);
  switch (answer) {
    case "better":
      return `Better on the exam: ${t} against ${b}. Ship it in your own stack when you're ready. Nothing changes for your users until you do.`;
    case "not_better":
      return `Not better on the exam: ${t} against ${b}. Nothing has changed for your users. Read which pass rules dropped, then add tasks or train more.`;
    case "too_close": {
      const n = Math.round(Math.abs((trained ?? 0) - (baseline ?? 0)) * tasks);
      return `The difference is ${n} task${n === 1 ? "" : "s"} out of ${tasks}. That is too few to be sure. Run the exam with more repeats.`;
    }
    case "no_baseline":
    default:
      return "There is no starting score to compare with. Run the exam on your starting model first.";
  }
}
