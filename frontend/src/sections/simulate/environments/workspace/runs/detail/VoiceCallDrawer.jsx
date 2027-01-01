import PropTypes from "prop-types";
import { useCallback, useMemo, useState } from "react";
import { Box, IconButton, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import {
  callTranscript,
  mapCallDetail,
  useCallExecutionV3Detail,
  useCallTraces,
  useHasWorkers,
  withScoringStatus,
} from "src/api/simulate-environments/runDetail";
import VoiceDetailDrawerV2 from "src/components/VoiceDetailDrawerV2";
import useVoiceAudioStore from "src/components/VoiceDetailDrawerV2/voiceAudioStore";
import { useTrialSandboxLogs } from "src/api/simulate-environments/sandboxLogs";
import { errorTurnsOf } from "src/sections/simulate/components/logs";
import AgentLogsPane from "./AgentLogsPane";
import CallTracesPanel from "./CallTracesPanel";
import AttemptSelect from "./AttemptSelect";
import CallWorkersPanel from "./CallWorkersPanel";
import TrialPicker from "./TrialPicker";
import CallHeadline from "./CallHeadline";
import GraderVerdictReview from "./calibration/GraderVerdictReview";
import { OutcomeReason } from "./chatDrawerCells";
import {
  LIVE_CALL_STATUSES,
  callRowOutcome,
  isCallNotStarted,
} from "./trace/traceTable.constants";
import {
  CALL_TRACES_COPY,
  CALL_WORKERS_COPY,
  ownsArrowKeys,
} from "./callTraces.constants";
import TrialChangesPanel from "./TrialChangesPanel";
import { TRIAL_CHANGES_COPY, hasSharedRecords } from "./trialChanges.constants";
import { TRIAL_UNDER_WAY } from "src/api/simulate-environments/runLifecycle";
import { openingTab } from "./participants/stepLink";

// The annotate / queue / dataset / tags actions need project + annotation
// context this embedded drawer doesn't wire; hide them rather than leave dead
// menu items (Download still works from the payload alone).
const HIDDEN_VOICE_ACTIONS = ["annotate", "queue", "dataset", "tags"];

// A minimal centred pane for the error state. Carries its own
// close (the outer drawer's only other escape is a backdrop click).
function StatePane({ children, onClose }) {
  return (
    <Stack
      sx={{
        width: "60vw",
        maxWidth: "100%",
        height: "100%",
        position: "relative",
      }}
      alignItems="center"
      justifyContent="center"
      spacing={1.5}
    >
      <IconButton
        aria-label="Close"
        size="small"
        onClick={onClose}
        sx={{ position: "absolute", top: 8, right: 8, color: "text.subtitle" }}
      >
        <Iconify icon="solar:close-linear" width={16} />
      </IconButton>
      {children}
    </Stack>
  );
}
StatePane.propTypes = { children: PropTypes.node, onClose: PropTypes.func };

// The voice branch reuses the REAL product voice drawer unchanged. It reads the
// same v3 `/simulate/v3/call-executions/{id}/` detail the chat branch does, so
// audio/transcript/evals and normalized function calls share one cache, then
// hands the payload straight to
// `VoiceDetailDrawerV2` — a content-only component that renders its own header,
// recording player and analytics. We only tag `module`/`origin` = "simulate"
// (the fields the panels branch on) and hide the annotation actions.
export default function VoiceCallDrawer({
  task,
  executionId = null,
  onClose,
  onPrev,
  onNext,
  hasPrev = false,
  hasNext = false,
  traceOpen = false,
  onTracePanelMountedChange,
  trials = null,
  onPickTrial,
  onOpenTrial,
  openingId = null,
  wide = false,
  runLive = false,
  runCompletedAt,
  reviewable = false,
}) {
  const { data, isPending, isError } = useCallExecutionV3Detail(
    task.id,
    !!task.id,
  );
  // A trial opened by id shows as loading until it replaces this call.
  const switching = Boolean(openingId) && openingId !== task.id;

  const notStartedLabel = isCallNotStarted(task)
    ? callRowOutcome(task).label
    : null;
  const voiceData = useMemo(
    () =>
      data
        ? {
            ...data,
            // The shared drawer reads stored `eval_metrics`; give each unscored
            // eval its status so it shows pending, failed or timed out.
            eval_metrics: withScoringStatus(
              data.eval_metrics,
              data.evaluations,
            ),
            transcript: callTranscript(data),
            // TODO: the Status chip is hidden, so this now only feeds lifecycle readers
            // (loading state, compare-baseline gate, Imagine trace status); remove it in a follow-up.
            ...(notStartedLabel && { status: notStartedLabel }),
            ended_reason:
              task.status === "error" && task.outcomeReason
                ? task.outcomeReason
                : data.ended_reason,
            module: "simulate",
            origin: "simulate",
          }
        : null,
    [data, notStartedLabel, task.status, task.outcomeReason],
  );

  const callTraces = useCallTraces(executionId, task.id);
  const hasWorkers = useHasWorkers(task.id, task.status);
  // Held here because the panel unmounts while the next call's detail loads.
  const [chosenTab, setChosenTab] = useState(openingTab);
  const seekTo = useVoiceAudioStore((state) => state.seekTo);
  const [openStep, setOpenStep] = useState(null);
  const [logFocus, setLogFocus] = useState(null);
  // Forgotten on another call, so stepping to it and back does not reopen the trace.
  const [traceCallId, setTraceCallId] = useState(task.id);
  // An earlier attempt's id, or null for the call itself; forgotten on another call.
  const [chosenAttempt, setAttempt] = useState(null);
  if (traceCallId !== task.id) {
    setTraceCallId(task.id);
    setOpenStep(null);
    setAttempt(null);
    setLogFocus(null);
  }
  const isTrialLive =
    LIVE_CALL_STATUSES.has(task.executionStatus) ||
    TRIAL_UNDER_WAY.has(task.status);
  const trialFailed = task.status === "error" || task.status === "failed";
  const isLogsTab = chosenTab === "logs";
  const trialLogQuery = useTrialSandboxLogs(task?.id, {
    enabled: Boolean(task?.id && (isLogsTab || trialFailed)),
    live: Boolean(isTrialLive && isLogsTab),
  });
  const trialLog = trialLogQuery?.log ?? trialLogQuery?.data ?? null;
  const trialLogLoading = Boolean(trialLogQuery?.isLoading);
  const trialLogError = trialLogQuery?.error ?? null;
  const downloadTrialLog = trialLogQuery?.download;
  const loadMoreTrialLog = trialLogQuery?.hasMore
    ? trialLogQuery.loadMore
    : undefined;
  const trialLogLoadingMore = Boolean(trialLogQuery?.loadingMore);
  const errorTurns = useMemo(
    () => (trialLog ? errorTurnsOf(trialLog) : {}),
    [trialLog],
  );
  const showLogsTab = Boolean(task?.id);
  const openLogLine = useCallback((lineId) => {
    setLogFocus(lineId || null);
    setChosenTab("logs");
  }, []);
  // Only an attempt of the call shown: a choice made on the previous call is never read against this one's detail.
  const chosen =
    traceCallId === task.id
      ? data?.earlier_attempts?.find((one) => one.attempt === chosenAttempt)
      : undefined;
  const attempt = chosen ? chosenAttempt : null;
  // Stays on Participants while the next call's record is unread; a call known to have none has no tab.
  // An earlier attempt's record is read on its own, whatever the latest attempt kept.
  const showWorkers =
    hasWorkers ||
    (hasWorkers === undefined && chosenTab === "workers") ||
    Boolean(attempt);
  const trialState = chosen ? chosen.trial_state : data?.trial_state ?? null;
  // The graders of a finished run's call a person can give a verdict on, as in the chat drawer.
  const gradersToReview = useMemo(
    () =>
      reviewable && data
        ? (mapCallDetail(data)?.evalResults ?? [])
            .filter((result) => result.id)
            .map((result) => ({
              id: String(result.id),
              name: result.name,
              passed: result.passed ?? null,
            }))
        : [],
    [reviewable, data],
  );
  const leftPanelTabs = useMemo(() => {
    // Participants and World state are kept per attempt: each says which attempt it shows.
    const attemptSelect = data?.earlier_attempts?.length ? (
      <Box sx={{ px: 2, pt: 1 }}>
        <AttemptSelect
          attemptNumber={data?.attempt_number}
          earlierAttempts={data?.earlier_attempts}
          value={attempt}
          onChange={setAttempt}
        />
      </Box>
    ) : null;
    return [
      {
        label: CALL_TRACES_COPY.tab,
        value: "traces",
        icon: "solar:chart-square-linear",
        content: (
          <CallTracesPanel
            key={task.id}
            traces={callTraces.traces}
            projectId={callTraces.projectId}
            testExecutionId={executionId}
            callExecutionId={task.id}
            isCallLive={!attempt && (isTrialLive || runLive)}
            runCompletedAt={attempt ? undefined : runCompletedAt}
            isError={callTraces.isError}
            isLoading={callTraces.isLoading}
            isFetching={callTraces.isFetching}
            onRetry={callTraces.refetch}
            onPoll={callTraces.pollRefetch}
            onMountedChange={onTracePanelMountedChange}
            openTrace={openStep}
          />
        ),
      },
      ...(showLogsTab
        ? [
            {
              label: "Agent logs",
              value: "logs",
              icon: "solar:document-text-linear",
              content: (
                <AgentLogsPane
                  trialLog={trialLog}
                  focusLineId={logFocus}
                  padded={false}
                  loading={trialLogLoading}
                  error={trialLogError}
                  onRetry={trialLogQuery?.refetch}
                  retrying={Boolean(trialLogQuery?.isFetching)}
                  onDownload={trialLog ? downloadTrialLog : undefined}
                  onLoadMore={loadMoreTrialLog}
                  loadingMore={trialLogLoadingMore}
                />
              ),
            },
          ]
        : []),
      ...(showWorkers
        ? [
            {
              label: CALL_WORKERS_COPY.tab,
              value: "workers",
              icon: "solar:users-group-two-rounded-linear",
              keepMounted: true,
              content: (
                <Box {...ownsArrowKeys} sx={{ outline: "none" }}>
                  {attemptSelect}
                  <CallWorkersPanel
                    key={`${task.id}:${attempt ?? "latest"}`}
                    attempt={attempt}
                    callExecutionId={task.id}
                    testExecutionId={executionId}
                    scenarioKey={task.sourceScenarioKey ?? null}
                    onOpenTrial={onOpenTrial}
                    callStatus={task.status}
                    callerName={task.persona}
                    // The call detail serves the recording's start as `start_time`.
                    callStartedAt={data?.start_time ?? null}
                    onShowInTranscript={({ at }) => {
                      if (at != null) seekTo(at);
                      setChosenTab("transcript");
                    }}
                    traceIds={callTraces.traces.map((trace) => trace.traceId)}
                    onOpenTrace={(traceId, spanId) => {
                      setOpenStep({ traceId, spanId });
                      setChosenTab("traces");
                    }}
                  />
                </Box>
              ),
            },
          ]
        : []),
      ...(gradersToReview.length && !attempt
        ? [
            {
              label: "Verdicts",
              value: "verdicts",
              icon: "solar:check-circle-linear",
              content: (
                <Box {...ownsArrowKeys} sx={{ outline: "none" }}>
                  <GraderVerdictReview
                    executionId={executionId}
                    callId={task.id}
                    reviewable
                    evals={gradersToReview}
                  />
                </Box>
              ),
            },
          ]
        : []),
      // The World state view shows when the call detail says actors are on; with them off, only a call's shared
      // records show there.
      ...(data?.actors_enabled === true || hasSharedRecords(trialState)
        ? [
            {
              label: TRIAL_CHANGES_COPY.tab,
              value: "world_changes",
              icon: "solar:global-linear",
              content: (
                <>
                  {attemptSelect}
                  <TrialChangesPanel
                    trialState={trialState}
                    underWay={!attempt && TRIAL_UNDER_WAY.has(task.status)}
                    sharedOnly={data?.actors_enabled !== true}
                  />
                </>
              ),
            },
          ]
        : []),
    ];
  }, [
    task.id,
    task.status,
    task.persona,
    task.sourceScenarioKey,
    onOpenTrial,
    seekTo,
    showWorkers,
    data,
    attempt,
    gradersToReview,
    trialState,
    callTraces.projectId,
    callTraces.isError,
    callTraces.isLoading,
    callTraces.isFetching,
    callTraces.refetch,
    callTraces.pollRefetch,
    callTraces.traces,
    executionId,
    isTrialLive,
    runLive,
    runCompletedAt,
    onTracePanelMountedChange,
    openStep,
    showLogsTab,
    trialLog,
    logFocus,
    trialLogLoading,
    trialLogError,
    downloadTrialLog,
    loadMoreTrialLog,
    trialLogLoadingMore,
  ]);

  const headlineTask = useMemo(
    () => ({
      ...task,
      backgroundNoise: task.backgroundNoise ?? data?.background_noise ?? null,
      backgroundNoiseLabel:
        task.backgroundNoiseLabel ?? data?.background_noise_label ?? null,
      backgroundNoiseOn:
        task.backgroundNoiseOn ?? data?.background_noise_on ?? null,
    }),
    [task, data],
  );

  if (isError) {
    return (
      <StatePane onClose={onClose}>
        <Iconify
          icon="solar:danger-triangle-linear"
          width={20}
          sx={{ color: "text.subtitle" }}
        />
        <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
          Couldn&rsquo;t load this call.
        </Typography>
      </StatePane>
    );
  }

  const processingSkipReason =
    data?.processing_skipped &&
    data.processing_skip_reason &&
    data.processing_skip_reason !== task.outcomeReason
      ? data.processing_skip_reason
      : null;

  return (
    <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
      {task.outcomeReason || processingSkipReason ? (
        // The paper sizes to the drawer's own (draggable) width: the banner wraps to it, never sets it.
        <Box sx={{ pt: 1.5, contain: "inline-size" }}>
          <OutcomeReason reason={task.outcomeReason} />
          <OutcomeReason reason={processingSkipReason} />
        </Box>
      ) : null}
      <Box sx={{ flex: 1, minHeight: 0, display: "flex" }}>
        <VoiceDetailDrawerV2
          // Before the detail lands, the drawer draws its own skeleton under this call's header.
          data={voiceData ?? { id: task.id }}
          onClose={onClose}
          wide={wide}
          headerLeading={
            <>
              <TrialPicker
                trials={trials}
                currentId={switching ? openingId : task.id}
                onPick={onPickTrial}
              />
              <CallHeadline task={headlineTask} />
            </>
          }
          scenarioId={data?.scenario_id}
          isLoading={isPending || switching}
          hiddenActionIds={HIDDEN_VOICE_ACTIONS}
          // The headline shows the outcome; the stored status is only the lifecycle.
          hideStatusChip
          // Checklist and Graph have no data behind them on an environment run yet.
          hidePathTabs
          // Fix with Falcon isn't wired into the environment flow yet.
          showFixWithFalcon={false}
          // Annotation isn't either: no Annotations tab, so no "Add Label" to a
          // dead end.
          hideAnnotationTab
          leftPanelTabs={leftPanelTabs}
          leftPanelTab={chosenTab}
          onLeftPanelTabChange={(value) => {
            setOpenStep(null);
            setChosenTab(value);
          }}
          errorTurns={errorTurns}
          onOpenLogLine={openLogLine}
          // The product header defaults both arrows to enabled, so always pass
          // real values.
          onPrev={onPrev}
          onNext={onNext}
          hasPrev={hasPrev && !traceOpen}
          hasNext={hasNext && !traceOpen}
        />
      </Box>
    </Box>
  );
}
VoiceCallDrawer.propTypes = {
  // Trials of this call's scenario, for the picker in the header.
  trials: PropTypes.arrayOf(PropTypes.object),
  onPickTrial: PropTypes.func,
  openingId: PropTypes.string,
  onOpenTrial: PropTypes.func,
  // A multi-agent call opens wider, with more room on the left.
  wide: PropTypes.bool,
  task: PropTypes.shape({
    id: PropTypes.string,
    status: PropTypes.string,
    executionStatus: PropTypes.string,
    outcomeReason: PropTypes.string,
    persona: PropTypes.string,
    sourceScenarioKey: PropTypes.string,
    backgroundNoise: PropTypes.string,
    backgroundNoiseLabel: PropTypes.string,
    backgroundNoiseOn: PropTypes.bool,
  }).isRequired,
  executionId: PropTypes.string,
  onClose: PropTypes.func,
  onPrev: PropTypes.func,
  onNext: PropTypes.func,
  hasPrev: PropTypes.bool,
  hasNext: PropTypes.bool,
  traceOpen: PropTypes.bool,
  onTracePanelMountedChange: PropTypes.func,
  runLive: PropTypes.bool,
  runCompletedAt: PropTypes.string,
  // A finished run: the Verdicts tab lets you set your own verdict per grader.
  reviewable: PropTypes.bool,
};
