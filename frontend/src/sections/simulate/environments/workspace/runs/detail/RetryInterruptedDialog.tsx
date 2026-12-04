import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";

import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import {
  useResumeRun,
  useRunResumePlan,
} from "src/api/simulate-environments/rerunScenarios";
import type {
  ApiErrorResponseApi,
  RunResumePlanResponseApi,
} from "src/generated/api-contracts/api.schemas";

import { RETRY_INTERRUPTED_COPY } from "./runAgain.constants";

export interface RetryInterruptedDialogProps {
  open: boolean;
  executionId: string;
  unfinishedCount?: number | null;
  onClose: () => void;
}

export default function RetryInterruptedDialog({
  open,
  executionId,
  unfinishedCount = null,
  onClose,
}: RetryInterruptedDialogProps) {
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
      ? RETRY_INTERRUPTED_COPY.leadWithFinished(finishedCount)
      : RETRY_INTERRUPTED_COPY.leadWithoutFinished;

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
              {RETRY_INTERRUPTED_COPY.externalToolsWarningBody}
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
      title={RETRY_INTERRUPTED_COPY.title(displayCount)}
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
