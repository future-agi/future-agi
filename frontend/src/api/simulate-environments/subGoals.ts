import { SCORING_STATUS } from "./runLifecycle";

export const SUB_GOAL_VERDICT = {
  PASSED: "passed",
  FAILED: "failed",
  PARTIAL: "partial",
  SKIPPED: "skipped",
  PENDING: "pending",
  SCORING_FAILED: "scoring_failed",
  TIMED_OUT: "timed_out",
} as const;

export type SubGoalVerdict =
  (typeof SUB_GOAL_VERDICT)[keyof typeof SUB_GOAL_VERDICT];

export const SUB_GOAL_SUBJECT_KIND = {
  TASK: "task",
  WORKER: "worker",
} as const;

export type SubGoalSubjectKind =
  (typeof SUB_GOAL_SUBJECT_KIND)[keyof typeof SUB_GOAL_SUBJECT_KIND];

const WORKER_SUBJECT_PREFIX = "worker:";

export interface SubGoalIdentity {
  subject_kind?: string | null;
  subject?: string | null;
  worker_id?: string | null;
  name?: string | null;
  display_name?: string | null;
}

export function subGoalSubjectKind(
  goal?: SubGoalIdentity | null,
): SubGoalSubjectKind {
  if (goal?.subject_kind === SUB_GOAL_SUBJECT_KIND.WORKER) {
    return SUB_GOAL_SUBJECT_KIND.WORKER;
  }
  if (
    goal?.worker_id ||
    String(goal?.subject || "").startsWith(WORKER_SUBJECT_PREFIX)
  ) {
    return SUB_GOAL_SUBJECT_KIND.WORKER;
  }
  return SUB_GOAL_SUBJECT_KIND.TASK;
}

export function subGoalKey(goal?: SubGoalIdentity | null): string {
  const subjectKind = subGoalSubjectKind(goal);
  const subject = goal?.worker_id || goal?.subject || "";
  return `${subjectKind}:${subject}:${goal?.name || ""}`;
}

export function findMatchingSubGoal<Goal extends SubGoalIdentity>(
  subGoalResults: Goal[] | null | undefined,
  names: string | null | undefined | (string | null | undefined)[],
  {
    subjectKind = SUB_GOAL_SUBJECT_KIND.TASK,
    subject = null,
    workerId = null,
  }: {
    subjectKind?: string;
    subject?: string | null;
    workerId?: string | null;
  } = {},
): Goal | null {
  const targetNames = (Array.isArray(names) ? names : [names]).filter(Boolean);
  if (!targetNames.length) return null;
  return (
    (subGoalResults || []).find((goal) => {
      if (subGoalSubjectKind(goal) !== subjectKind) return false;
      if (subjectKind === SUB_GOAL_SUBJECT_KIND.WORKER) {
        if (workerId && goal.worker_id !== workerId) return false;
        if (subject && goal.subject !== subject) return false;
      }
      return targetNames.some(
        (targetName) =>
          goal.display_name === targetName || goal.name === targetName,
      );
    }) ?? null
  );
}

export function resolveSubGoalVerdict({
  verdict,
  passed,
  status,
  grading = false,
}: {
  verdict?: string | null;
  passed?: boolean | null;
  status?: string | null;
  grading?: boolean;
}): SubGoalVerdict {
  if (
    grading ||
    verdict === SUB_GOAL_VERDICT.PENDING ||
    status === SCORING_STATUS.PENDING
  ) {
    return SUB_GOAL_VERDICT.PENDING;
  }
  if (verdict === SUB_GOAL_VERDICT.PARTIAL) {
    return SUB_GOAL_VERDICT.PARTIAL;
  }
  if (verdict === SUB_GOAL_VERDICT.PASSED || passed === true) {
    return SUB_GOAL_VERDICT.PASSED;
  }
  if (verdict === SUB_GOAL_VERDICT.FAILED || passed === false) {
    return SUB_GOAL_VERDICT.FAILED;
  }
  if (
    verdict === SUB_GOAL_VERDICT.SCORING_FAILED ||
    status === SCORING_STATUS.FAILED ||
    status === SCORING_STATUS.ERROR
  ) {
    return SUB_GOAL_VERDICT.SCORING_FAILED;
  }
  if (
    verdict === SUB_GOAL_VERDICT.TIMED_OUT ||
    status === SCORING_STATUS.TIMED_OUT
  ) {
    return SUB_GOAL_VERDICT.TIMED_OUT;
  }
  return SUB_GOAL_VERDICT.SKIPPED;
}
