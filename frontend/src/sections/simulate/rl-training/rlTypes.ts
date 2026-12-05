/*
  The shapes every RL screen reads. They live apart from the sample data so a
  screen can name them without importing the sample module: only rlApi.ts may
  read rlSampleData.ts.
*/

export type Reward = 1 | 0 | null;

// A pass rule (the app's sub-goal) as the environment's contract names it.
export interface RlPassRule {
  id: string;
  name: string;
  what?: string | null;
  // How it is checked: a fixed check, an AI judge, or code first and then a judge.
  verifier?: "code" | "judge" | "code_then_judge" | null;
  // "task", or "worker:<id>" for a rule about a helper.
  subject?: string | null;
}

// One scenario, read from the environment's scenario rows (snake_case raw rows
// mapped by scenarioFromApi, or the detail's toScenarioRow), reduced to what
// the RL screens need. `row` is the original row, for the existing ScenarioDrawer.
export interface RlScenario {
  key: string;
  name: string;
  useCase: string;
  instruction: string;
  personaName: string | null;
  personality: string | null;
  ruleIds: string[];
  ruleLabels: string[];
  maxTurns: number | null;
  mustPass: boolean;
  // Uses extra people (actors) or starts from an event: refused on the whole-agent way.
  usesActors: boolean;
  // Added only in unsaved changes, so nothing is saved to run.
  draft: boolean;
  row: unknown;
}

export type RlSet = "train" | "test";

export interface RlTranscriptLine {
  who: "customer" | "agent" | "tool" | "system";
  text: string;
}

export interface RlRuleResult {
  id: string;
  name: string;
  verifier: RlPassRule["verifier"];
  result: "held" | "failed" | "undecided";
  evidence: string | null;
  // A rule about a helper: shown, never part of the grade.
  worker?: string | null;
  // The transcript line the evidence points at.
  line?: number | null;
}

// "Not scored" reasons, as the trainer sees them (grading_code).
export type NotScoredCode =
  | "caller_off_script"
  | "evidence_unmeasured"
  | "judge_undecided"
  | "check_broken"
  | "customer_failed"
  | "policy_not_called"
  | "skipped"
  | "reward_definition_mismatch";

// Attempts that end with no grade at all.
export type NoGradeStatus = "cancelled" | "expired" | "abandoned" | "did_not_start";

export interface RlAttempt {
  id: string;
  task: string;
  taskKey: string | null;
  run: string | null;
  round: number | null;
  reward: Reward;
  notScored?: NotScoredCode | null;
  status?: NoGradeStatus | null;
  rules: RlRuleResult[];
  transcript: RlTranscriptLine[];
  credits: number;
  minutesAgo: number;
  // A try from step 2, not a trainer's attempt.
  isTry?: boolean;
}

export interface RlRun {
  id: string;
  name: string;
  trainer: string;
  route: "whole_agent" | "model_only";
  status: "training" | "finished";
  // Share of graded attempts that pass, by round; null where nothing was graded.
  passByRound: (number | null)[];
  attempts: number;
  notScored: number;
  credits: number;
  startedDaysAgo: number;
  exam: { baseline: number; trained: number } | null;
}

// A run row as useEnvironmentRuns maps it (runs.js::executionToRun), with the fields RL reads.
export interface RlRunRow {
  id: string;
  executionId: string;
  label?: string;
  passRate: number | null;
  passed: number;
  failed: number;
  skipped: number;
  errored: number;
  total: number;
  scenarioIds: string[];
  trials: number;
  split: RlSet | null;
  lockedVersion: { id: string; label: string; locked?: boolean } | null;
  // The agent version the run was pinned to; a trained model makes a new one.
  pinnedAgentVersion?: { id: string; label?: string | null } | null;
  runState?: string;
  executionStatus?: string;
  startedAt: string | null;
  finishedAt: string | null;
}

// The environment as the workspace knows it, with what RL reads.
export interface RlEnv {
  id: string;
  name?: string | null;
  surface?: string | null;
  testSubject?: { id?: string; name?: string | null; active_version?: string | null } | null;
  source?: { kind?: string | null; repository?: string | null; ref?: string | null; commit_sha?: string | null } | null;
  connector?: string | null;
  subGoals?: unknown[] | null;
  workers?: unknown[] | null;
  tools?: { name: string }[] | null;
  versioning?: { enabled?: boolean } | null;
  platform?: { runTestId?: string; testExecutionId?: string } | null;
  buildStatus?: string | null;
}

// A refusal as the RL front door answers it.
export interface RlRefusal {
  code: string;
  status?: number;
}
