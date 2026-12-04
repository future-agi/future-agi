import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { LIVE_TRIAL_STATE } from "src/api/simulate-environments/liveRun.constants";
import {
  ACTIVE_LIVE_TRIAL_STATES,
  LIVE_EVAL_STATUS,
  LIVE_RUN_COPY,
} from "./liveRunView.constants";

function ColumnHeader({ children }) {
  return (
    <Typography
      sx={{
        px: 2,
        py: 1.25,
        typography: "s3",
        fontWeight: 600,
        color: "text.tertiary",
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      {children}
    </Typography>
  );
}

ColumnHeader.propTypes = {
  children: PropTypes.node.isRequired,
};

function EvidenceErrorAlert({ isFetching, onRetry }) {
  return (
    <Box data-testid="live-right-pane-error" sx={{ p: 2 }}>
      <Alert severity="error">
        <Stack spacing={1} alignItems="flex-start">
          <Box>
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              {LIVE_RUN_COPY.rightPane.errorTitle}
            </Typography>
            <Typography sx={{ typography: "s3", mt: 0.25 }}>
              {LIVE_RUN_COPY.rightPane.errorBody}
            </Typography>
          </Box>
          {onRetry && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={isFetching}
              onClick={onRetry}
              data-testid="live-right-pane-retry"
            >
              {isFetching
                ? LIVE_RUN_COPY.rightPane.retryingLabel
                : LIVE_RUN_COPY.rightPane.retryLabel}
            </Button>
          )}
        </Stack>
      </Alert>
    </Box>
  );
}

EvidenceErrorAlert.propTypes = {
  isFetching: PropTypes.bool,
  onRetry: PropTypes.func,
};

function EvidenceLoadingSkeleton() {
  return (
    <Box
      role="status"
      aria-label={LIVE_RUN_COPY.rightPane.loadingAriaLabel}
      data-testid="live-right-pane-loading"
    >
      <Box data-testid="live-subgoals-section">
        <ColumnHeader>
          {LIVE_RUN_COPY.rightPane.subgoalsTitle(0, 0)}
        </ColumnHeader>
        <Stack spacing={1.25} sx={{ px: 2, py: 1.5 }}>
          <Skeleton variant="text" width="85%" height={20} />
          <Skeleton variant="text" width="70%" height={20} />
          <Skeleton variant="text" width="78%" height={20} />
        </Stack>
      </Box>

      <Box
        data-testid="live-evals-section"
        sx={{ borderTop: "1px solid", borderColor: "divider" }}
      >
        <ColumnHeader>{LIVE_RUN_COPY.rightPane.evalsTitle}</ColumnHeader>
        <Stack spacing={1.25} sx={{ px: 2, py: 1.5 }}>
          <Skeleton variant="text" width="75%" height={20} />
          <Skeleton variant="text" width="60%" height={20} />
        </Stack>
      </Box>
    </Box>
  );
}

function formatEvalScore(evalItem) {
  if (typeof evalItem.score === "number" && Number.isFinite(evalItem.score)) {
    if (evalItem.score >= 0 && evalItem.score <= 1) {
      return String(Math.round(evalItem.score * 100));
    }
    return String(Number(evalItem.score.toFixed(1)));
  }
  if (evalItem.passed === true) return LIVE_RUN_COPY.rightPane.evalPassed;
  if (evalItem.passed === false) return LIVE_RUN_COPY.rightPane.evalFailed;
  return LIVE_RUN_COPY.rightPane.evalQueued;
}

function pendingEvalLabel(evalStatus, trialState, stageType) {
  if (evalStatus === LIVE_EVAL_STATUS.TIMED_OUT) {
    return LIVE_RUN_COPY.rightPane.evalTimedOut;
  }
  if (
    evalStatus === LIVE_EVAL_STATUS.FAILED ||
    evalStatus === LIVE_EVAL_STATUS.ERROR
  ) {
    return LIVE_RUN_COPY.rightPane.evalError;
  }
  if (evalStatus === LIVE_EVAL_STATUS.SKIPPED) {
    return LIVE_RUN_COPY.rightPane.evalSkipped;
  }
  if (trialState === LIVE_TRIAL_STATE.GRADING) {
    return LIVE_RUN_COPY.rightPane.evalScoring;
  }
  if (trialState === LIVE_TRIAL_STATE.RUNNING) {
    return (
      LIVE_RUN_COPY.rightPane.evalAfterStage[stageType] ??
      LIVE_RUN_COPY.rightPane.evalAfterDefault
    );
  }
  return LIVE_RUN_COPY.rightPane.evalQueued;
}

function SubGoalRow({ subgoal }) {
  const isPassed = subgoal.passed === true;
  const isFailed = subgoal.passed === false;
  const statusNote = isPassed
    ? LIVE_RUN_COPY.rightPane.subgoalPassed
    : isFailed
      ? LIVE_RUN_COPY.rightPane.subgoalFailed
      : subgoal.result || LIVE_RUN_COPY.rightPane.subgoalPending;

  return (
    <Stack direction="row" spacing={1} alignItems="flex-start">
      {isPassed ? (
        <Iconify
          icon="solar:check-circle-bold"
          width={15}
          sx={{ color: "status.success.fg", flexShrink: 0, mt: "2px" }}
        />
      ) : isFailed ? (
        <Iconify
          icon="solar:close-circle-bold"
          width={15}
          sx={{ color: "status.danger.fg", flexShrink: 0, mt: "2px" }}
        />
      ) : (
        <Box
          aria-hidden="true"
          sx={{
            width: 13,
            height: 13,
            mt: "3px",
            mx: "1px",
            borderRadius: "50%",
            flexShrink: 0,
            border: "1.5px solid",
            borderColor: "text.disabled",
          }}
        />
      )}

      <Box flex={1} minWidth={0}>
        <Typography sx={{ typography: "s2", color: "text.primary" }}>
          {subgoal.name}
        </Typography>
        {subgoal.reason && (
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}
          >
            {subgoal.reason}
          </Typography>
        )}
      </Box>

      <Typography
        sx={{
          typography: "s3",
          color: isFailed ? "status.danger.fg" : "text.tertiary",
          flexShrink: 0,
        }}
      >
        {statusNote}
      </Typography>
    </Stack>
  );
}

SubGoalRow.propTypes = {
  subgoal: PropTypes.shape({
    name: PropTypes.string.isRequired,
    passed: PropTypes.bool,
    result: PropTypes.string,
    reason: PropTypes.string,
    judged: PropTypes.bool,
  }).isRequired,
};

function EvalRow({ evalItem, trialState, stageType }) {
  const isScored =
    evalItem.status === LIVE_EVAL_STATUS.SUCCEEDED ||
    evalItem.score != null ||
    evalItem.passed != null;
  const dotColor =
    evalItem.passed === true
      ? "status.success.solid"
      : evalItem.passed === false
        ? "status.danger.solid"
        : "text.disabled";
  const scoreValue = formatEvalScore(evalItem);

  const trailing = isScored ? (
    <Tooltip title={evalItem.reason || ""} arrow>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.625}
        sx={{ flexShrink: 0 }}
      >
        <Box
          aria-hidden="true"
          sx={{
            width: 8,
            height: 8,
            borderRadius: "50%",
            bgcolor: dotColor,
          }}
        />
        <Typography
          sx={{
            typography: "s2",
            fontWeight: 600,
            color: "text.primary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {scoreValue}
        </Typography>
      </Stack>
    </Tooltip>
  ) : (
    <Typography
      sx={{
        typography: "s3",
        color: "text.tertiary",
        flexShrink: 0,
      }}
    >
      {pendingEvalLabel(evalItem.status, trialState, stageType)}
    </Typography>
  );

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{ px: 2, py: 1.25 }}
    >
      <Box flex={1} minWidth={0}>
        <Typography noWrap sx={{ typography: "s2", color: "text.primary" }}>
          {evalItem.name}
        </Typography>
        {evalItem.required && (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {LIVE_RUN_COPY.rightPane.evalRequiredTag}
          </Typography>
        )}
      </Box>
      {trailing}
    </Stack>
  );
}

EvalRow.propTypes = {
  evalItem: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string.isRequired,
    status: PropTypes.string,
    score: PropTypes.number,
    passed: PropTypes.bool,
    reason: PropTypes.string,
    required: PropTypes.bool,
  }).isRequired,
  trialState: PropTypes.string,
  stageType: PropTypes.string,
};

export default function LiveRunRightPane({
  trial,
  evidence,
  stageType = null,
  isLoading = false,
  isFetching = false,
  isError = false,
  onRetry = null,
}) {
  if (!trial) {
    return null;
  }

  const hasEvidence = Boolean(evidence);
  const subgoals = Array.isArray(evidence?.subgoals) ? evidence.subgoals : [];
  const evals = Array.isArray(evidence?.evals) ? evidence.evals : [];
  const isTrialActive = ACTIVE_LIVE_TRIAL_STATES.has(trial.state);
  const passedSubgoalsCount = subgoals.filter(
    (subgoal) => subgoal.passed === true,
  ).length;

  return (
    <Box data-testid="live-right-pane">
      {isError && !hasEvidence ? (
        <EvidenceErrorAlert isFetching={isFetching} onRetry={onRetry} />
      ) : isLoading && !hasEvidence ? (
        <EvidenceLoadingSkeleton />
      ) : !hasEvidence ? (
        <EvidenceLoadingSkeleton />
      ) : (
        <>
          {isError && (
            <EvidenceErrorAlert isFetching={isFetching} onRetry={onRetry} />
          )}

          <Box data-testid="live-subgoals-section">
            <ColumnHeader>
              {LIVE_RUN_COPY.rightPane.subgoalsTitle(
                passedSubgoalsCount,
                subgoals.length,
              )}
            </ColumnHeader>
            {subgoals.length > 0 ? (
              <Stack spacing={1.25} sx={{ px: 2, py: 1.5 }}>
                {subgoals.map((subgoal, index) => (
                  <SubGoalRow
                    key={`${subgoal.name}-${index}`}
                    subgoal={subgoal}
                  />
                ))}
              </Stack>
            ) : (
              <Typography
                sx={{
                  px: 2,
                  py: 1.5,
                  typography: "s3",
                  color: "text.tertiary",
                }}
              >
                {isTrialActive
                  ? LIVE_RUN_COPY.rightPane.subgoalsPending
                  : LIVE_RUN_COPY.rightPane.subgoalsEmpty}
              </Typography>
            )}
          </Box>

          <Box
            data-testid="live-evals-section"
            sx={{ borderTop: "1px solid", borderColor: "divider" }}
          >
            <ColumnHeader>{LIVE_RUN_COPY.rightPane.evalsTitle}</ColumnHeader>
            {evals.length > 0 ? (
              <Stack
                divider={
                  <Box
                    sx={{ borderBottom: "1px solid", borderColor: "divider" }}
                  />
                }
              >
                {evals.map((evalItem, index) => (
                  <EvalRow
                    key={evalItem.id || `${evalItem.name}-${index}`}
                    evalItem={evalItem}
                    trialState={trial.state}
                    stageType={stageType}
                  />
                ))}
              </Stack>
            ) : (
              <Typography
                sx={{
                  px: 2,
                  py: 1.5,
                  typography: "s3",
                  color: "text.tertiary",
                }}
              >
                {isTrialActive
                  ? LIVE_RUN_COPY.rightPane.evalsPending
                  : LIVE_RUN_COPY.rightPane.evalsEmpty}
              </Typography>
            )}
          </Box>
        </>
      )}

      {trial.critical && (
        <Box
          sx={{
            px: 2,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Stack direction="row" spacing={0.75} alignItems="center">
            <Iconify
              icon="solar:danger-triangle-linear"
              width={14}
              sx={{ color: "status.danger.fg", flexShrink: 0 }}
            />
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              <Box
                component="span"
                sx={{ fontWeight: 600, color: "text.primary" }}
              >
                {`${LIVE_RUN_COPY.rightPane.criticalLabel} · `}
              </Box>
              {LIVE_RUN_COPY.rightPane.criticalNote}
            </Typography>
          </Stack>
        </Box>
      )}

      {trial.ended_reason?.text && (
        <Box
          data-testid="live-right-pane-ended-reason"
          sx={{
            px: 2,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{
              typography: "s3",
              fontWeight: 600,
              color: "text.tertiary",
              mb: 0.5,
            }}
          >
            {LIVE_RUN_COPY.rightPane.endedReasonHeading}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {trial.ended_reason.text}
          </Typography>
        </Box>
      )}
    </Box>
  );
}

LiveRunRightPane.propTypes = {
  trial: PropTypes.shape({
    call_execution_id: PropTypes.string,
    state: PropTypes.string,
    critical: PropTypes.bool,
    ended_reason: PropTypes.shape({
      code: PropTypes.string,
      domain: PropTypes.string,
      text: PropTypes.string,
    }),
  }),
  evidence: PropTypes.shape({
    subgoals: PropTypes.arrayOf(PropTypes.object),
    evals: PropTypes.arrayOf(PropTypes.object),
  }),
  stageType: PropTypes.string,
  isLoading: PropTypes.bool,
  isFetching: PropTypes.bool,
  isError: PropTypes.bool,
  onRetry: PropTypes.func,
};
