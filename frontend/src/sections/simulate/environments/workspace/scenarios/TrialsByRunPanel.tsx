import { Box, Button, Skeleton, Stack, Tooltip, Typography } from "@mui/material";
import {
  RECENT_RUN_OUTCOME,
  TRIAL_OUTCOME,
  type RecentRunOutcome,
  type ScenarioRunDetail,
  type TrialOutcome,
} from "src/api/simulate-environments/scenarioHistory";

const RUN_OUTCOME_LABEL: Record<RecentRunOutcome, string> = {
  [RECENT_RUN_OUTCOME.PASSED]: "Passed",
  [RECENT_RUN_OUTCOME.FAILED]: "Failed",
  [RECENT_RUN_OUTCOME.FLAKY]: "Flaky",
  [RECENT_RUN_OUTCOME.INCONCLUSIVE]: "Inconclusive",
};

const TRIAL_OUTCOME_LABEL: Record<TrialOutcome, string> = {
  [TRIAL_OUTCOME.PASSED]: "Passed",
  [TRIAL_OUTCOME.FAILED]: "Failed",
  [TRIAL_OUTCOME.ERROR]: "Error",
  [TRIAL_OUTCOME.INCONCLUSIVE]: "Inconclusive",
};

const TRIAL_OUTCOME_COLOR: Record<TrialOutcome, string> = {
  [TRIAL_OUTCOME.PASSED]: "status.success.solid",
  [TRIAL_OUTCOME.FAILED]: "status.danger.solid",
  [TRIAL_OUTCOME.ERROR]: "status.danger.solid",
  [TRIAL_OUTCOME.INCONCLUSIVE]: "status.neutral.solid",
};

export interface TrialsByRunPanelProps {
  runs: readonly ScenarioRunDetail[];
  isLoading?: boolean;
  isError?: boolean;
  truncated?: boolean;
  onRetry?: () => void;
}

function formatRunSummary(run: ScenarioRunDetail): string {
  if (run.total_trials === 0) {
    return RUN_OUTCOME_LABEL[run.outcome];
  }
  return `${run.passed_trials} of ${run.total_trials} passed · ${RUN_OUTCOME_LABEL[run.outcome]}`;
}

function formatRunMeta(run: ScenarioRunDetail): string {
  return [
    run.suite_version_label ? `suite ${run.suite_version_label}` : null,
    run.agent_version_label ? `agent ${run.agent_version_label}` : null,
    run.stale ? "Earlier version" : null,
  ]
    .filter(Boolean)
    .join(" · ");
}

export default function TrialsByRunPanel({
  runs,
  isLoading = false,
  isError = false,
  truncated = false,
  onRetry,
}: TrialsByRunPanelProps) {
  if (!isLoading && !isError && runs.length === 0) {
    return null;
  }

  return (
    <Box data-testid="trials-by-run-panel">
      <Typography
        sx={{
          typography: "s1",
          fontWeight: 600,
          color: "text.secondary",
          mb: 1,
        }}
      >
        Trials by run
      </Typography>

      {isLoading ? (
        <Stack
          spacing={1}
          data-testid="trials-by-run-loading"
          sx={{
            p: 1.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
          }}
        >
          <Skeleton variant="rounded" height={20} />
          <Skeleton variant="rounded" height={20} />
        </Stack>
      ) : isError ? (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1.5}
          sx={{
            px: 1.75,
            py: 1.25,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
          }}
        >
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {"Couldn\u2019t load trials by run."}
          </Typography>
          {onRetry && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={onRetry}
            >
              Retry
            </Button>
          )}
        </Stack>
      ) : (
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            overflow: "hidden",
          }}
        >
          {runs.map((run, index) => {
            const runLabel =
              run.run_number !== null ? `Run ${run.run_number}` : "Run";
            const runMeta = formatRunMeta(run);
            const labelNode = (
              <Typography
                noWrap
                sx={{ typography: "s1", color: "text.secondary" }}
              >
                {runLabel}
              </Typography>
            );
            return (
              <Box
                key={run.test_execution_id}
                sx={{
                  display: "grid",
                  gridTemplateColumns: "124px minmax(0, 1fr) auto",
                  alignItems: "center",
                  columnGap: 2,
                  minHeight: 31,
                  px: 1.75,
                  py: 0.625,
                  borderTop: index > 0 ? "1px solid" : "none",
                  borderColor: "divider",
                }}
              >
                <Box minWidth={0}>
                  {runMeta ? (
                    <Tooltip arrow title={runMeta}>
                      <Box
                        component="span"
                        sx={{ display: "inline-block", maxWidth: "100%" }}
                      >
                        {labelNode}
                      </Box>
                    </Tooltip>
                  ) : (
                    labelNode
                  )}
                </Box>

                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={0.5}
                  flexWrap="wrap"
                >
                  {run.trials.map((trial) => {
                    const trialColor = TRIAL_OUTCOME_COLOR[trial.outcome];
                    const trialLabel = TRIAL_OUTCOME_LABEL[trial.outcome];
                    const ariaLabel = `${runLabel}, trial ${trial.trial_index}, ${trialLabel}${trial.comparable ? "" : ", not comparable"}`;
                    const tooltipTitle =
                      "Trial " +
                      String(trial.trial_index) +
                      " · " +
                      trialLabel +
                      (trial.comparable ? "" : " (not comparable)");
                    const dotSx = {
                      p: 0,
                      width: 10,
                      height: 10,
                      borderRadius: "50%",
                      boxSizing: "border-box",
                      flexShrink: 0,
                      bgcolor: trial.comparable ? trialColor : "transparent",
                      border: trial.comparable ? "none" : "1.5px solid",
                      borderColor: trial.comparable
                        ? "transparent"
                        : trialColor,
                    } as const;

                    return (
                      <Tooltip
                        key={trial.call_execution_id}
                        arrow
                        title={tooltipTitle}
                      >
                        <Box
                          role="img"
                          aria-label={ariaLabel}
                          data-outcome={trial.outcome}
                          data-comparable={String(trial.comparable)}
                          sx={dotSx}
                        />
                      </Tooltip>
                    );
                  })}
                </Stack>

                <Typography
                  sx={{
                    typography: "s1",
                    color: "text.secondary",
                    fontVariantNumeric: "tabular-nums",
                    whiteSpace: "nowrap",
                  }}
                >
                  {formatRunSummary(run)}
                </Typography>
              </Box>
            );
          })}
          {truncated && (
            <Typography
              sx={{
                typography: "s3",
                color: "text.tertiary",
                px: 1.75,
                py: 0.75,
                borderTop: "1px solid",
                borderColor: "divider",
              }}
            >
              {`Showing latest ${runs.length} run${runs.length === 1 ? "" : "s"}`}
            </Typography>
          )}
        </Box>
      )}
    </Box>
  );
}
