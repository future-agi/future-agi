import {
  SUB_GOAL_VERDICT,
  resolveSubGoalVerdict,
} from "src/api/simulate-environments/subGoals";
import { STATUS_META } from "../../runs.constants";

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
