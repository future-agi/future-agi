import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";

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
            flexShrink: 0,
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
      sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
    >
      {pendingEvalLabel(evalItem.status, trialState, stageType)}
    </Typography>
  );

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ px: 2, py: 1.125 }}
    >
      <Box
        sx={{
          width: 28,
          height: 28,
          borderRadius: "6px",
          display: "grid",
          placeItems: "center",
          flexShrink: 0,
          bgcolor: "background.neutral",
          color: "text.tertiary",
        }}
      >
        <Iconify icon="solar:shield-check-linear" width={14} />
      </Box>
      <Box flex={1} minWidth={0}>
        <Typography noWrap sx={{ typography: "s2", fontWeight: 600 }}>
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
    score: PropTypes.number,
    passed: PropTypes.bool,
    reason: PropTypes.string,
    status: PropTypes.string,
    required: PropTypes.bool,
  }).isRequired,
  trialState: PropTypes.string,
  stageType: PropTypes.string,
};

export default function LiveRunRightPane({
  trial = null,
  evidence = null,
  stageType = null,
}) {
  if (!trial) {
    return (
      <Box sx={{ p: 2 }} data-testid="live-right-pane-empty">
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {LIVE_RUN_COPY.columns.selectScenarioPrompt}
        </Typography>
      </Box>
    );
  }

  const subgoals = Array.isArray(evidence?.subgoals) ? evidence.subgoals : [];
  const evals = Array.isArray(evidence?.evals) ? evidence.evals : [];
  const passedSubgoalsCount = subgoals.filter(
    (subgoal) => subgoal.passed === true,
  ).length;
  const isTrialActive = ACTIVE_LIVE_TRIAL_STATES.has(trial.state);

  return (
    <Box data-testid="live-right-pane">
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
              <SubGoalRow key={`${subgoal.name}-${index}`} subgoal={subgoal} />
            ))}
          </Stack>
        ) : (
          <Typography
            sx={{ px: 2, py: 1.5, typography: "s3", color: "text.tertiary" }}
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
              <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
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
            sx={{ px: 2, py: 1.5, typography: "s3", color: "text.tertiary" }}
          >
            {isTrialActive
              ? LIVE_RUN_COPY.rightPane.evalsPending
              : LIVE_RUN_COPY.rightPane.evalsEmpty}
          </Typography>
        )}
      </Box>

      {trial.ended_reason?.text && (
        <Box
          data-testid="live-trial-ended-reason"
          sx={{
            borderTop: "1px solid",
            borderColor: "divider",
            px: 2,
            py: 1.5,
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
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {trial.ended_reason.text}
          </Typography>
        </Box>
      )}

      {trial.critical && (
        <Stack
          direction="row"
          spacing={0.75}
          alignItems="flex-start"
          sx={{
            borderTop: "1px solid",
            borderColor: "divider",
            px: 2,
            py: 1.5,
          }}
        >
          <Iconify
            icon="solar:danger-triangle-bold"
            width={14}
            sx={{ color: "status.danger.fg", flexShrink: 0, mt: "2px" }}
          />
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            <Box
              component="span"
              sx={{ fontWeight: 600, color: "text.primary" }}
            >
              {LIVE_RUN_COPY.rightPane.criticalLabel}
            </Box>
            {` · ${LIVE_RUN_COPY.rightPane.criticalNote}`}
          </Typography>
        </Stack>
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
    subgoals: PropTypes.array,
    evals: PropTypes.array,
  }),
  stageType: PropTypes.string,
};
