import type {
  lockedVersionFromApi,
  toVersions,
  versionFromApi,
} from "src/api/simulate-environments/versions";
import type {
  HarnessCapabilitySelectionCountsApi,
  HarnessReadinessFixApi,
  HarnessRunPlanApi,
  HarnessRunPlanSelectionApi,
} from "src/generated/api-contracts/api.schemas";
import type useRunPick from "../useRunPick";

export type Piece = "agent" | "environment" | "suite";
export type Split = "train" | "test";
export type Version = ReturnType<typeof versionFromApi>;
export type LockedVersion = ReturnType<typeof lockedVersionFromApi>;
export type Versions = ReturnType<typeof toVersions> & Record<Piece, Version[]>;
// A version id per piece; a piece left out takes its default.
export type VersionPicks = Partial<Record<Piece, string>>;
export type InitialPicks = VersionPicks & { split?: Split | null };

export type RunEnv = {
  id?: string;
  composition?: object;
  agentType?: string;
  endConditions?: {
    max_duration_seconds?: number | null;
    max_turns?: number | null;
  } | null;
  versioning?: { enabled?: boolean } | null;
  testSubject?: { id?: string | null; name?: string } | null;
  benchmarkRelease?: {
    isLocked?: boolean;
    testOnly?: boolean;
    repeats?: number | null;
  } | null;
};

export type RunPlan = HarnessRunPlanApi;
export type RunFix = HarnessReadinessFixApi;
// What the server says runs of the picked scenarios: the readiness report's, or a sealed release's own plan's.
export type RunSelection = HarnessRunPlanSelectionApi &
  Partial<Pick<HarnessCapabilitySelectionCountsApi, "next">>;

// A failed request as the axios layer hands it on.
export type RunError = {
  statusCode?: number;
  code?: string;
  error?: string;
  message?: string;
  detail?: string;
  piece?: Piece | null;
};

/** What the run plan reads off readinessView. */
export type ReadyView = {
  state: string;
  stateReason: string | null;
  holdsRun: boolean;
  open: { area: string; status: string; reason?: string }[];
  // Who fixes what; null while the server doesn't offer Fix.
  groups: object | null;
};

/** Which scenarios the run asks for. */
export type ScenarioRequest = Pick<
  ReturnType<typeof useRunPick>,
  "runAll" | "runIds" | "leftOut" | "pickedCount" | "tooManyLeftOut"
> & {
  // The locked pair's split the run takes; null runs the picked scenarios.
  runSplit: Split | null;
  // The split's scenarios, once its plan names them.
  splitKeys: string[] | null;
  lockedVersion: LockedVersion | null;
  suite?: Version;
  suiteId: string | null;
  suiteTotal: number | null;
  // Run-all of a saved suite: its scenarios are counted, not named.
  needsMembers: boolean;
};

/** What is asked for, and what the server says runs of it. */
export type RunScope = ScenarioRequest & { selection?: RunSelection | null };
