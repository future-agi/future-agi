import PropTypes from "prop-types";
import { useCallback, useEffect, useRef, useState } from "react";
import { Button, Typography } from "@mui/material";
import * as notistack from "notistack";
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import { useCancelExecution } from "src/sections/common/simulation/hooks/useCancelExecution";
import { liveRunKey } from "src/api/simulate-environments/liveRun";
import {
  LIVE_RUN_STATUS,
  isTerminalLiveRunStatus,
} from "src/api/simulate-environments/liveRun.constants";
import { refusalText } from "../evals/refusalText";
import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";
import {
  LIVE_STOP_COPY,
  STOPPABLE_LIVE_RUN_STATUSES,
  cancellingRunToastKey,
} from "./detail/live/liveStop.constants";

const closeSnackbarSafely = (key) => {
  if (
    key != null &&
    Object.prototype.hasOwnProperty.call(notistack, "closeSnackbar") &&
    typeof notistack.closeSnackbar === "function"
  ) {
    notistack.closeSnackbar(key);
  }
};

/**
 * Stop a live simulation run, from the runs table or the run-detail header.
 *
 * Keeps the confirm dialog before cancelling, disables immediately once a stop
 * is requested or in flight, and invalidates both v3 and live-run queries.
 */
export default function StopRunControl({
  executionId,
  stoppable,
  runStatus = null,
  stopRequested = false,
  onStopRequested,
  label = "Stop",
}) {
  const isServerStopRequested =
    Boolean(stopRequested) || runStatus === LIVE_RUN_STATUS.STOP_REQUESTED;
  const isStoppable =
    stoppable !== undefined
      ? Boolean(stoppable)
      : STOPPABLE_LIVE_RUN_STATUSES.has(runStatus);

  useEffect(() => {
    if (!executionId || !isTerminalLiveRunStatus(runStatus)) return;
    closeSnackbarSafely(cancellingRunToastKey(executionId));
  }, [executionId, runStatus]);

  if (!executionId || (!isStoppable && !isServerStopRequested)) return null;
  return (
    <StopRunButton
      executionId={executionId}
      label={label}
      stopRequested={isServerStopRequested}
      onStopRequested={onStopRequested}
    />
  );
}

StopRunControl.propTypes = {
  executionId: PropTypes.string,
  stoppable: PropTypes.bool,
  runStatus: PropTypes.string,
  stopRequested: PropTypes.bool,
  onStopRequested: PropTypes.func,
  label: PropTypes.string,
};

function StopRunButton({ executionId, label, stopRequested, onStopRequested }) {
  const [confirming, setConfirming] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const submittingRef = useRef(false);
  const mountedRef = useRef(true);
  const activeExecutionIdRef = useRef(executionId);
  const requestGenerationRef = useRef(0);
  const toastKeyRef = useRef(null);
  const wasStopRequestedRef = useRef(stopRequested);
  const queryClient = useQueryClient();
  const cancel = useCancelExecution({
    errorHandled: true,
    onSuccess: (_data, submittedExecutionId) => {
      queryClient.invalidateQueries({ queryKey: ["run-test-executions"] });
      queryClient.invalidateQueries({
        queryKey: ["simulation-run-results-v3", submittedExecutionId],
      });
      queryClient.invalidateQueries({
        queryKey: liveRunKey(submittedExecutionId),
      });
    },
  });
  const { canRun } = useSimulationAccess();

  const dismissCancellingToast = useCallback((targetExecutionId) => {
    if (toastKeyRef.current != null) {
      closeSnackbarSafely(toastKeyRef.current);
      toastKeyRef.current = null;
    }
    closeSnackbarSafely(cancellingRunToastKey(targetExecutionId));
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    activeExecutionIdRef.current = executionId;
    requestGenerationRef.current += 1;
    setConfirming(false);
    setSubmitted(false);
    submittingRef.current = false;
    return () => {
      dismissCancellingToast(executionId);
    };
  }, [dismissCancellingToast, executionId]);

  useEffect(() => {
    if (stopRequested) {
      dismissCancellingToast(executionId);
    } else if (wasStopRequestedRef.current) {
      setSubmitted(false);
      submittingRef.current = false;
    }
    wasStopRequestedRef.current = stopRequested;
  }, [dismissCancellingToast, executionId, stopRequested]);

  const isCurrentPending =
    cancel.isPending &&
    (cancel.variables === undefined || cancel.variables === executionId);
  const isStopLocked = stopRequested || submitted || isCurrentPending;
  const isDisabled = !canRun || isStopLocked;

  const buttonLabel = isCurrentPending
    ? LIVE_STOP_COPY.stoppingLabel
    : stopRequested || submitted
      ? LIVE_STOP_COPY.stopRequestedLabel
      : label;

  const onConfirm = () => {
    setConfirming(false);
    if (!canRun || isStopLocked || submittingRef.current) return;
    const submittedExecutionId = executionId;
    requestGenerationRef.current += 1;
    const requestGeneration = requestGenerationRef.current;
    submittingRef.current = true;
    setSubmitted(true);
    cancel.mutate(submittedExecutionId, {
      onSuccess: () => {
        const isStale =
          !mountedRef.current ||
          activeExecutionIdRef.current !== submittedExecutionId ||
          requestGenerationRef.current !== requestGeneration;
        if (isStale) {
          dismissCancellingToast(submittedExecutionId);
          return;
        }
        submittingRef.current = false;
        onStopRequested?.();
        if (wasStopRequestedRef.current) {
          dismissCancellingToast(submittedExecutionId);
          return;
        }
        const deterministicKey = cancellingRunToastKey(submittedExecutionId);
        toastKeyRef.current =
          notistack.enqueueSnackbar(LIVE_STOP_COPY.cancellingToast, {
            variant: "success",
            ...(deterministicKey ? { key: deterministicKey } : {}),
          }) ?? deterministicKey;
      },
      // A 409 is the server declining to stop this run (a finished run whose
      // evals are being graded again) and says why; any other failure keeps
      // the generic line.
      onError: (error) => {
        const isStale =
          !mountedRef.current ||
          activeExecutionIdRef.current !== submittedExecutionId ||
          requestGenerationRef.current !== requestGeneration;
        if (isStale) {
          dismissCancellingToast(submittedExecutionId);
          return;
        }
        submittingRef.current = false;
        setSubmitted(false);
        dismissCancellingToast(submittedExecutionId);
        notistack.enqueueSnackbar(
          error?.statusCode === 409
            ? refusalText(error, LIVE_STOP_COPY.stopFallbackError)
            : LIVE_STOP_COPY.stopFallbackError,
          { variant: "error" },
        );
      },
    });
  };

  return (
    // The dialog portals out of the DOM but its React events still bubble here,
    // so stop them at the root — a click inside must never open the table row.
    <span
      onClick={(event) => event.stopPropagation()}
      role="presentation"
      style={{ display: "inline-flex" }}
    >
      <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.stop}>
        <Button
          variant="outlined"
          color="error"
          size="small"
          aria-label={LIVE_STOP_COPY.stopButtonAriaLabel}
          disabled={isDisabled}
          onClick={() => {
            if (!isDisabled) setConfirming(true);
          }}
          startIcon={<Iconify icon="solar:stop-circle-linear" width={12} />}
          sx={{
            flexShrink: 0,
            whiteSpace: "nowrap",
            minWidth: 0,
          }}
        >
          {buttonLabel}
        </Button>
      </ViewerLock>
      <ConfirmDialog
        open={confirming && canRun && !isStopLocked}
        onClose={() => setConfirming(false)}
        title={LIVE_STOP_COPY.confirmTitle}
        content={
          <Typography component="span" sx={{ typography: "s2" }}>
            {LIVE_STOP_COPY.confirmBody}
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={isDisabled}
            onClick={onConfirm}
            sx={{ px: 3 }}
          >
            {LIVE_STOP_COPY.confirmAction}
          </Button>
        }
      />
    </span>
  );
}

StopRunButton.propTypes = {
  executionId: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  stopRequested: PropTypes.bool.isRequired,
  onStopRequested: PropTypes.func,
};
