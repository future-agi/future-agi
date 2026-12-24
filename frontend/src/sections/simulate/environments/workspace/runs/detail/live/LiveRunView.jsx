import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Box, IconButton, Skeleton, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import {
  countTrialTurnsForRun,
  useLiveTrialEvidence,
} from "src/api/simulate-environments/liveRun";
import {
  LIVE_EVAL_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import "./stages";
import { stageFor } from "./stageFor";
import LiveRunHeader from "./LiveRunHeader";
import LiveRunBanners from "./LiveRunBanners";
import LiveRunRightPane from "./LiveRunRightPane";
import LiveScenarioList from "./LiveScenarioList";
import useLiveTrialSelection from "./useLiveTrialSelection";
import {
  LIVE_CLOCK_TICK_INTERVAL_MS,
  LIVE_RUN_COPY,
} from "./liveRunView.constants";
import {
  computeElapsedSeconds,
  computeEstimatedServerNowMs,
  computePauseCountdownSeconds,
  computeStalledState,
  normalizeLiveCounts,
  parseIsoMs,
} from "./liveRunTiming";

function resolveSlot(slot, context) {
  return typeof slot === "function" ? slot(context) : slot;
}

function trialStatusAppearance(trial) {
  if (!trial) {
    return {
      dotColor: "text.disabled",
      label: "",
      labelColor: "text.tertiary",
    };
  }
  if (trial.state === LIVE_TRIAL_STATE.DONE && trial.verdict) {
    if (trial.verdict === LIVE_TRIAL_VERDICT.PASSED) {
      return {
        dotColor: "status.success.solid",
        label: LIVE_RUN_COPY.trialVerdictLabel[LIVE_TRIAL_VERDICT.PASSED],
        labelColor: "status.success.fg",
      };
    }
    if (trial.verdict === LIVE_TRIAL_VERDICT.FAILED) {
      return {
        dotColor: "status.danger.solid",
        label: LIVE_RUN_COPY.trialVerdictLabel[LIVE_TRIAL_VERDICT.FAILED],
        labelColor: "status.danger.fg",
      };
    }
    return {
      dotColor: "text.disabled",
      label: LIVE_RUN_COPY.trialVerdictLabel[LIVE_TRIAL_VERDICT.UNMEASURED],
      labelColor: "text.tertiary",
    };
  }
  if (
    trial.state === LIVE_TRIAL_STATE.RUNNING ||
    trial.state === LIVE_TRIAL_STATE.GRADING
  ) {
    return {
      dotColor: "status.info.solid",
      label: LIVE_RUN_COPY.trialStateLabel[trial.state],
      labelColor: "status.info.fg",
    };
  }
  if (trial.state === LIVE_TRIAL_STATE.INTERRUPTED) {
    return {
      dotColor: "status.warning.solid",
      label: LIVE_RUN_COPY.trialStateLabel[LIVE_TRIAL_STATE.INTERRUPTED],
      labelColor: "status.warning.fg",
    };
  }
  return {
    dotColor: "text.disabled",
    label: LIVE_RUN_COPY.trialStateLabel[trial.state] ?? "",
    labelColor: "text.tertiary",
  };
}

function LiveRunLoadingShell({ onBack }) {
  return (
    <Box
      data-testid="live-run-loading"
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{
          px: 3,
          py: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        {onBack && (
          <IconButton
            size="small"
            onClick={onBack}
            aria-label={LIVE_RUN_COPY.header.backAriaLabel}
          >
            <Iconify
              icon="solar:alt-arrow-left-linear"
              width={18}
              sx={{ color: "text.subtitle" }}
            />
          </IconButton>
        )}
        <Box flex={1}>
          <Skeleton variant="text" width={180} height={24} />
          <Skeleton variant="text" width={360} height={16} />
        </Box>
      </Stack>
      <Box sx={{ p: 3 }}>
        <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
          {LIVE_RUN_COPY.columns.loadingLiveRun}
        </Typography>
      </Box>
    </Box>
  );
}

LiveRunLoadingShell.propTypes = {
  onBack: PropTypes.func,
};

export default function LiveRunView({
  env,
  executionId,
  liveRun,
  onBack,
  creditBanner = null,
  scenarioListSlot,
  selectedTrialId,
  onSelectTrial,
  stopControlSlot,
  stopBannerSlot,
  headerActionsSlot = null,
  groupBarSlot = null,
  epochBarSlot,
  rightPaneSlot,
}) {
  const run = liveRun?.run ?? null;
  const trials = useMemo(
    () => (Array.isArray(liveRun?.trials) ? liveRun.trials : []),
    [liveRun?.trials],
  );
  const serverNow = liveRun?.serverNow ?? null;
  const isTerminal = Boolean(liveRun?.isTerminal);
  const isLoading = Boolean(liveRun?.isLoading);

  const [clientNowMs, setClientNowMs] = useState(() => Date.now());
  const clockAnchorRef = useRef({
    serverNowKey: null,
    serverMs: null,
    clientMs: null,
  });

  const parsedServerNowMs = parseIsoMs(serverNow);
  if (
    serverNow !== clockAnchorRef.current.serverNowKey &&
    parsedServerNowMs != null
  ) {
    clockAnchorRef.current = {
      serverNowKey: serverNow,
      serverMs: parsedServerNowMs,
      clientMs: Date.now(),
    };
  }

  const pauseKey = run?.pause
    ? `${run.pause.provider}:${run.pause.status_code}:${run.pause.retry_after_s}:${run.pause.since ?? ""}`
    : null;
  const pauseObservedAtRef = useRef({ key: null, clientMs: null });
  if (pauseKey !== pauseObservedAtRef.current.key) {
    pauseObservedAtRef.current = {
      key: pauseKey,
      clientMs: pauseKey ? Date.now() : null,
    };
  }

  useEffect(() => {
    if (!run || isTerminal) return undefined;
    const intervalId = setInterval(() => {
      setClientNowMs(Date.now());
    }, LIVE_CLOCK_TICK_INTERVAL_MS);
    return () => clearInterval(intervalId);
  }, [run, isTerminal]);

  const isControlledSelection = selectedTrialId !== undefined;
  const trialSelection = useLiveTrialSelection({
    trials,
    loading: isLoading,
    syncUrl: !isControlledSelection,
  });

  const activeTrial = useMemo(() => {
    if (isControlledSelection) {
      if (selectedTrialId) {
        const matched = trials.find(
          (trial) => trial.call_execution_id === selectedTrialId,
        );
        if (matched) return matched;
      }
      return trialSelection.autoFollowTrial;
    }
    return trialSelection.selectedTrial;
  }, [
    isControlledSelection,
    selectedTrialId,
    trials,
    trialSelection.autoFollowTrial,
    trialSelection.selectedTrial,
  ]);

  const activeTrialId = activeTrial?.call_execution_id ?? null;

  const handleSelectTrial = useCallback(
    (callExecutionId) => {
      if (!isControlledSelection) {
        trialSelection.selectTrial(callExecutionId);
      }
      if (onSelectTrial) {
        onSelectTrial(callExecutionId);
      }
    },
    [isControlledSelection, onSelectTrial, trialSelection],
  );

  const handleReturnToRunning = useCallback(() => {
    if (!isControlledSelection) {
      trialSelection.returnToRunning();
      return;
    }
    if (trialSelection.runningTrial && onSelectTrial) {
      onSelectTrial(trialSelection.runningTrial.call_execution_id);
    }
  }, [isControlledSelection, onSelectTrial, trialSelection]);

  const canReturnToRunning = isControlledSelection
    ? Boolean(
        trialSelection.runningTrial &&
          activeTrial &&
          activeTrial.state !== LIVE_TRIAL_STATE.RUNNING &&
          activeTrial.call_execution_id !==
            trialSelection.runningTrial.call_execution_id &&
          onSelectTrial,
      )
    : trialSelection.canReturnToRunning;

  const trialEvidence = useLiveTrialEvidence(executionId, activeTrialId, {
    enabled: Boolean(run && executionId && activeTrialId),
    pollFallback: Boolean(liveRun?.isPollingFallback),
  });

  const activeTrialState = activeTrial?.state ?? null;
  const activeTrialVerdict = activeTrial?.verdict ?? null;
  const previousTrialProgressRef = useRef({
    trialId: activeTrialId,
    state: activeTrialState,
    verdict: activeTrialVerdict,
  });
  const refetchTrialEvidence = trialEvidence.refetch;
  const isTrialEvidenceFinal = trialEvidence.isFinal;
  const hasPendingTrialEvals = useMemo(
    () =>
      trialEvidence.evals.some(
        (evalItem) => evalItem?.status === LIVE_EVAL_STATUS.PENDING,
      ),
    [trialEvidence.evals],
  );

  useEffect(() => {
    const previous = previousTrialProgressRef.current;
    previousTrialProgressRef.current = {
      trialId: activeTrialId,
      state: activeTrialState,
      verdict: activeTrialVerdict,
    };
    if (!activeTrialId || previous.trialId !== activeTrialId) {
      return;
    }
    const stateChanged = previous.state !== activeTrialState;
    const verdictChanged = previous.verdict !== activeTrialVerdict;
    if (!stateChanged && !verdictChanged) {
      return;
    }
    if (!isTrialEvidenceFinal || verdictChanged || hasPendingTrialEvals) {
      refetchTrialEvidence?.();
    }
  }, [
    activeTrialId,
    activeTrialState,
    activeTrialVerdict,
    hasPendingTrialEvals,
    isTrialEvidenceFinal,
    refetchTrialEvidence,
  ]);

  if (!run) {
    if (isLoading) {
      return <LiveRunLoadingShell onBack={onBack} />;
    }
    return null;
  }

  const effectiveClientNowMs = Math.max(
    clientNowMs,
    clockAnchorRef.current.clientMs ?? clientNowMs,
  );
  const estimatedServerNowMs = computeEstimatedServerNowMs({
    serverNow,
    anchorServerMs: clockAnchorRef.current.serverMs,
    anchorClientMs: clockAnchorRef.current.clientMs,
    clientNowMs: effectiveClientNowMs,
  });

  const elapsedSeconds = computeElapsedSeconds({
    startedAt: run.started_at,
    endedAt: run.ended_at,
    estimatedServerNowMs,
  });

  const stalledState = computeStalledState({
    status: run.status,
    lastEventAt: run.last_event_at,
    estimatedServerNowMs,
  });

  const pauseFallbackElapsedSeconds =
    pauseObservedAtRef.current.clientMs != null
      ? Math.max(
          0,
          Math.floor(
            (effectiveClientNowMs - pauseObservedAtRef.current.clientMs) / 1000,
          ),
        )
      : 0;

  const pauseRetrySeconds = computePauseCountdownSeconds({
    pause: run.pause,
    estimatedServerNowMs,
    fallbackElapsedSeconds: pauseFallbackElapsedSeconds,
  });

  const normalizedCounts = normalizeLiveCounts(run.counts);
  const resolvedStage = stageFor(run.agent);
  const StageComponent = resolvedStage.Component;
  const ParticipantsWrapper = resolvedStage.ParticipantsWrapper;
  const isActiveTrialLive =
    !isTerminal && activeTrial?.state === LIVE_TRIAL_STATE.RUNNING;
  const isEvidenceError = Boolean(trialEvidence.error);

  const stageElement = (
    <StageComponent
      run={run}
      trial={activeTrial}
      evidence={trialEvidence.evidence}
      isLive={isActiveTrialLive}
      isLoading={trialEvidence.isLoading}
      isFetching={trialEvidence.isFetching}
      isEvidenceError={isEvidenceError}
      onRetryEvidence={trialEvidence.refetch}
      serverNow={serverNow}
      isFallback={resolvedStage.isFallback}
      fallbackNote={resolvedStage.fallbackNote}
    />
  );

  const stageContent =
    resolvedStage.wrapWithParticipants && ParticipantsWrapper ? (
      <ParticipantsWrapper
        run={run}
        trial={activeTrial}
        evidence={trialEvidence.evidence}
        isLive={isActiveTrialLive}
        stageType={resolvedStage.stageType}
      >
        {stageElement}
      </ParticipantsWrapper>
    ) : (
      stageElement
    );

  const activeTrialAppearance = trialStatusAppearance(activeTrial);
  const displayedTurnCount = activeTrial
    ? Math.max(
        activeTrial.turn_count ?? 0,
        countTrialTurnsForRun(run, trialEvidence.turns),
      )
    : 0;

  const trialMetaParts = activeTrial
    ? [
        activeTrial.state === LIVE_TRIAL_STATE.QUEUED ||
        activeTrial.state === LIVE_TRIAL_STATE.NOT_STARTED
          ? LIVE_RUN_COPY.trialStateLabel[activeTrial.state]
          : LIVE_RUN_COPY.columns.turnsCount(displayedTurnCount),
        activeTrial.trial_index != null
          ? LIVE_RUN_COPY.columns.repeatLabel(activeTrial.trial_index)
          : null,
      ].filter(Boolean)
    : [];

  const leftColumnContent =
    scenarioListSlot !== undefined ? (
      resolveSlot(scenarioListSlot, {
        trials,
        selectedTrialId: activeTrialId,
        onSelectTrial: handleSelectTrial,
        onReturnToRunning: handleReturnToRunning,
        canReturnToRunning,
        runningTrial: trialSelection.runningTrial,
        run,
      })
    ) : (
      <LiveScenarioList
        trials={trials}
        totalCount={normalizedCounts.total}
        selectedTrialId={activeTrialId ?? ""}
        onSelectTrial={handleSelectTrial}
        onReturnToRunning={handleReturnToRunning}
        isPinned={
          isControlledSelection
            ? Boolean(selectedTrialId)
            : trialSelection.isPinned
        }
        isFollowing={isControlledSelection ? false : trialSelection.isFollowing}
        runningTrial={trialSelection.runningTrial}
        canReturnToRunning={canReturnToRunning}
        trialNotFoundNotice={trialSelection.trialNotFoundNotice}
        onDismissTrialNotFound={trialSelection.dismissTrialNotFoundNotice}
        loading={isLoading && trials.length === 0}
        sx={{ borderRight: 0 }}
      />
    );

  const rightColumnContent =
    rightPaneSlot !== undefined ? (
      resolveSlot(rightPaneSlot, {
        trial: activeTrial,
        evidence: trialEvidence.evidence,
        stageType: resolvedStage.stageType,
        isLoading: trialEvidence.isLoading,
        isFetching: trialEvidence.isFetching,
        isError: isEvidenceError,
        onRetry: trialEvidence.refetch,
      })
    ) : (
      <LiveRunRightPane
        trial={activeTrial}
        evidence={trialEvidence.evidence}
        stageType={resolvedStage.stageType}
        isLoading={trialEvidence.isLoading}
        isFetching={trialEvidence.isFetching}
        isError={isEvidenceError}
        onRetry={trialEvidence.refetch}
      />
    );

  return (
    <Box
      data-testid="live-run-view"
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
        bgcolor: "background.paper",
      }}
    >
      <LiveRunHeader
        run={run}
        envName={env?.name ?? ""}
        executionId={executionId}
        elapsedSeconds={elapsedSeconds}
        isStalled={stalledState.isStalled}
        isPaused={Boolean(run.pause) && !isTerminal}
        onBack={onBack}
        stopControlSlot={stopControlSlot}
        headerActionsSlot={headerActionsSlot}
        epochBarSlot={epochBarSlot}
      />

      <LiveRunBanners
        run={run}
        isStalled={stalledState.isStalled}
        stalledSeconds={stalledState.silenceSeconds}
        pauseRetrySeconds={pauseRetrySeconds}
        creditBanner={creditBanner}
        groupBarSlot={groupBarSlot}
        stopBannerSlot={stopBannerSlot}
      />

      <Box
        data-testid="live-run-columns"
        sx={{
          display: "flex",
          flex: 1,
          minHeight: 0,
          overflow: "hidden",
        }}
      >
        <Box
          data-testid="live-column-scenarios"
          sx={{
            width: 288,
            flexShrink: 0,
            borderRight: "1px solid",
            borderColor: "divider",
            display: "flex",
            flexDirection: "column",
            minHeight: 0,
            overflow: "hidden",
            bgcolor: "background.paper",
          }}
        >
          {leftColumnContent}
        </Box>

        <Box
          data-testid="live-column-stage"
          sx={{
            flex: 1,
            minWidth: 0,
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
            bgcolor: "background.paper",
          }}
        >
          {activeTrial ? (
            <>
              <Stack
                direction="row"
                alignItems="center"
                spacing={1.25}
                data-testid="live-stage-trial-header"
                sx={{
                  px: 2.5,
                  py: 1.5,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  flexShrink: 0,
                }}
              >
                <Box
                  aria-hidden="true"
                  sx={{
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    flexShrink: 0,
                    bgcolor: activeTrialAppearance.dotColor,
                  }}
                />
                <Box flex={1} minWidth={0}>
                  <Typography noWrap sx={{ typography: "s2", fontWeight: 600 }}>
                    {activeTrial.scenario_name}
                  </Typography>
                  {activeTrial.persona_label && (
                    <Typography
                      noWrap
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      {activeTrial.persona_label}
                    </Typography>
                  )}
                </Box>
                {trialMetaParts.length > 0 && (
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.tertiary",
                      flexShrink: 0,
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {trialMetaParts.join(" · ")}
                  </Typography>
                )}
              </Stack>

              <Box
                data-testid="live-stage-body"
                sx={{
                  flex: 1,
                  minHeight: 0,
                  display: "flex",
                  flexDirection: "column",
                  overflow: "hidden",
                }}
              >
                {stageContent}
              </Box>
            </>
          ) : (
            <Box sx={{ p: 3 }}>
              <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                {LIVE_RUN_COPY.columns.selectScenarioPrompt}
              </Typography>
            </Box>
          )}
        </Box>

        <Box
          data-testid="live-column-evals"
          sx={{
            width: 296,
            flexShrink: 0,
            borderLeft: "1px solid",
            borderColor: "divider",
            overflow: "auto",
            bgcolor: "background.paper",
          }}
        >
          {rightColumnContent}
        </Box>
      </Box>
    </Box>
  );
}

LiveRunView.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
  }),
  executionId: PropTypes.string,
  liveRun: PropTypes.shape({
    snapshot: PropTypes.object,
    run: PropTypes.object,
    trials: PropTypes.array,
    serverNow: PropTypes.string,
    isTerminal: PropTypes.bool,
    isLoading: PropTypes.bool,
    isPollingFallback: PropTypes.bool,
    error: PropTypes.any,
  }),
  onBack: PropTypes.func,
  creditBanner: PropTypes.node,
  scenarioListSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  selectedTrialId: PropTypes.string,
  onSelectTrial: PropTypes.func,
  stopControlSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  stopBannerSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  headerActionsSlot: PropTypes.node,
  groupBarSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  epochBarSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  rightPaneSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
};
