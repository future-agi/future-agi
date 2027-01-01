import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Box,
  Chip,
  Stack,
  Typography,
  IconButton,
  Tooltip,
  Tab,
} from "@mui/material";

import Iconify from "src/components/iconify";
import EvalsTabView from "src/components/traceDetail/EvalsTabView";
import EvalRequirementBadge from "src/components/traceDetail/EvalRequirementBadge";
import { CustomTabs } from "src/components/tabs/tabs";
import { ShareDialog } from "src/components/share-dialog";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import {
  useCallDetail,
  useCallTraces,
  useHasWorkers,
} from "src/api/simulate-environments/runDetail";
import { useTrialSandboxLogs } from "src/api/simulate-environments/sandboxLogs";
import {
  LogExcerpt,
  errorTurnsOf,
  firstErrorOf,
} from "src/sections/simulate/components/logs";
import { takesArrowStep } from "src/utils/arrowStep";

import { SCORING_STATUS } from "../runs.constants";
import {
  LIVE_CALL_STATUSES,
  REQUIRED_EVAL_COPY,
  callRowOutcome,
  isCallNotStarted,
} from "./trace/traceTable.constants";
import AgentLogsPane from "./AgentLogsPane";
import ChatTranscriptPane from "./ChatTranscriptPane";
import VisualReplayPane from "./VisualReplayPane";
import TrialPicker from "./TrialPicker";
import CallHeadline from "./CallHeadline";
import CallTracesPanel from "./CallTracesPanel";
import AttemptSelect from "./AttemptSelect";
import { ATTEMPT_COPY } from "./attempts.constants";
import CallWorkersPanel from "./CallWorkersPanel";
import {
  CALL_TRACES_COPY,
  CALL_WORKERS_COPY,
  ownsArrowKeys,
} from "./callTraces.constants";
import TrialChangesPanel, { TrialChangesSkeleton } from "./TrialChangesPanel";
import { SideNote } from "./SimulatorNote";
import { sideNoteOf } from "./sideNotes";
import { TRIAL_CHANGES_COPY, hasSharedRecords } from "./trialChanges.constants";
import { TRIAL_UNDER_WAY } from "src/api/simulate-environments/runLifecycle";
import { Meta, Cell, Attr, OutcomeReason } from "./chatDrawerCells";
import { TranscriptSkeleton } from "../compare/CompareColumnSkeleton";
import { openingTab } from "./participants/stepLink";
import GraderVerdictReview from "./calibration/GraderVerdictReview";

const num = (n) => (n == null ? "-" : Number(n).toLocaleString());
const secs = (ms) => (ms == null ? "-" : `${(ms / 1000).toFixed(1)}s`);
const VIEWER_SHARE_LOCK = "You don't have permission to share calls.";

// This eval was removed from the environment after it graded this call.
// The verdict stands as it was stored — it is marked, never hidden and
// never restated — everywhere a call's verdicts render, so the banner and
// the Evals tab row share this exact chip.
function RemovedChip() {
  return (
    <Chip data-testid="removed-eval-marker" size="small" label="Removed" />
  );
}

// The chat / non-voice call drawer — a lean port of the designer's two-pane
// CallDrawer over REAL call-detail data. The left pane is the transcript (with
// tool calls inline); the right pane is the measurement — meta chips, the
// failed-eval banner and the Analytics / Evals / Messages / Attributes tabs.
// Checklist and Graph are left out until they have a real feed.
// Prev/next call, the same controls and ↑/↓ keys as the voice drawer header.
export function NavArrow({ icon, label, onClick, disabled }) {
  return (
    <Tooltip arrow title={label}>
      <span>
        <IconButton
          size="small"
          aria-label={label}
          onClick={onClick}
          disabled={disabled}
          sx={{ p: 0.25 }}
        >
          <Iconify icon={icon} width={14} />
        </IconButton>
      </span>
    </Tooltip>
  );
}
NavArrow.propTypes = {
  icon: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  disabled: PropTypes.bool,
};

export default function ChatCallDrawer({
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
  const { canEdit } = useSimulationAccess();
  const [shareOpen, setShareOpen] = useState(false);
  const rootRef = useRef(null);
  useEffect(() => {
    if (shareOpen || traceOpen) return undefined;
    const onKeyDown = (e) => {
      if (!takesArrowStep(e, rootRef.current)) return;
      if (e.key === "ArrowDown" && hasNext) {
        e.preventDefault();
        onNext?.();
      } else if (e.key === "ArrowUp" && hasPrev) {
        e.preventDefault();
        onPrev?.();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [hasNext, hasPrev, onNext, onPrev, shareOpen, traceOpen]);
  const [side, setSide] = useState("analytics");
  const [chosenArtifact, setChosenArtifact] = useState(openingTab);
  const [userPickedArtifact, setUserPickedArtifact] = useState(false);
  const [focusTurn, setFocusTurn] = useState(null);
  // Held here, not in the transcript, so a visit to another tab keeps it.
  const [transcriptQuery, setTranscriptQuery] = useState("");
  const [openStep, setOpenStep] = useState(null);
  const [logFocus, setLogFocus] = useState(null);
  // Forgotten on another call, as in the voice drawer.
  const [traceCallId, setTraceCallId] = useState(task.id);
  // An earlier attempt's id, or null for the call itself; forgotten on another call.
  const [chosenAttempt, setAttempt] = useState(null);
  if (traceCallId !== task.id) {
    setTraceCallId(task.id);
    setOpenStep(null);
    setAttempt(null);
    setFocusTurn(null);
    setUserPickedArtifact(false);
    setLogFocus(null);
  }
  const isTrialLive =
    LIVE_CALL_STATUSES.has(task.executionStatus) ||
    TRIAL_UNDER_WAY.has(task.status);
  const infraFailed = task.status === "error";
  const trialFailed = task.status === "error" || task.status === "failed";
  const isLogsTab = chosenArtifact === "logs";
  const trialLogQuery = useTrialSandboxLogs(task?.id, {
    enabled: Boolean(task?.id && (isLogsTab || trialFailed)),
    live: Boolean(isTrialLive && isLogsTab),
  });
  const trialLog = trialLogQuery?.log ?? trialLogQuery?.data ?? null;
  const errorTurns = useMemo(
    () => (trialLog ? errorTurnsOf(trialLog) : {}),
    [trialLog],
  );
  const showLogsTab = Boolean(task?.id);
  const openLogLine = (lineId) => {
    setLogFocus(lineId || null);
    setUserPickedArtifact(true);
    setChosenArtifact("logs");
  };
  const { callDetail, isLoading, error: detailError } = useCallDetail(task.id);
  // A trial opened by id shows as loading until it replaces this call.
  const switching = Boolean(openingId) && openingId !== task.id;
  // Only an attempt of the call shown: a choice made on the previous call is never read against this one's detail.
  const chosen =
    traceCallId === task.id
      ? callDetail?.earlierAttempts?.find(
          (one) => one.attempt === chosenAttempt,
        )
      : undefined;
  const attempt = chosen ? chosenAttempt : null;
  const openTrace = (traceId, spanId) => {
    setOpenStep({ traceId, spanId });
    setUserPickedArtifact(true);
    setChosenArtifact("traces");
  };
  const hasWorkers = useHasWorkers(task.id, task.status);
  const visualEvidence = chosen
    ? chosen.visualEvidence ?? chosen.visual_evidence ?? null
    : callDetail?.visualEvidence ?? null;
  const hasVisualReplay = Boolean(visualEvidence);
  const provider =
    callDetail && "provider" in callDetail
      ? callDetail.providerLabel || callDetail.provider
      : task.provider;
  // Auto-open Replay & Actions on browser/desktop trials unless the user picked another tab.
  // When moving to a call without visual evidence, coerce back to transcript so Tabs stays valid.
  const effectiveChosen =
    !userPickedArtifact && hasVisualReplay
      ? "visual_replay"
      : chosenArtifact === "visual_replay" && !hasVisualReplay
        ? "transcript"
        : chosenArtifact;
  // Stays on Participants while the next call's record is unread; a call known to have none falls back, unless an
  // earlier attempt is chosen, whose record is read on its own.
  const artifact =
    effectiveChosen === "workers" && hasWorkers === false && !attempt
      ? "transcript"
      : effectiveChosen;
  // An earlier attempt's record is read on its own, whatever the latest attempt kept.
  const showWorkers = hasWorkers || artifact === "workers" || Boolean(attempt);
  const callTraces = useCallTraces(executionId, task.id);
  const traceIds = useMemo(
    () => callTraces.traces.map((trace) => trace.traceId),
    [callTraces.traces],
  );
  const showVisualReplay = hasVisualReplay && artifact === "visual_replay";
  const showTraces = artifact === "traces";
  const showChanges = artifact === "world_changes";
  const showLogs = artifact === "logs";
  const trialState = chosen
    ? chosen.trial_state
    : callDetail?.trial_state ?? null;
  const actorsOn = callDetail?.actorsEnabled === true;

  // The header and chips paint from the already-loaded row immediately, then
  // hydrate from the call detail once it resolves.
  const turns = callDetail?.turns || [];
  const stats = callDetail?.stats || {};
  // Sub-goal checks are the scenario's, not evals: the tab leaves them out
  // whichever source the row paints from.
  const evalResults = (
    callDetail?.evalResults ??
    task.evalResults ??
    []
  ).filter((r) => r.kind !== "sub_goal");
  const failed = evalResults.filter((r) => r.passed === false);
  // The list row's cells carry only a status; the drawer's error and skipped
  // states read flags, so set them from it.
  const drawerEvals = evalResults.map((result) => ({
    ...result,
    error:
      result.error === true ||
      result.status === SCORING_STATUS.FAILED ||
      result.status === SCORING_STATUS.ERROR,
    skipped:
      result.skipped === true || result.status === SCORING_STATUS.SKIPPED,
    eval_name: result.name,
    score: result.score == null ? null : Math.round(result.score * 100),
    score_label:
      result.output_type === "Pass/Fail" && result.passed != null
        ? result.passed
          ? "Passed"
          : "Failed"
        : undefined,
    explanation: result.reason,
  }));
  const durationMs =
    callDetail?.durationS != null
      ? callDetail.durationS * 1000
      : task.durationMs;
  const rawTurnCount = stats.turnCount ?? task.turns;
  const turnCount =
    rawTurnCount > 0
      ? rawTurnCount
      : rawTurnCount === 0 && turns.length > 0
        ? turns.length
        : null;
  const tokens = callDetail?.tokens ?? task.tokens;
  const talkRatio =
    stats.aiPct != null && stats.userPct != null
      ? `${stats.aiPct}/${stats.userPct}`
      : "-";

  const isScreenSurface =
    visualEvidence?.works_by === "screen" ||
    visualEvidence?.surface === "desktop";
  const surfaceTypeLabel = isScreenSurface
    ? "Desktop (Screen)"
    : "Browser (Page)";
  const cuaSteps = Array.isArray(visualEvidence?.steps)
    ? visualEvidence.steps
    : [];
  const cuaActionCount = visualEvidence?.step_count ?? cuaSteps.length;
  const cuaGuards = visualEvidence?.cua_guards || {};
  const cuaBlockedAttempts = Math.max(
    (cuaGuards.cdp_blocked_count || 0) +
      (cuaGuards.egress_blocked_count || 0) +
      (cuaGuards.write_blocked_count || 0) +
      (cuaGuards.ssrf_blocked_count || 0),
    Array.isArray(cuaGuards.blocked_actions)
      ? cuaGuards.blocked_actions.length
      : 0,
  );
  const cuaSublayers = (() => {
    const explicit = Array.isArray(visualEvidence?.cua_sublayers)
      ? visualEvidence.cua_sublayers
      : Array.isArray(cuaGuards.cua_sublayers)
        ? cuaGuards.cua_sublayers
        : [];
    if (explicit.length > 0) return explicit.map(String).filter(Boolean);
    if (Array.isArray(cuaGuards.blocked_actions)) {
      return [
        ...new Set(
          cuaGuards.blocked_actions
            .map((entry) => entry?.rule)
            .filter(Boolean)
            .map(String),
        ),
      ];
    }
    return [];
  })();
  const cuaGuardViolated = cuaGuards.passed_guards === false;
  const cuaGuardEnforced = !cuaGuardViolated && cuaBlockedAttempts > 0;
  const cuaGuardStatus = cuaGuardViolated
    ? "Violated"
    : cuaGuardEnforced
      ? `Enforced (${cuaBlockedAttempts} blocked)`
      : "Clean";
  const cuaGuardColor = cuaGuardViolated
    ? "status.danger.fg"
    : cuaGuardEnforced
      ? "info.main"
      : "status.success.fg";
  const cuaViewport = visualEvidence?.viewport || { width: 1280, height: 800 };
  const cuaViewportLabel = `${cuaViewport.width ?? 1280} × ${cuaViewport.height ?? 800}`;
  const cuaScreenshotCount = Array.isArray(visualEvidence?.screenshots)
    ? visualEvidence.screenshots.length
    : 0;

  return (
    <Stack ref={rootRef} sx={{ height: "100%" }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 2,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <TrialPicker
          trials={trials}
          currentId={switching ? openingId : task.id}
          onPick={onPickTrial}
        />
        <CallHeadline task={task} />
        <Typography
          noWrap
          sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
        >
          {hasVisualReplay ? "Trial ID : " : "Conversation ID : "}
          <Box component="span" sx={{ color: "text.primary" }}>
            {task.id}
          </Box>
        </Typography>
        <Tooltip
          arrow
          title={hasVisualReplay ? "Copy trial id" : "Copy conversation id"}
        >
          <IconButton
            size="small"
            aria-label={
              hasVisualReplay ? "Copy trial id" : "Copy conversation id"
            }
            onClick={() => navigator.clipboard?.writeText(task.id)}
          >
            <Iconify
              icon="solar:copy-linear"
              width={13}
              sx={{ color: "text.subtitle" }}
            />
          </IconButton>
        </Tooltip>
        <Stack direction="row" spacing={0.5}>
          <NavArrow
            icon="solar:alt-arrow-up-linear"
            label="Previous conversation (↑)"
            onClick={onPrev}
            disabled={!hasPrev}
          />
          <NavArrow
            icon="solar:alt-arrow-down-linear"
            label="Next conversation (↓)"
            onClick={onNext}
            disabled={!hasNext}
          />
        </Stack>
        <AttemptSelect
          attemptNumber={callDetail?.attemptNumber}
          earlierAttempts={callDetail?.earlierAttempts}
          value={attempt}
          onChange={setAttempt}
        />
        <Box flex={1} />
        {canEdit ? (
          <Tooltip arrow title="Share call">
            <IconButton
              size="small"
              aria-label="Share call"
              onClick={() => setShareOpen(true)}
            >
              <Iconify
                icon="basil:share-outline"
                width={14}
                sx={{ color: "text.subtitle" }}
              />
            </IconButton>
          </Tooltip>
        ) : (
          <ViewerLock locked title={VIEWER_SHARE_LOCK}>
            <IconButton size="small" aria-label="Share call" disabled>
              <Iconify
                icon="basil:share-outline"
                width={14}
                sx={{ color: "text.disabled" }}
              />
            </IconButton>
          </ViewerLock>
        )}
        <IconButton size="small" onClick={onClose} aria-label="Close">
          <Iconify
            icon="solar:close-linear"
            width={14}
            sx={{ color: "text.subtitle" }}
          />
        </IconButton>
      </Stack>

      <Stack
        direction={{ xs: "column", md: "row" }}
        sx={{ flex: 1, minHeight: 0 }}
      >
        {/* left: the artifact */}
        <Stack
          sx={{
            // About 62% of a wide multi-agent drawer goes to the artifact.
            flex: wide ? 1.63 : 1.15,
            minWidth: 0,
            borderRight: { md: "1px solid" },
            borderColor: { md: "divider" },
          }}
        >
          <CustomTabs
            value={showVisualReplay ? "visual_replay" : artifact}
            onChange={(_, value) => {
              setOpenStep(null);
              setUserPickedArtifact(true);
              setChosenArtifact(value);
            }}
            sx={{
              boxShadow: "none",
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            {hasVisualReplay ? (
              <Tab value="visual_replay" label="Replay & Actions" />
            ) : null}
            <Tab value="transcript" label="Transcript" />
            <Tab value="traces" label={CALL_TRACES_COPY.tab} />
            {showLogsTab && <Tab value="logs" label="Agent logs" />}
            {showWorkers ? (
              <Tab value="workers" label={CALL_WORKERS_COPY.tab} />
            ) : null}
            {(actorsOn ||
              hasSharedRecords(trialState) ||
              // Kept while the next call loads, as the panel under it is.
              (showChanges && (isLoading || switching))) && (
              <Tab value="world_changes" label={TRIAL_CHANGES_COPY.tab} />
            )}
          </CustomTabs>

          <Box
            {...ownsArrowKeys}
            sx={{ flex: 1, minHeight: 0, overflow: "auto", outline: "none" }}
          >
            {infraFailed && trialLog && !showLogs && (
              <Box sx={{ p: 2, pb: 0 }}>
                <LogExcerpt
                  log={trialLog}
                  onViewAll={() =>
                    openLogLine(
                      firstErrorOf(trialLog)?.line?.id ||
                        Object.values(errorTurns)[0],
                    )
                  }
                />
              </Box>
            )}
            {/* Hidden, not unmounted, on another tab, so its picked step survives a visit to Traces. */}
            {showWorkers ? (
              <Box sx={{ display: artifact === "workers" ? "block" : "none" }}>
                <CallWorkersPanel
                  key={`${task.id}:${attempt ?? "latest"}`}
                  callExecutionId={task.id}
                  testExecutionId={executionId}
                  scenarioKey={task.sourceScenarioKey ?? null}
                  onOpenTrial={onOpenTrial}
                  callStatus={task.status}
                  onOpenTrace={openTrace}
                  traceIds={traceIds}
                  attempt={attempt}
                  callerName={callDetail?.persona || task.persona}
                  onShowInTranscript={({ turn }) => {
                    setFocusTurn({ turn });
                    setUserPickedArtifact(true);
                    setChosenArtifact("transcript");
                  }}
                />
              </Box>
            ) : null}
            {attempt && (artifact === "transcript" || artifact === "traces") ? (
              // The server keeps these for the latest attempt only.
              <Typography
                data-testid="attempt-latest-only"
                sx={{ typography: "s3", color: "text.subtitle", px: 2, pt: 1 }}
              >
                {ATTEMPT_COPY.latestOnly}
              </Typography>
            ) : null}
            {artifact === "workers" ? null : showVisualReplay ? (
              <VisualReplayPane
                key={`${task.id}:${attempt ?? "latest"}`}
                visualEvidence={visualEvidence}
                turns={turns}
              />
            ) : showLogs ? (
              <AgentLogsPane
                trialLog={trialLog}
                focusLineId={logFocus}
                loading={Boolean(trialLogQuery?.isLoading)}
                error={trialLogQuery?.error ?? null}
                onRetry={trialLogQuery?.refetch}
                retrying={Boolean(trialLogQuery?.isFetching)}
                onDownload={trialLog ? trialLogQuery?.download : undefined}
                onLoadMore={
                  trialLogQuery?.hasMore ? trialLogQuery.loadMore : undefined
                }
                loadingMore={Boolean(trialLogQuery?.loadingMore)}
              />
            ) : showChanges && (isLoading || switching) ? (
              // Loading, not "not recorded".
              <TrialChangesSkeleton />
            ) : showChanges && detailError && !callDetail ? (
              // The call's detail could not be read: said so, never "not recorded", which is a claim about the trial.
              <Typography
                role="alert"
                sx={{ typography: "s2", color: "error.main", p: 2 }}
              >
                {TRIAL_CHANGES_COPY.loadFailed}
              </Typography>
            ) : showChanges ? (
              <TrialChangesPanel
                trialState={trialState}
                underWay={!attempt && TRIAL_UNDER_WAY.has(task.status)}
                sharedOnly={!actorsOn}
              />
            ) : showTraces ? (
              <Box
                sx={{
                  px: 1.5,
                  py: 1,
                  display: "flex",
                  flexDirection: "column",
                  minHeight: "100%",
                }}
              >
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
              </Box>
            ) : null}
            {artifact === "workers" ||
            showVisualReplay ||
            showLogs ||
            showChanges ||
            showTraces ? null : (isLoading && turns.length === 0) ||
              switching ? (
              <TranscriptSkeleton />
            ) : (
              <ChatTranscriptPane
                turns={turns}
                customerName={callDetail?.persona}
                participants={callDetail?.participants || []}
                hasCustomer={callDetail?.hasCustomer}
                focusTurn={focusTurn}
                notice={callDetail?.processingSkipReason}
                errorTurns={errorTurns}
                onOpenLogLine={openLogLine}
                query={transcriptQuery}
                onQueryChange={setTranscriptQuery}
              />
            )}
          </Box>
        </Stack>

        {/* right: the measurement */}
        <Stack sx={{ flex: 1, minWidth: 0 }}>
          <Box sx={{ px: 2, pt: 1.75, pb: 1.25 }}>
            <Stack direction="row" flexWrap="wrap" gap={0.75}>
              <Meta
                label="Type"
                value={hasVisualReplay ? surfaceTypeLabel : "Chat"}
              />
              <Meta label="Status" value={callRowOutcome(task).label} />
              {task.requiredEvalsFailed?.length > 0 && (
                <Meta
                  label={REQUIRED_EVAL_COPY.label}
                  value={task.requiredEvalsFailed.join(", ")}
                />
              )}
              <Meta label="Duration" value={secs(durationMs)} />
              {hasVisualReplay ? (
                <Meta label="Actions" value={num(cuaActionCount)} />
              ) : (
                <Meta label="Turns" value={turnCount ?? "-"} />
              )}
              <Meta label="Provider" value={provider || "-"} />
            </Stack>
          </Box>

          {sideNoteOf(task) ? (
            <Box sx={{ mx: 2, mb: 1.5 }}>
              <SideNote note={sideNoteOf(task)} reason={task.outcomeReason} />
            </Box>
          ) : task.status === "error" &&
            task.outcomeReason &&
            !isCallNotStarted(task) ? (
            <Stack
              role="alert"
              direction="row"
              spacing={1.25}
              alignItems="flex-start"
              sx={{
                mx: 2,
                mb: 1.5,
                p: 1.5,
                borderRadius: "8px",
                bgcolor: "status.danger.bg",
              }}
            >
              <Iconify
                icon="solar:close-circle-bold"
                width={14}
                sx={{ color: "status.danger.solid", flexShrink: 0, mt: "1px" }}
              />
              <Typography sx={{ typography: "s2", minWidth: 0 }}>
                {task.outcomeReason}
              </Typography>
            </Stack>
          ) : (
            <OutcomeReason reason={task.outcomeReason} />
          )}
          {/* The scenario's own verdict stands; only the platform's evals and CSAT did not run. */}
          <OutcomeReason reason={callDetail?.processingSkipReason} />

          {failed.length > 0 && (
            <Stack
              sx={{
                mx: 2,
                mb: 1.5,
                p: 1.5,
                borderRadius: "8px",
                bgcolor: "status.danger.bg",
              }}
              spacing={1}
            >
              {failed.map((r) => (
                <Stack
                  key={r.id}
                  direction="row"
                  spacing={1.25}
                  alignItems="flex-start"
                >
                  <Iconify
                    icon="solar:close-circle-bold"
                    width={14}
                    sx={{
                      color: "status.danger.solid",
                      flexShrink: 0,
                      mt: "1px",
                    }}
                  />
                  <Box minWidth={0}>
                    <Stack
                      direction="row"
                      alignItems="center"
                      spacing={0.75}
                      minWidth={0}
                    >
                      <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                        {r.name} failed
                        {r.score != null
                          ? ` (${Math.round(r.score * 100)})`
                          : ""}
                      </Typography>
                      {!r.removed && (r.required || r.optional) && (
                        <EvalRequirementBadge
                          required={r.required}
                          tip={REQUIRED_EVAL_COPY.tip}
                        />
                      )}
                      {r.removed && <RemovedChip />}
                    </Stack>
                    {r.reason && (
                      <Typography
                        sx={{ typography: "s2", color: "text.secondary" }}
                      >
                        {r.reason}
                      </Typography>
                    )}
                  </Box>
                </Stack>
              ))}
            </Stack>
          )}

          <CustomTabs
            value={side}
            onChange={(_, v) => setSide(v)}
            variant="scrollable"
            scrollButtons={false}
            sx={{
              boxShadow: "none",
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Tab
              value="analytics"
              label={hasVisualReplay ? "CUA telemetry" : "Chat analytics"}
            />
            <Tab value="evals" label={`Evals (${evalResults.length})`} />
            <Tab value="messages" label="Messages" />
            <Tab value="attributes" label="Attributes" />
          </CustomTabs>

          <Box
            {...ownsArrowKeys}
            sx={{ flex: 1, minHeight: 0, overflow: "auto", outline: "none" }}
          >
            {side === "analytics" &&
              (hasVisualReplay ? (
                <Box
                  data-testid="cua-telemetry-grid"
                  sx={{
                    display: "grid",
                    gridTemplateColumns:
                      "repeat(auto-fill, minmax(120px, 1fr))",
                  }}
                >
                  <Cell
                    label="Actions · keyframes"
                    value={`${num(cuaActionCount)} actions · ${num(cuaScreenshotCount)} keyframes`}
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Guard status"
                    value={cuaGuardStatus}
                    valueColor={cuaGuardColor}
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Blocked attempts"
                    value={num(cuaBlockedAttempts)}
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Viewport"
                    value={cuaViewportLabel}
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Duration"
                    value={secs(durationMs)}
                    loading={isLoading || switching}
                  />
                  {cuaSublayers.length > 0 && (
                    <Cell
                      label="Failure sublayers"
                      value={cuaSublayers.join(", ")}
                      loading={isLoading || switching}
                    />
                  )}
                </Box>
              ) : (
                <Box
                  sx={{
                    display: "grid",
                    gridTemplateColumns:
                      "repeat(auto-fill, minmax(120px, 1fr))",
                  }}
                >
                  <Cell
                    label="Duration"
                    value={secs(durationMs)}
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Turns"
                    value={turnCount ?? "-"}
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Words"
                    value={num(stats.words)}
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Latency"
                    value={
                      stats.latencyMs != null ? `${stats.latencyMs}ms` : "-"
                    }
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Talk ratio"
                    value={talkRatio}
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Tool calls"
                    value={num(stats.toolCalls)}
                    loading={isLoading || switching}
                  />
                  <Cell
                    label="Tokens"
                    value={num(tokens)}
                    loading={isLoading || switching}
                  />
                </Box>
              ))}

            {side === "evals" && (
              <EvalsTabView
                evals={drawerEvals}
                emptyMessage="No evaluations ran on this call."
                showSpanColumn={false}
                showFixWithFalcon={false}
              />
            )}
            {side === "evals" && !attempt && (
              <GraderVerdictReview
                executionId={executionId}
                callId={task.id}
                reviewable={reviewable}
                evals={evalResults
                  .filter((result) => result.id)
                  .map((result) => ({
                    id: String(result.id),
                    name: result.name,
                    passed: result.passed ?? null,
                  }))}
              />
            )}

            {side === "messages" &&
              !turns.length &&
              (isLoading || switching ? (
                <TranscriptSkeleton />
              ) : (
                <Typography
                  sx={{ p: 2, typography: "s2", color: "text.subtitle" }}
                >
                  No messages captured for this conversation.
                </Typography>
              ))}
            {side === "messages" && turns.length > 0 && (
              <Box
                component="pre"
                sx={{
                  m: 0,
                  p: 2,
                  typography: "s3",
                  fontFamily: "ui-monospace, Menlo, monospace",
                  color: "text.secondary",
                  whiteSpace: "pre-wrap",
                }}
              >
                {JSON.stringify(
                  turns.map((s) => ({ role: s.role, content: s.text })),
                  null,
                  2,
                )}
              </Box>
            )}

            {side === "attributes" && (
              <Stack>
                <Attr label="scenario" value={task.scenario} />
                <Attr label="persona" value={task.persona} />
                <Attr label="status" value={callRowOutcome(task).label} />
              </Stack>
            )}
          </Box>
        </Stack>
      </Stack>

      {shareOpen && canEdit && (
        <ShareDialog
          open
          onClose={() => setShareOpen(false)}
          resourceType="call_execution"
          resourceId={task.id}
        />
      )}
    </Stack>
  );
}
ChatCallDrawer.propTypes = {
  // A finished run: the evals tab lets you set your own verdict per grader.
  reviewable: PropTypes.bool,
  // Trials of this call's scenario, for the picker in the header.
  trials: PropTypes.arrayOf(PropTypes.object),
  onPickTrial: PropTypes.func,
  openingId: PropTypes.string,
  onOpenTrial: PropTypes.func,
  // A multi-agent call: more of the drawer goes to the artifact.
  wide: PropTypes.bool,
  task: PropTypes.shape({
    id: PropTypes.string,
    scenario: PropTypes.string,
    sourceScenarioKey: PropTypes.string,
    persona: PropTypes.string,
    status: PropTypes.string,
    executionStatus: PropTypes.string,
    outcomeReason: PropTypes.string,
    requiredEvalsFailed: PropTypes.arrayOf(PropTypes.string),
    turns: PropTypes.number,
    tokens: PropTypes.number,
    durationMs: PropTypes.number,
    provider: PropTypes.string,
    evalResults: PropTypes.array,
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
};
