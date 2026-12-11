import { Box, Stack, Tooltip } from "@mui/material";
import {
  RECENT_RUN_OUTCOME,
  type RecentRunOutcome,
  type RecentRunSummary,
} from "src/api/simulate-environments/scenarioHistory";

const DEFAULT_MAX_DOTS = 3;

const OUTCOME_LABEL: Record<RecentRunOutcome, string> = {
  [RECENT_RUN_OUTCOME.PASSED]: "Passed",
  [RECENT_RUN_OUTCOME.FAILED]: "Failed",
  [RECENT_RUN_OUTCOME.FLAKY]: "Flaky",
  [RECENT_RUN_OUTCOME.INCONCLUSIVE]: "Inconclusive",
};

const OUTCOME_SOLID_TOKEN: Record<RecentRunOutcome, string> = {
  [RECENT_RUN_OUTCOME.PASSED]: "status.success.solid",
  [RECENT_RUN_OUTCOME.FAILED]: "status.danger.solid",
  [RECENT_RUN_OUTCOME.FLAKY]: "status.warning.solid",
  [RECENT_RUN_OUTCOME.INCONCLUSIVE]: "status.neutral.solid",
};

const OUTCOME_TINT_TOKEN: Record<RecentRunOutcome, string> = {
  [RECENT_RUN_OUTCOME.PASSED]: "status.success.bg",
  [RECENT_RUN_OUTCOME.FAILED]: "status.danger.bg",
  [RECENT_RUN_OUTCOME.FLAKY]: "status.warning.bg",
  [RECENT_RUN_OUTCOME.INCONCLUSIVE]: "status.neutral.bg",
};

export interface RecentRunsDotsProps {
  recentRuns: readonly RecentRunSummary[] | null | undefined;
  maxDots?: number;
  currentAgentVersion?: string | null;
}

function formatRunTooltip(
  run: RecentRunSummary,
  currentAgentVersion: string | null | undefined,
  isOtherAgent: boolean,
): string {
  const runLabel = run.run_number !== null ? `Run #${run.run_number}` : "Run";
  const outcomeLabel = OUTCOME_LABEL[run.outcome];
  const trialLabel =
    run.total_trials > 1
      ? `${run.passed_trials} of ${run.total_trials} trials`
      : null;
  const suiteLabel = run.suite_version_label
    ? `suite ${run.suite_version_label}`
    : null;
  const agentLabel = run.agent_version_label
    ? `agent ${run.agent_version_label}`
    : null;
  const staleNote = run.stale
    ? "Ran on an earlier version of this scenario"
    : null;

  const baseText = [
    runLabel,
    outcomeLabel,
    trialLabel,
    suiteLabel,
    agentLabel,
    staleNote,
  ]
    .filter(Boolean)
    .join(" · ");

  if (isOtherAgent && currentAgentVersion) {
    return `${baseText} — not the current agent (${currentAgentVersion})`;
  }
  return baseText;
}

export default function RecentRunsDots({
  recentRuns,
  maxDots = DEFAULT_MAX_DOTS,
  currentAgentVersion = null,
}: RecentRunsDotsProps) {
  if (!recentRuns || recentRuns.length === 0) {
    return null;
  }

  // Backend sends newest-first; render oldest-to-latest left-to-right.
  const orderedRuns = recentRuns.slice(0, maxDots).reverse();

  return (
    <Stack
      direction="row"
      spacing={0.5}
      alignItems="center"
      data-testid="recent-runs-dots"
      sx={{ minHeight: 20 }}
    >
      {orderedRuns.map((run) => {
        const isOtherAgent = Boolean(
          currentAgentVersion &&
            run.agent_version_label &&
            run.agent_version_label !== currentAgentVersion,
        );
        const solidColor = OUTCOME_SOLID_TOKEN[run.outcome];
        const tintColor = OUTCOME_TINT_TOKEN[run.outcome];
        const tooltipText = formatRunTooltip(
          run,
          currentAgentVersion,
          isOtherAgent,
        );

        const backgroundColor = run.stale
          ? "transparent"
          : isOtherAgent
            ? tintColor
            : solidColor;
        const hasOutline = run.stale || isOtherAgent;

        return (
          <Tooltip key={run.test_execution_id} arrow title={tooltipText}>
            <Box
              role="img"
              aria-label={tooltipText}
              data-outcome={run.outcome}
              data-stale={String(run.stale)}
              data-other-agent={String(isOtherAgent)}
              sx={{
                width: 8,
                height: 8,
                borderRadius: "50%",
                flexShrink: 0,
                boxSizing: "border-box",
                bgcolor: backgroundColor,
                border: hasOutline ? "1.5px solid" : "none",
                borderColor: hasOutline ? solidColor : "transparent",
              }}
            />
          </Tooltip>
        );
      })}
    </Stack>
  );
}
