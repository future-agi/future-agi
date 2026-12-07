import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Alert, Box, Button, Skeleton, Stack, Tooltip, Typography } from "@mui/material";

import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import usePrefersReducedMotion from "src/sections/simulate/environments/components/usePrefersReducedMotion";
import ChatTranscriptPane from "../../ChatTranscriptPane";
import { useLiveParticipantsHost } from "../participants/LiveParticipantsContext";
import LiveParticipantsStrip from "../participants/LiveParticipantsStrip";
import {
  LIVE_PARTICIPANT_STRIP_VARIANT,
  LIVE_PARTICIPANTS_COPY,
} from "../participants/participants.constants";
import {
  deriveLiveParticipantsModel,
  findTurnIndexForSequenceStep,
  turnMatchesParticipant,
} from "../participants/participants.utils";
import { registerStage } from "../stageFor";
import { LIVE_STAGE_TYPE } from "../stageRegistry.constants";
import {
  CHAT_TRANSCRIPT_VARIANT,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
  NEAR_BOTTOM_THRESHOLD_PX,
  THREAD_VIEW_COPY,
} from "./threadView.constants";
import {
  countToolCalls,
  getFlaggedTurnIndices,
  getPersonaInitials,
  mapLiveTurnsToTranscript,
  normalizeOrderedTurns,
  resolveEndedFooter,
  resolveThreadLeadLabel,
} from "./threadView.utils";

const THREAD_ROLE_LABELS = Object.freeze({
  customer: THREAD_VIEW_COPY.roleLabel[LIVE_TURN_ROLE.CALLER],
  agent: THREAD_VIEW_COPY.roleLabel[LIVE_TURN_ROLE.AGENT],
  worker: THREAD_VIEW_COPY.roleLabel[LIVE_TURN_ROLE.WORKER],
  system: THREAD_VIEW_COPY.roleLabel[LIVE_TURN_ROLE.SYSTEM],
});

function PersonaLead({ label }) {
  const initials = getPersonaInitials(label);
  return (
    <Stack direction="row" alignItems="center" spacing={1} minWidth={0}>
      {initials && (
        <Box
          aria-hidden="true"
          sx={{
            width: (theme) => theme.spacing(2.75),
            height: (theme) => theme.spacing(2.75),
            borderRadius: "50%",
            display: "grid",
            placeItems: "center",
            flexShrink: 0,
            bgcolor: "status.discovery.bg",
            color: "status.discovery.fg",
            typography: "s3",
            fontWeight: 600,
          }}
        >
          {initials}
        </Box>
      )}
      <Typography noWrap sx={{ typography: "s2", fontWeight: 600 }}>
        {label}
      </Typography>
    </Stack>
  );
}

PersonaLead.propTypes = {
  label: PropTypes.string.isRequired,
};

function ThreadHeader({
  leadLabel,
  turnCount,
  toolCount,
  flagCount,
  onNextFlag,
  statusBadgeMeta,
  isLoading = false,
  isError = false,
}) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{
        px: 2,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        flexShrink: 0,
      }}
    >
      <Box sx={{ minWidth: 0 }}>
        <PersonaLead label={leadLabel} />
      </Box>
      {!isError && (
        <Typography
          sx={{
            typography: "s3",
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
            flexShrink: 0,
          }}
        >
          {isLoading
            ? THREAD_VIEW_COPY.loadingLabel
            : THREAD_VIEW_COPY.turnCount(turnCount, toolCount)}
        </Typography>
      )}
      {flagCount > 0 && (
        <StatusBadge
          role="danger"
          label={THREAD_VIEW_COPY.flagCount(flagCount)}
          dot={false}
          size="sm"
          data-testid="thread-flag-count"
        />
      )}
      <Box sx={{ flex: 1 }} />
      {flagCount > 0 && (
        <Button
          size="small"
          color="inherit"
          variant="outlined"
          onClick={onNextFlag}
          sx={{ flexShrink: 0 }}
        >
          {THREAD_VIEW_COPY.nextFlagButton}
        </Button>
      )}
      {statusBadgeMeta && (
        <StatusBadge
          status={statusBadgeMeta.status}
          role={statusBadgeMeta.role}
          label={statusBadgeMeta.label}
          variant="dot"
          data-testid="thread-live-status"
        />
      )}
    </Stack>
  );
}

ThreadHeader.propTypes = {
  leadLabel: PropTypes.string.isRequired,
  turnCount: PropTypes.number.isRequired,
  toolCount: PropTypes.number.isRequired,
  flagCount: PropTypes.number.isRequired,
  onNextFlag: PropTypes.func.isRequired,
  statusBadgeMeta: PropTypes.shape({
    status: PropTypes.string.isRequired,
    role: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
  }),
  isLoading: PropTypes.bool,
  isError: PropTypes.bool,
};

function ThreadEvidenceErrorState({ isFetching = false, onRetry = null }) {
  return (
    <Box data-testid="thread-evidence-error" sx={{ p: 2.5 }}>
      <Alert severity="error">
        <Stack spacing={1} alignItems="flex-start">
          <Box>
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              {THREAD_VIEW_COPY.evidenceErrorTitle}
            </Typography>
            <Typography sx={{ typography: "s3", mt: 0.25 }}>
              {THREAD_VIEW_COPY.evidenceErrorBody}
            </Typography>
          </Box>
          {onRetry && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={isFetching}
              onClick={onRetry}
              data-testid="thread-evidence-retry"
            >
              {isFetching
                ? THREAD_VIEW_COPY.retryingLabel
                : THREAD_VIEW_COPY.retryLabel}
            </Button>
          )}
        </Stack>
      </Alert>
    </Box>
  );
}

ThreadEvidenceErrorState.propTypes = {
  isFetching: PropTypes.bool,
  onRetry: PropTypes.func,
};

function ThreadLoadingState() {
  return (
    <Stack
      role="status"
      aria-busy="true"
      aria-label={THREAD_VIEW_COPY.loadingAriaLabel}
      data-testid="thread-loading"
      spacing={1.5}
      sx={{ px: 2.5, py: 2 }}
    >
      <Box sx={{ maxWidth: "68%" }}>
        <Skeleton variant="rounded" height={56} />
      </Box>
      <Box sx={{ maxWidth: "68%", alignSelf: "flex-end", width: "62%" }}>
        <Skeleton variant="rounded" height={72} />
      </Box>
      <Typography
        sx={{ typography: "s3", color: "text.tertiary", textAlign: "center" }}
      >
        {THREAD_VIEW_COPY.loadingTitle}
      </Typography>
    </Stack>
  );
}

function ConversationFooter({ footer }) {
  if (!footer) return null;

  const toneColor =
    footer.tone === "warning" ? "status.warning.fg" : "text.tertiary";

  const labelContent = (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.5}
      sx={{ color: toneColor, flexShrink: 0 }}
    >
      <Iconify icon="solar:chat-round-check-linear" width={14} />
      <Typography
        sx={{
          typography: "s3",
          fontWeight: 600,
          color: footer.tone === "warning" ? "text.secondary" : "inherit",
        }}
      >
        {footer.label}
      </Typography>
    </Stack>
  );

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      data-testid="thread-ended-footer"
      sx={{ pt: 0.75 }}
    >
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
      {footer.code ? (
        <Tooltip arrow title={THREAD_VIEW_COPY.endedReasonTooltip(footer.code)}>
          {labelContent}
        </Tooltip>
      ) : (
        labelContent
      )}
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
    </Stack>
  );
}

ConversationFooter.propTypes = {
  footer: PropTypes.shape({
    label: PropTypes.string.isRequired,
    code: PropTypes.string,
    tone: PropTypes.string,
  }),
};

export function ThreadView({
  run = null,
  trial = null,
  evidence = null,
  isLive = undefined,
  isLoading = false,
  isFetching = false,
  isEvidenceError = false,
  onRetryEvidence = null,
  isFallback = false,
  fallbackNote = null,
  participants = null,
  showParticipantsStrip = undefined,
}) {
  const prefersReducedMotion = usePrefersReducedMotion();
  const participantsHost = useLiveParticipantsHost();
  const scrollContainerRef = useRef(null);
  const isNearBottomRef = useRef(true);
  const [flagSelection, setFlagSelection] = useState(null);
  const [localSelectedParticipantId, setLocalSelectedParticipantId] =
    useState(null);
  const [jumpSelection, setJumpSelection] = useState(null);

  const effectiveIsLive =
    typeof isLive === "boolean"
      ? isLive
      : trial?.state === LIVE_TRIAL_STATE.RUNNING && !evidence?.final;

  const resolvedParticipants = participants ?? run?.participants ?? null;
  const participantsModel = useMemo(
    () =>
      deriveLiveParticipantsModel({
        run,
        trial,
        evidence,
        isLive: effectiveIsLive,
        participants: resolvedParticipants,
      }),
    [run, trial, evidence, effectiveIsLive, resolvedParticipants],
  );

  const activeParticipantId = participantsHost.hosted
    ? participantsHost.selectedParticipantId
    : localSelectedParticipantId;
  const handleSelectParticipant = participantsHost.hosted
    ? participantsHost.onSelectParticipant
    : setLocalSelectedParticipantId;

  const orderedTurns = useMemo(
    () => normalizeOrderedTurns(evidence?.turns),
    [evidence?.turns],
  );
  const isEvidencePending = Boolean(
    !evidence &&
      orderedTurns.length === 0 &&
      (isLoading || (trial && !isEvidenceError)),
  );
  const showEvidenceError = Boolean(
    isEvidenceError && !isEvidencePending && orderedTurns.length === 0,
  );
  const visibleTurns = useMemo(() => {
    if (!activeParticipantId || !participantsModel.shouldShow) {
      return orderedTurns;
    }
    return orderedTurns.filter((turn) =>
      turnMatchesParticipant(turn, activeParticipantId, participantsModel),
    );
  }, [activeParticipantId, orderedTurns, participantsModel]);

  const transcriptTurns = useMemo(
    () => mapLiveTurnsToTranscript(visibleTurns),
    [visibleTurns],
  );
  const totalToolCalls = useMemo(
    () => countToolCalls(orderedTurns),
    [orderedTurns],
  );
  const flaggedTurnIndices = useMemo(
    () => getFlaggedTurnIndices(visibleTurns, trial),
    [visibleTurns, trial],
  );
  const flaggedTurnSet = useMemo(
    () => new Set(flaggedTurnIndices),
    [flaggedTurnIndices],
  );

  const leadLabel = useMemo(
    () => resolveThreadLeadLabel(trial, orderedTurns),
    [trial, orderedTurns],
  );
  const endedFooter = useMemo(
    () => resolveEndedFooter(trial, evidence, effectiveIsLive),
    [trial, evidence, effectiveIsLive],
  );

  const statusBadgeMeta = useMemo(() => {
    if (effectiveIsLive) {
      return {
        status: "running",
        role: "success",
        label: THREAD_VIEW_COPY.liveStateLabel,
      };
    }
    if (trial?.state === LIVE_TRIAL_STATE.GRADING) {
      return {
        status: "grading",
        role: "info",
        label: THREAD_VIEW_COPY.gradingStateLabel,
      };
    }
    if (
      orderedTurns.length > 0 ||
      evidence?.final ||
      trial?.state === LIVE_TRIAL_STATE.DONE ||
      trial?.state === LIVE_TRIAL_STATE.INTERRUPTED
    ) {
      return {
        status: "completed",
        role: "neutral",
        label: THREAD_VIEW_COPY.closedStateLabel,
      };
    }
    return null;
  }, [effectiveIsLive, evidence?.final, orderedTurns.length, trial?.state]);

  const trialIdentifier = trial?.call_execution_id || trial?.scenario_key || "";
  useEffect(() => {
    setFlagSelection(null);
    setLocalSelectedParticipantId(null);
    setJumpSelection(null);
    isNearBottomRef.current = true;
  }, [trialIdentifier]);

  const handleJumpToTurn = useCallback(
    (stepLocation) => {
      const targetIndex = findTurnIndexForSequenceStep(
        orderedTurns,
        stepLocation,
      );
      if (targetIndex < 0) return;
      if (handleSelectParticipant) {
        handleSelectParticipant(null);
      }
      setFlagSelection(null);
      setJumpSelection((previous) => ({
        index: targetIndex,
        nonce: (previous?.nonce ?? 0) + 1,
      }));
    },
    [orderedTurns, handleSelectParticipant],
  );

  const lastHandledJumpNonceRef = useRef(0);
  useEffect(() => {
    const jump = participantsHost.jumpTarget;
    if (!jump || jump.nonce === lastHandledJumpNonceRef.current) return;
    lastHandledJumpNonceRef.current = jump.nonce;
    handleJumpToTurn(jump);
  }, [participantsHost.jumpTarget, handleJumpToTurn]);

  const scrollBehavior = prefersReducedMotion ? "auto" : "smooth";
  const firstFlaggedTurnIndex =
    flaggedTurnIndices.length > 0 ? flaggedTurnIndices[0] : -1;

  // Auto-scroll live turns only while the user remains near the bottom so
  // scrolling up to read earlier turns or expanded tool calls is preserved.
  useEffect(() => {
    const containerElement = scrollContainerRef.current;
    if (!containerElement) return;
    if (!effectiveIsLive || orderedTurns.length === 0) return;
    if (!isNearBottomRef.current) return;

    containerElement.scrollTo?.({
      top: containerElement.scrollHeight,
      behavior: scrollBehavior,
    });
  }, [effectiveIsLive, orderedTurns.length, scrollBehavior, trialIdentifier]);

  const handleScroll = (event) => {
    const containerElement = event.currentTarget;
    const distanceFromBottom =
      containerElement.scrollHeight -
      containerElement.scrollTop -
      containerElement.clientHeight;
    isNearBottomRef.current = distanceFromBottom <= NEAR_BOTTOM_THRESHOLD_PX;
  };

  const handleNextFlag = () => {
    if (flaggedTurnIndices.length === 0) return;
    setJumpSelection(null);
    setFlagSelection((previous) => {
      const nextCursor =
        previous === null
          ? 0
          : (previous.cursor + 1) % flaggedTurnIndices.length;
      return {
        cursor: nextCursor,
        nonce: (previous?.nonce ?? 0) + 1,
      };
    });
  };

  const selectedFlagTurnIndex =
    flagSelection !== null && flagSelection.cursor < flaggedTurnIndices.length
      ? flaggedTurnIndices[flagSelection.cursor]
      : -1;
  const selectedFlagNonce = flagSelection?.nonce ?? 0;

  const focusRow = useMemo(() => {
    if (jumpSelection && jumpSelection.index >= 0) {
      return {
        index: jumpSelection.index,
        highlight: true,
        nonce: jumpSelection.nonce,
      };
    }
    if (selectedFlagTurnIndex >= 0) {
      return {
        index: selectedFlagTurnIndex,
        highlight: true,
        nonce: selectedFlagNonce,
      };
    }
    if (!effectiveIsLive && firstFlaggedTurnIndex >= 0) {
      return {
        index: firstFlaggedTurnIndex,
        highlight: false,
      };
    }
    return null;
  }, [
    effectiveIsLive,
    firstFlaggedTurnIndex,
    jumpSelection,
    selectedFlagNonce,
    selectedFlagTurnIndex,
  ]);

  const isMultiAgent =
    Boolean(run?.agent?.multi_agent) || participantsModel.shouldShow;
  const shouldRenderLocalStrip =
    !participantsHost.hosted &&
    participantsModel.shouldShow &&
    (showParticipantsStrip === true ||
      (showParticipantsStrip !== false &&
        (Boolean(resolvedParticipants?.length) ||
          participantsModel.hasMultipleChannels)));
  const activeParticipantNode = activeParticipantId
    ? participantsModel.nodes.find((node) => node.id === activeParticipantId)
    : null;
  const showFallbackNote =
    typeof fallbackNote === "string" && fallbackNote.trim().length > 0;

  return (
    <Box
      data-testid="live-stage-chat"
      data-fallback={isFallback ? "true" : undefined}
      sx={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.neutral",
      }}
    >
      <ThreadHeader
        leadLabel={leadLabel}
        turnCount={orderedTurns.length}
        toolCount={totalToolCalls}
        flagCount={flaggedTurnIndices.length}
        onNextFlag={handleNextFlag}
        statusBadgeMeta={statusBadgeMeta}
        isLoading={isEvidencePending}
        isError={showEvidenceError}
      />

      {shouldRenderLocalStrip && (
        <LiveParticipantsStrip
          run={run}
          trial={trial}
          evidence={evidence}
          isLive={effectiveIsLive}
          participants={resolvedParticipants}
          variant={LIVE_PARTICIPANT_STRIP_VARIANT.FULL}
          selectedParticipantId={activeParticipantId}
          onSelectParticipant={handleSelectParticipant}
          onJumpToTurn={handleJumpToTurn}
        />
      )}

      {activeParticipantNode && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          data-testid="thread-participant-filter-bar"
          sx={{
            px: 2,
            py: 0.625,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            flexShrink: 0,
          }}
        >
          <Typography
            sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
          >
            {LIVE_PARTICIPANTS_COPY.filterActiveLabel(
              activeParticipantNode.name,
              visibleTurns.length,
              orderedTurns.length,
            )}
          </Typography>
          <Button
            size="small"
            color="inherit"
            onClick={() => handleSelectParticipant?.(null)}
          >
            {LIVE_PARTICIPANTS_COPY.showAllLabel}
          </Button>
        </Stack>
      )}

      {showFallbackNote && (
        <Alert
          severity="info"
          data-testid="thread-fallback-note"
          icon={<Iconify icon="solar:info-circle-linear" width={16} />}
          sx={{ mx: 2, mt: 1.25, flexShrink: 0 }}
        >
          {fallbackNote}
        </Alert>
      )}

      <Box
        ref={scrollContainerRef}
        onScroll={handleScroll}
        data-testid="thread-scroll-container"
        sx={{ flex: 1, minHeight: 0, overflow: "auto" }}
      >
        {isEvidencePending ? (
          <ThreadLoadingState />
        ) : showEvidenceError ? (
          <ThreadEvidenceErrorState
            isFetching={isFetching}
            onRetry={onRetryEvidence}
          />
        ) : (
          <ChatTranscriptPane
            turns={transcriptTurns}
            customerName={leadLabel}
            participants={[]}
            hasCustomer
            variant={CHAT_TRANSCRIPT_VARIANT.THREAD}
            showFilterBar={false}
            expandableToolCalls
            flaggedIndices={flaggedTurnSet}
            focusRow={focusRow}
            roleLabels={THREAD_ROLE_LABELS}
            isMultiAgent={isMultiAgent}
            streaming={effectiveIsLive}
            footer={<ConversationFooter footer={endedFooter} />}
            emptyTitle={
              effectiveIsLive
                ? THREAD_VIEW_COPY.emptyLiveTitle
                : THREAD_VIEW_COPY.emptySettledTitle
            }
            emptyBody={
              effectiveIsLive
                ? THREAD_VIEW_COPY.emptyLiveBody
                : THREAD_VIEW_COPY.emptySettledBody
            }
          />
        )}
      </Box>
    </Box>
  );
}

ThreadView.propTypes = {
  run: PropTypes.shape({
    agent: PropTypes.shape({
      multi_agent: PropTypes.bool,
    }),
  }),
  trial: PropTypes.shape({
    call_execution_id: PropTypes.string,
    scenario_key: PropTypes.string,
    scenario_name: PropTypes.string,
    persona_label: PropTypes.string,
    state: PropTypes.oneOf(Object.values(LIVE_TRIAL_STATE)),
    verdict: PropTypes.oneOf([...Object.values(LIVE_TRIAL_VERDICT), null]),
    ended_reason: PropTypes.shape({
      code: PropTypes.string,
      domain: PropTypes.string,
      text: PropTypes.string,
    }),
  }),
  evidence: PropTypes.shape({
    turns: PropTypes.arrayOf(
      PropTypes.shape({
        scenario_key: PropTypes.string,
        turn: PropTypes.number,
        role: PropTypes.oneOf(Object.values(LIVE_TURN_ROLE)),
        participant: PropTypes.string,
        start_ms: PropTypes.number,
        end_ms: PropTypes.number,
        text: PropTypes.string,
        truncated: PropTypes.bool,
        interrupted: PropTypes.bool,
        tool_calls: PropTypes.arrayOf(
          PropTypes.shape({
            id: PropTypes.string,
            name: PropTypes.string,
            status: PropTypes.oneOf(Object.values(LIVE_TOOL_CALL_STATUS)),
            latency_ms: PropTypes.number,
            args_preview: PropTypes.string,
            result_preview: PropTypes.string,
          }),
        ),
        handoff: PropTypes.shape({
          from: PropTypes.string,
          to: PropTypes.string,
          reason: PropTypes.string,
        }),
      }),
    ),
    final: PropTypes.bool,
  }),
  isLive: PropTypes.bool,
  isLoading: PropTypes.bool,
  isFetching: PropTypes.bool,
  isEvidenceError: PropTypes.bool,
  onRetryEvidence: PropTypes.func,
  isFallback: PropTypes.bool,
  fallbackNote: PropTypes.string,
  participants: PropTypes.arrayOf(PropTypes.object),
  showParticipantsStrip: PropTypes.bool,
};

registerStage(LIVE_STAGE_TYPE.CHAT, ThreadView);

export default ThreadView;
