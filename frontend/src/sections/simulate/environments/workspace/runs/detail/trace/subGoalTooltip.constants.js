import { SCORING_STATUS, STATUS_META } from "../../runs.constants";

export const SUB_GOAL_VERDICT = {
  PASSED: "passed",
  FAILED: "failed",
  PARTIAL: "partial",
  SKIPPED: "skipped",
  PENDING: "pending",
  SCORING_FAILED: "scoring_failed",
  TIMED_OUT: "timed_out",
};

export const SUB_GOAL_SUBJECT_KIND = {
  TASK: "task",
  WORKER: "worker",
};

const WORKER_SUBJECT_PREFIX = "worker:";

export const SUB_GOAL_TOOLTIP_COPY = {
  grading: "Grading…",
  noReason: "No reason recorded",
  verdictLabel: {
    [SUB_GOAL_VERDICT.PASSED]: "Passed",
    [SUB_GOAL_VERDICT.FAILED]: "Failed",
    [SUB_GOAL_VERDICT.PARTIAL]: "Partial",
    [SUB_GOAL_VERDICT.SKIPPED]: "Skipped",
    [SUB_GOAL_VERDICT.PENDING]: "Grading…",
    [SUB_GOAL_VERDICT.SCORING_FAILED]: "Couldn't score",
    [SUB_GOAL_VERDICT.TIMED_OUT]: "Timed out",
  },
  verdictColor: {
    [SUB_GOAL_VERDICT.PASSED]: "status.success.fg",
    [SUB_GOAL_VERDICT.FAILED]: "status.danger.fg",
    [SUB_GOAL_VERDICT.PARTIAL]: "status.warning.fg",
    [SUB_GOAL_VERDICT.SKIPPED]: "text.secondary",
    [SUB_GOAL_VERDICT.PENDING]: "status.info.fg",
    [SUB_GOAL_VERDICT.SCORING_FAILED]: "status.warning.fg",
    [SUB_GOAL_VERDICT.TIMED_OUT]: "status.warning.fg",
  },
  defaultReason: {
    [SUB_GOAL_VERDICT.SCORING_FAILED]: "Evaluation failed",
    [SUB_GOAL_VERDICT.TIMED_OUT]: "Scoring timed out",
  },
  partialVerdict: (passed, total) => `Partial: ${passed} of ${total} passed`,
  citedTurn: (turn) => `Turn ${turn}`,
};

const EVIDENCE_WORDS = {
  world_state: "the world",
  tool_calls: "the agent's calls",
  transcript: "the transcript",
  recording: "the recording",
};

export const FOCUS_RING_SX = {
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "primary.main",
    outlineOffset: "-2px",
    borderRadius: "4px",
  },
};

export function formatSubGoalEvidence({ evidence, citedTurn }) {
  const parts = [];
  if (
    typeof citedTurn === "number" &&
    Number.isInteger(citedTurn) &&
    citedTurn >= 1
  ) {
    parts.push(SUB_GOAL_TOOLTIP_COPY.citedTurn(citedTurn));
  }
  if (Array.isArray(evidence) && evidence.length > 0) {
    parts.push(
      `From ${evidence.map((source) => EVIDENCE_WORDS[source] || source).join(", ")}`,
    );
  }
  return parts.join(" · ");
}

export function subGoalSubjectKind(goal) {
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

export function subGoalKey(goal) {
  const subjectKind = subGoalSubjectKind(goal);
  const subject = goal?.worker_id || goal?.subject || "";
  return `${subjectKind}:${subject}:${goal?.name || ""}`;
}

export function findMatchingSubGoal(
  subGoalResults,
  names,
  {
    subjectKind = SUB_GOAL_SUBJECT_KIND.TASK,
    subject = null,
    workerId = null,
  } = {},
) {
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
}) {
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

export function formatSubGoalVerdictLabel(
  verdict,
  unscoredResult = null,
  passCounts = null,
) {
  if (
    verdict === SUB_GOAL_VERDICT.PARTIAL &&
    passCounts &&
    typeof passCounts.passed === "number" &&
    typeof passCounts.total === "number"
  ) {
    return SUB_GOAL_TOOLTIP_COPY.partialVerdict(
      passCounts.passed,
      passCounts.total,
    );
  }
  const base =
    SUB_GOAL_TOOLTIP_COPY.verdictLabel[verdict] ||
    SUB_GOAL_TOOLTIP_COPY.verdictLabel[SUB_GOAL_VERDICT.SKIPPED];
  if (
    verdict === SUB_GOAL_VERDICT.SKIPPED &&
    unscoredResult &&
    STATUS_META[unscoredResult]?.label
  ) {
    return `${base} · ${STATUS_META[unscoredResult].label}`;
  }
  return base;
}

export function subGoalTooltipBodyText({ verdict, reason = "" }) {
  const trimmedReason = typeof reason === "string" ? reason.trim() : "";
  if (trimmedReason) return trimmedReason;
  if (verdict === SUB_GOAL_VERDICT.PARTIAL) return "";
  return (
    SUB_GOAL_TOOLTIP_COPY.defaultReason[verdict] ||
    SUB_GOAL_TOOLTIP_COPY.noReason
  );
}

export function subGoalTooltipAccessibleLabel({
  name,
  verdict,
  unscoredResult = null,
  reason = "",
  evidence = null,
  citedTurn = null,
  passCounts = null,
}) {
  const resolvedVerdict = resolveSubGoalVerdict({
    verdict,
  });
  const heading = name || "Sub-goal";
  if (resolvedVerdict === SUB_GOAL_VERDICT.PENDING) {
    return `${heading}: ${SUB_GOAL_TOOLTIP_COPY.grading}`;
  }
  const verdictText = formatSubGoalVerdictLabel(
    resolvedVerdict,
    unscoredResult,
    passCounts,
  );
  const body = subGoalTooltipBodyText({
    verdict: resolvedVerdict,
    reason,
  });
  const evidenceText = formatSubGoalEvidence({ evidence, citedTurn });
  return [`${heading}: ${verdictText}`, body || null, evidenceText || null]
    .filter(Boolean)
    .join(". ");
}
