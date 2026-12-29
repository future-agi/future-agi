import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { Button, Typography } from "@mui/material";
import * as notistack from "notistack";
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import { useCancelExecution } from "src/sections/common/simulation/hooks/useCancelExecution";
import { liveRunKey } from "src/api/simulate-environments/liveRun";
import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun.constants";
import { refusalText } from "../evals/refusalText";
import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";
import {
  LIVE_STOP_COPY,
  STOPPABLE_LIVE_RUN_STATUSES,
} from "./detail/live/liveStop.constants";

/**
 * @typedef {object} StopRunControlProps
 * @property {string} [executionId]
 * @property {boolean} [stoppable]
 * @property {string | null} [runStatus]
 * @property {boolean} [stopRequested]
 * @property {() => void} [onStopRequested]
 * @property {boolean} [liveViewEnabled]
 * @property {string} [label]
 */

/**
 * Stop a live simulation run, from the runs table or the run-detail header.
 *
 * Keeps the confirm dialog before cancelling, disables immediately once a stop
 * is requested or in flight, and invalidates both v3 and live-run queries.
 *
 * @param {StopRunControlProps} props
 */
export default function StopRunControl({
  executionId,
  stoppable,
  runStatus = null,
  stopRequested = false,
  onStopRequested,
  liveViewEnabled = false,
  label = "Stop",
}) {
  const isServerStopRequested =
    Boolean(stopRequested) || runStatus === LIVE_RUN_STATUS.STOP_REQUESTED;
  const isStoppable =
    stoppable !== undefined
      ? Boolean(stoppable)
      : STOPPABLE_LIVE_RUN_STATUSES.has(runStatus);

  if (!executionId || (!isStoppable && !isServerStopRequested)) return null;
  return (
    <StopRunButton
      executionId={executionId}
      label={label}
      stopRequested={isServerStopRequested}
      onStopRequested={onStopRequested}
      liveViewEnabled={liveViewEnabled}
    />
  );
}

StopRunControl.propTypes = {
  executionId: PropTypes.string,
  stoppable: PropTypes.bool,
  runStatus: PropTypes.string,
  stopRequested: PropTypes.bool,
  onStopRequested: PropTypes.func,
  liveViewEnabled: PropTypes.bool,
  label: PropTypes.string,
};

function StopRunButton({
  executionId,
  label,
  stopRequested,
  onStopRequested,
  liveViewEnabled,
}) {
  const [confirming, setConfirming] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const submittingRef = useRef(false);
  const mountedRef = useRef(true);
  const activeExecutionIdRef = useRef(executionId);
  const requestGenerationRef = useRef(0);
  const wasStopRequestedRef = useRef(stopRequested);
  const liveViewEnabledRef = useRef(liveViewEnabled);
  liveViewEnabledRef.current = liveViewEnabled;
  const queryClient = useQueryClient();
  const cancel = useCancelExecution({
    errorHandled: true,
    onSuccess: (_data, submittedExecutionId) => {
      queryClient.invalidateQueries({ queryKey: ["run-test-executions"] });
      queryClient.invalidateQueries({
        queryKey: ["simulation-run-results-v3", submittedExecutionId],
      });
      if (liveViewEnabledRef.current) {
        queryClient.invalidateQueries({
          queryKey: liveRunKey(submittedExecutionId),
        });
      }
    },
  });
  const { canRun } = useSimulationAccess();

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
  }, [executionId]);

  useEffect(() => {
    if (!stopRequested && wasStopRequestedRef.current) {
      setSubmitted(false);
      submittingRef.current = false;
    }
    wasStopRequestedRef.current = stopRequested;
  }, [stopRequested]);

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
    const submittedLiveViewEnabled = liveViewEnabled;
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
          return;
        }
        submittingRef.current = false;
        if (!submittedLiveViewEnabled) {
          notistack.enqueueSnackbar(LIVE_STOP_COPY.legacyStopSuccessToast, {
            variant: "success",
          });
        }
        onStopRequested?.();
      },
      // A 409 is the server declining to stop this run (a finished run whose
      // evals are being graded again) and says why; any other failure keeps
      // the generic line.
      onError: (error) => {
        const isStale =
          !mountedRef.current ||
          activeExecutionIdRef.current !== submittedExecutionId ||
          requestGenerationRef.current !== requestGeneration;
        if (!isStale) {
          submittingRef.current = false;
          setSubmitted(false);
        }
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
          startIcon={<Iconify icon="solar:stop-circle-linear" width={11} />}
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
            {liveViewEnabled
              ? LIVE_STOP_COPY.confirmBody
              : LIVE_STOP_COPY.legacyConfirmBody}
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
  liveViewEnabled: PropTypes.bool.isRequired,
};
