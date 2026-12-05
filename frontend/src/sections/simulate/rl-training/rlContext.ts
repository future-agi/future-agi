/*
  What every step reads, gathered once by TrainWithRlPanel: the environment,
  its real scenarios and pass rules, the way to connect, the lock, the sets,
  the real runs, and the ways out (the real run dialog, other tabs, other steps).
*/
import type { RlDataEnv } from "./rlApi";
import type { CliValues } from "./rlCli";
import type { RlActionKind } from "./rlErrors";
import type { RouteFor } from "./rlRoute";
import type { RlRoute, RlStageId } from "./rlTraining.constants";
import type { RlEnv, RlPassRule, RlRunRow, RlScenario, RlSet } from "./rlTypes";
import type { useRlJourney } from "./useRlJourneyStore";

export interface RlLockedVersion {
  id: string;
  label: string;
  environmentVersionId: string;
  suiteVersionId: string;
  lockedAt: string | null;
  lockedBy: string | null;
  unlockedAt: string | null;
  train: number;
  test: number;
}

export type ReleaseCheckValue = "passed" | "failed" | "pending";
export interface ReleaseChecks {
  status: string;
  checks: Record<"starts" | "resets" | "reference_passes" | "wrong_answer_fails" | "hidden_checks_kept", ReleaseCheckValue>;
}

export type StartRun = (ids?: string[], trials?: number, opts?: { initialPicks?: Record<string, string> }) => void;

export interface RlCtx {
  env: RlEnv;
  envName: string;
  backed: boolean;
  canEdit: boolean;
  canUnlock: boolean;
  scenarios: RlScenario[];
  scenariosLoading: boolean;
  scenariosTotal: number;
  rules: RlPassRule[];
  dataEnv: RlDataEnv;
  fit: RouteFor;
  route: RlRoute | null;
  // The lock on the default environment and scenario versions, if any.
  locked: RlLockedVersion | null;
  // A lock still on older versions: an edit made new, unlocked defaults.
  staleLock: RlLockedVersion | null;
  // The newest unlocked lock, for "Unlocked. Scores from lock N stay".
  lastUnlocked: RlLockedVersion | null;
  releaseChecks: ReleaseChecks | null;
  versionsLoading: boolean;
  suiteVersionId: string | null;
  agentVersionLabel: string | null;
  // The default agent version's id: what `fagi sim run --agent-version` takes.
  agentVersionId: string | null;
  // practice / exam per scenario key: live from the run plan once locked, else the sample proposal.
  sets: Record<string, RlSet>;
  setsSource: "live" | "sample";
  // Scenarios the user moved before the lock (sample until PR 5556).
  moved: Record<string, RlSet>;
  setsLoading: boolean;
  runs: RlRunRow[];
  runsLoading: boolean;
  onStartRun?: StartRun;
  onGo?: (tab: string, extra?: Record<string, string>) => void;
  go: (stage: RlStageId) => void;
  troubleshoot: (stage: RlStageId) => void;
  onAction: (kind: RlActionKind) => void;
  cli: CliValues;
  journey: ReturnType<typeof useRlJourney>;
}

export const runFinished = (r: Pick<RlRunRow, "runState" | "executionStatus">) =>
  r.runState === "finished" || r.executionStatus === "completed";

// The newest finished run on the test split (runs arrive newest first).
export const newestExamRun = (runs: RlRunRow[], exclude?: string | null) =>
  runs.find((r) => r.split === "test" && runFinished(r) && r.executionId !== exclude) ?? null;

/*
  The baseline and the exam among the finished test-split runs of one lock
  (runs from another lock have another exam set). The baseline is the oldest;
  the exam is the newest run on a different agent version, since the trained
  model makes a new agent version. A re-run on the same version is not an
  exam. Without pinned versions (versioning off) the newest other run counts.
*/
export function examPair(runs: RlRunRow[], lockId: string | null) {
  const mine = runs.filter((r) => r.split === "test" && runFinished(r) && (!lockId || r.lockedVersion?.id === lockId));
  const baseline = mine.length ? mine[mine.length - 1] : null;
  const verOf = (r: RlRunRow | null) => r?.pinnedAgentVersion?.id ?? null;
  const exam = mine.find((r) => r !== baseline && (verOf(r) == null || verOf(r) !== verOf(baseline))) ?? null;
  const running = runs.find((r) => r.split === "test" && !runFinished(r) && (!lockId || r.lockedVersion?.id === lockId)) ?? null;
  return { baseline, exam, running };
}

// Run-dialog picks that pin the locked pair, so the split applies.
export const examPicks = (locked: RlLockedVersion | null): Record<string, string> =>
  locked ? { environment: locked.environmentVersionId, suite: locked.suiteVersionId, split: "test" } : { split: "test" };

export const pct = (n: number | null | undefined) => (n == null ? "-" : `${Math.round(n * 100)}%`);
// A run row's pass rate is 0-100.
export const runPct = (r: Pick<RlRunRow, "passRate"> | null) => (r?.passRate == null ? "-" : `${Math.round(r.passRate)}%`);
export const shortId = (id: string) => `${id.slice(0, 4)}…`;
