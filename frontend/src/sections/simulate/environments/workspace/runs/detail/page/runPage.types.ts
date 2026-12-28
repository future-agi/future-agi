import type { useRunDetail } from "src/api/simulate-environments/runDetail";
import type {
  CapacityQueueApi,
  RunCostSummaryApi,
  RunExecutionApiSplit,
  RunFixRunApi,
  RunLockedVersionLabelApi,
  RunResumeEntryApi,
  RunStopApi,
  RunVersionLabelApi,
} from "src/generated/api-contracts/api.schemas";

/** How far an interrupted run got, and whether it can resume. */
export interface RunResume {
  resumable: boolean;
  finished: number | null;
  unfinished: number | null;
  history: RunResumeEntryApi[];
}

/** The run as `useRunDetail` returns it, as far as the page's parts read it. */
export interface RunIdentity {
  id: string;
  // Null on a fix's check run.
  ordinal: number | null;
  runNumber: number | null;
  letter: string;
  color: string;
  name: string | null;
  agentVersion: string | null;
  startedAt: string | null;
  completedAt: string | null;
  evalsUpdatedAt: string | null;
  status: string;
  runState: string;
  executionStatus: string | null;
  capacityQueue: CapacityQueueApi | null;
  stop: RunStopApi | null;
  stoppable: boolean;
  voice: boolean;
  scenarioIds?: string[];
  trials: number;
  seed: string | null;
  pinnedAgentVersion: RunVersionLabelApi | null;
  environmentVersion: RunVersionLabelApi | null;
  suiteVersion: RunVersionLabelApi | null;
  split: RunExecutionApiSplit | null;
  lockedVersion: RunLockedVersionLabelApi | null;
  agentDiffers: boolean;
  // Undefined from a server that doesn't keep marks.
  mark?: RunMark | null;
  buildNotice: string | null;
  fixRun: RunFixRunApi | null;
  resume: RunResume | null;
  cost: RunCostSummaryApi;
}

export type RunStats = ReturnType<typeof useRunDetail>["stats"] & {
  failingCalls: number | null;
};

export type RunMark = "bridge" | "baseline";

/** What the run page reads of its environment. */
export interface RunPageEnv {
  id: string;
  name?: string;
  agentMode?: string;
  source?: { kind?: string };
  // Present on a composition: its runs have a report (environment-releases.md §7.7).
  composition?: { agent?: { name?: string } };
  // Present on a locked public benchmark release (T26).
  benchmarkRelease?: { isLocked?: boolean; testOnly?: boolean };
  testSubject?: string | { name?: string };
}

export type StartRun = (
  scenarioKeys: string[] | undefined,
  trials: number,
  options?: object,
) => void;
