import { SCORING_STATUS, STATUS_META } from "../../runs.constants";

export const SUB_GOAL_VERDICT = {
  PASSED: "passed",
  FAILED: "failed",
  SKIPPED: "skipped",
  PENDING: "pending",
};

export const SUB_GOAL_TOOLTIP_COPY = {
  grading: "Grading…",
  noReason: "No reason recorded",
  verdictLabel: {
    [SUB_GOAL_VERDICT.PASSED]: "Passed",
    [SUB_GOAL_VERDICT.FAILED]: "Failed",
    [SUB_GOAL_VERDICT.SKIPPED]: "Skipped",
    [SUB_GOAL_VERDICT.PENDING]: "Grading…",
  },
  verdictColor: {
    [SUB_GOAL_VERDICT.PASSED]: "status.success.fg",
    [SUB_GOAL_VERDICT.FAILED]: "status.danger.fg",
    [SUB_GOAL_VERDICT.SKIPPED]: "text.secondary",
    [SUB_GOAL_VERDICT.PENDING]: "status.info.fg",
  },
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

export function resolveSubGoalVerdict({
  verdict,
  passed,
  status,
  result,
  grading = false,
}) {
  if (
    grading ||
    verdict === SUB_GOAL_VERDICT.PENDING ||
    status === SCORING_STATUS.PENDING
  ) {
    return SUB_GOAL_VERDICT.PENDING;
  }
  if (verdict === SUB_GOAL_VERDICT.PASSED || passed === true) {
    return SUB_GOAL_VERDICT.PASSED;
  }
  if (verdict === SUB_GOAL_VERDICT.FAILED || passed === false) {
    return SUB_GOAL_VERDICT.FAILED;
  }
  if (
    verdict === SUB_GOAL_VERDICT.SKIPPED ||
    result ||
    status === SCORING_STATUS.SKIPPED ||
    status === SCORING_STATUS.FAILED ||
    status === SCORING_STATUS.ERROR ||
    status === SCORING_STATUS.TIMED_OUT
  ) {
    return SUB_GOAL_VERDICT.SKIPPED;
  }
  return SUB_GOAL_VERDICT.SKIPPED;
}

export function formatSubGoalVerdictLabel(verdict, unscoredResult = null) {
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

export function subGoalTooltipAccessibleLabel({
  name,
  verdict,
  unscoredResult = null,
  reason = "",
  evidence = null,
  citedTurn = null,
}) {
  const resolvedVerdict = resolveSubGoalVerdict({
    verdict,
    result: unscoredResult,
  });
  const heading = name || "Sub-goal";
  if (resolvedVerdict === SUB_GOAL_VERDICT.PENDING) {
    return `${heading}: ${SUB_GOAL_TOOLTIP_COPY.grading}`;
  }
  const verdictText = formatSubGoalVerdictLabel(
    resolvedVerdict,
    unscoredResult,
  );
  const trimmedReason = typeof reason === "string" ? reason.trim() : "";
  const body = trimmedReason || SUB_GOAL_TOOLTIP_COPY.noReason;
  const evidenceText = formatSubGoalEvidence({ evidence, citedTurn });
  return [`${heading} — ${verdictText}`, body, evidenceText || null]
    .filter(Boolean)
    .join(". ");
}
