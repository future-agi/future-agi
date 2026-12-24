import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";

import { useQueryClient } from "@tanstack/react-query";

import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { liveRunKey } from "src/api/simulate-environments/liveRun";
import { LIVE_TRIAL_STATE } from "src/api/simulate-environments/liveRun.constants";
import {
  useResumeRun,
  useRunResumePlan,
} from "src/api/simulate-environments/rerunScenarios";
import type {
  ApiErrorResponseApi,
  LiveRunSnapshotApi,
  ResumePlanTrialApi,
  RunResumePlanResponseApi,
} from "src/generated/api-contracts/api.schemas";

import { RETRY_INTERRUPTED_COPY } from "./runAgain.constants";

type PlanTrialWithOptionalState = ResumePlanTrialApi & {
  state?: string | null;
};

interface UnfinishedBreakdown {
  interruptedCount: number | null;
  notStartedCount: number | null;
}

function countBreakdownFromStates(
  states: ReadonlyArray<string | null | undefined>,
): UnfinishedBreakdown | null {
  if (states.length === 0) return null;
  let interruptedCount = 0;
  let notStartedCount = 0;
  for (const state of states) {
    if (state === LIVE_TRIAL_STATE.INTERRUPTED) {
      interruptedCount += 1;
    } else if (state === LIVE_TRIAL_STATE.NOT_STARTED) {
      notStartedCount += 1;
    } else {
      return null;
    }
  }
  return { interruptedCount, notStartedCount };
}

function resolveUnfinishedBreakdown({
  plan,
  unfinished,
  displayCount,
  liveSnapshot,
  interruptedCountProp,
  notStartedCountProp,
}: {
  plan: RunResumePlanResponseApi | undefined;
  unfinished: ReadonlyArray<PlanTrialWithOptionalState>;
  displayCount: number | null;
  liveSnapshot: LiveRunSnapshotApi | undefined;
  interruptedCountProp: number | null;
  notStartedCountProp: number | null;
}): UnfinishedBreakdown {
  if (plan) {
    if (unfinished.length === 0) {
      return { interruptedCount: null, notStartedCount: null };
    }

    const fromPlanStates = countBreakdownFromStates(
      unfinished.map((trial) => trial.state),
    );
    if (fromPlanStates) {
      return fromPlanStates;
    }

    if (Array.isArray(liveSnapshot?.trials) && liveSnapshot.trials.length > 0) {
      const trialStateByKey = new Map<string, string>();
      const trialStateByNameAndIndex = new Map<string, string>();
      for (const liveTrial of liveSnapshot.trials) {
        if (liveTrial.scenario_key) {
          trialStateByKey.set(liveTrial.scenario_key, liveTrial.state);
        }
        trialStateByNameAndIndex.set(
          `${liveTrial.scenario_name}::${liveTrial.trial_index}`,
          liveTrial.state,
        );
      }
      const matchedStates = unfinished.map((trial) => {
        if (trial.scenario_key && trialStateByKey.has(trial.scenario_key)) {
          return trialStateByKey.get(trial.scenario_key);
        }
        return trialStateByNameAndIndex.get(
          `${trial.scenario_name}::${trial.trial_index}`,
        );
      });
      const fromLiveTrials = countBreakdownFromStates(matchedStates);
      if (fromLiveTrials) {
        return fromLiveTrials;
      }
    }
  }

  const targetCount = plan ? unfinished.length : displayCount;
  if (
    typeof interruptedCountProp === "number" &&
    typeof notStartedCountProp === "number" &&
    interruptedCountProp >= 0 &&
    notStartedCountProp >= 0 &&
    interruptedCountProp + notStartedCountProp > 0 &&
    (targetCount == null ||
      interruptedCountProp + notStartedCountProp === targetCount)
  ) {
    return {
      interruptedCount: interruptedCountProp,
      notStartedCount: notStartedCountProp,
    };
  }

  const snapshotCounts = liveSnapshot?.run?.counts;
  if (
    typeof snapshotCounts?.interrupted === "number" &&
    typeof snapshotCounts?.not_started === "number" &&
    snapshotCounts.interrupted >= 0 &&
    snapshotCounts.not_started >= 0 &&
    snapshotCounts.interrupted + snapshotCounts.not_started > 0 &&
    (targetCount == null ||
      snapshotCounts.interrupted + snapshotCounts.not_started === targetCount)
  ) {
    return {
      interruptedCount: snapshotCounts.interrupted,
      notStartedCount: snapshotCounts.not_started,
    };
  }

  return { interruptedCount: null, notStartedCount: null };
}

export interface RetryInterruptedDialogProps {
  open: boolean;
  executionId: string;
  unfinishedCount?: number | null;
  interruptedCount?: number | null;
  notStartedCount?: number | null;
  onClose: () => void;
}

export default function RetryInterruptedDialog({
  open,
  executionId,
  unfinishedCount = null,
  interruptedCount = null,
  notStartedCount = null,
  onClose,
}: RetryInterruptedDialogProps) {
  const queryClient = useQueryClient();
  const { data, isLoading, isError, error, refetch } = useRunResumePlan(
    executionId,
    { enabled: open },
  );
  const resumeMutation = useResumeRun(executionId);

  const plan = data as RunResumePlanResponseApi | undefined;
  const unfinished = plan ? plan.unfinished : [];
  const finishedCount = plan ? plan.finished_count : 0;
  const externalActionTools = plan ? plan.external_action_tools : [];
  const displayCount = plan ? unfinished.length : unfinishedCount;
  const liveSnapshot = queryClient.getQueryData(
    liveRunKey(executionId),
  ) as LiveRunSnapshotApi | undefined;
  const breakdown = resolveUnfinishedBreakdown({
    plan,
    unfinished,
    displayCount,
    liveSnapshot,
    interruptedCountProp: interruptedCount,
    notStartedCountProp: notStartedCount,
  });

  const canConfirm =
    !isLoading &&
    !isError &&
    Boolean(plan) &&
    unfinished.length > 0 &&
    !resumeMutation.isPending;

  const loadError = error as ApiErrorResponseApi | null;
  const loadErrorDetail =
    (typeof loadError?.message === "string" && loadError.message) ||
    (typeof loadError?.detail === "string" && loadError.detail) ||
    RETRY_INTERRUPTED_COPY.loadErrorFallback;

  const handleClose = () => {
    if (!resumeMutation.isPending) {
      onClose();
    }
  };

  const handleConfirm = () => {
    if (!canConfirm) return;
    resumeMutation.mutate(undefined, {
      onSettled: (_result: unknown, mutationError: unknown) => {
        if (!mutationError) {
          onClose();
        }
      },
    });
  };

  const leadText =
    finishedCount > 0
      ? RETRY_INTERRUPTED_COPY.leadWithFinished(finishedCount, unfinished.length)
      : RETRY_INTERRUPTED_COPY.leadWithoutFinished(unfinished.length);

  let content = null;
  if (isLoading) {
    content = (
      <Stack direction="row" spacing={1.25} alignItems="center" sx={{ py: 1 }}>
        <CircularProgress size={16} />
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {RETRY_INTERRUPTED_COPY.loading}
        </Typography>
      </Stack>
    );
  } else if (isError) {
    content = (
      <Alert
        severity="error"
        action={
          <Button size="small" color="inherit" onClick={() => refetch()}>
            {RETRY_INTERRUPTED_COPY.retryLoadButton}
          </Button>
        }
      >
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {RETRY_INTERRUPTED_COPY.loadErrorTitle}
        </Typography>
        <Typography sx={{ typography: "s2", mt: 0.25 }}>
          {loadErrorDetail}
        </Typography>
      </Alert>
    );
  } else if (plan) {
    content = (
      <Stack spacing={1.5}>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {leadText}
        </Typography>

        {unfinished.length === 0 ? (
          <Alert severity="info">
            {RETRY_INTERRUPTED_COPY.emptyUnfinished}
          </Alert>
        ) : (
          <Box
            component="ul"
            data-testid="retry-unfinished-list"
            sx={{
              m: 0,
              pl: 2.5,
              maxHeight: 220,
              overflowY: "auto",
              display: "flex",
              flexDirection: "column",
              gap: 0.5,
            }}
          >
            {unfinished.map((trial) => (
              <Box
                component="li"
                key={`${trial.scenario_key ?? trial.scenario_name}::${trial.trial_index}`}
              >
                <Typography
                  component="span"
                  sx={{ typography: "s2", color: "text.primary" }}
                >
                  {RETRY_INTERRUPTED_COPY.trialLabel(
                    trial.scenario_name,
                    trial.trial_index,
                  )}
                </Typography>
              </Box>
            ))}
          </Box>
        )}

        {externalActionTools.length > 0 && (
          <Alert
            severity="warning"
            icon={<Iconify icon="solar:danger-triangle-linear" width={18} />}
            data-testid="retry-external-action-warning"
          >
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              {RETRY_INTERRUPTED_COPY.externalToolsWarningTitle}
            </Typography>
            <Typography sx={{ typography: "s2", mt: 0.25 }}>
              {RETRY_INTERRUPTED_COPY.externalToolsWarningBody(
                unfinished.length,
              )}
            </Typography>
            <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.25 }}>
              {externalActionTools.map((toolName) => (
                <Box component="li" key={toolName}>
                  <Typography
                    component="code"
                    sx={{
                      typography: "s2",
                      fontFamily: "monospace",
                      fontWeight: 500,
                    }}
                  >
                    {toolName}
                  </Typography>
                </Box>
              ))}
            </Box>
          </Alert>
        )}
      </Stack>
    );
  }

  return (
    <ConfirmDialog
      open={open}
      onClose={handleClose}
      closeDisabled={resumeMutation.isPending}
      PaperProps={{ sx: { maxWidth: 520 } }}
      title={RETRY_INTERRUPTED_COPY.title(displayCount, breakdown)}
      content={content}
      action={
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!canConfirm}
          onClick={handleConfirm}
        >
          {resumeMutation.isPending
            ? RETRY_INTERRUPTED_COPY.confirmingLabel
            : RETRY_INTERRUPTED_COPY.confirmLabel(displayCount)}
        </Button>
      }
    />
  );
}
