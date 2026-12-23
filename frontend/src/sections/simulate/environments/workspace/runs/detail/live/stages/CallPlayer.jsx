import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";

import { FINAL_LIVE_TRIAL_STATES } from "src/api/simulate-environments/liveRun.constants";
import { registerStage } from "../stageFor";
import { LIVE_STAGE_TYPE } from "../stageRegistry.constants";
import {
  CALL_MARKER_KIND,
  CALL_PLAYER_COPY,
  CALL_TIMELINE_LAYOUT,
} from "./callPlayer.constants";
import { createPlaybackClock } from "../../playbackClock";
import { useLiveParticipantsHost } from "../participants/LiveParticipantsContext";
import LiveParticipantsStrip from "../participants/LiveParticipantsStrip";
import { LIVE_PARTICIPANT_STRIP_VARIANT } from "../participants/participants.constants";
import {
  findTurnIndexForSequenceStep,
  orderLiveTurns,
} from "../participants/participants.utils";
import { buildCallTimeline } from "./callTimeline";
import ActiveUtterance from "./callPlayer/ActiveUtterance";
import CallEvidenceError from "./callPlayer/CallEvidenceError";
import CallMoments from "./callPlayer/CallMoments";
import CallPlayerToolbar from "./callPlayer/CallPlayerToolbar";
import CallRecording from "./callPlayer/CallRecording";
import CallTimeline from "./callPlayer/CallTimeline";
import CallTranscript from "./callPlayer/CallTranscript";
import EndedReasonDivider from "./callPlayer/EndedReasonDivider";

const NEAR_BOTTOM_THRESHOLD_PX = 48;

export default function CallPlayer({
  run = null,
  trial = null,
  evidence = null,
  isLive,
  serverNow = null,
  fallbackNote = null,
  isLoading = false,
  isFetching = false,
  isEvidenceError = false,
  onRetryEvidence = null,
  embedded = false,
  after = null,
  participants = null,
}) {
  const participantsHost = useLiveParticipantsHost();
  const trialKey =
    trial?.call_execution_id || trial?.scenario_key || "live-call-default";

  const isTrialFinal =
    Boolean(evidence?.final) ||
    (trial?.state != null && FINAL_LIVE_TRIAL_STATES.has(trial.state));
  const isCallLive =
    typeof isLive === "boolean" ? isLive && !isTrialFinal : !isTrialFinal;

  const callerName = trial?.persona_label || "";
  const agentName = run?.versions?.agent_label
    ? CALL_PLAYER_COPY.versionedAgentLabel(run.versions.agent_label)
    : CALL_PLAYER_COPY.defaultAgentLabel;
  const resolvedParticipants = participants ?? run?.participants ?? null;

  const timeline = useMemo(
    () =>
      buildCallTimeline(evidence?.turns, {
        callerName,
        agentName,
        recordingDurationMs: evidence?.recording?.duration_ms ?? null,
        participants: resolvedParticipants,
      }),
    [
      evidence?.turns,
      callerName,
      agentName,
      evidence?.recording?.duration_ms,
      resolvedParticipants,
    ],
  );

  const [playhead] = useState(createPlaybackClock);
  const [showTranscript, setShowTranscript] = useState(false);
  const [activeMarkerId, setActiveMarkerId] = useState(null);
  const [focusedTurnId, setFocusedTurnId] = useState(null);

  const multitrackRef = useRef(null);
  const wavesurferCleanupRef = useRef(null);
  const transcriptEndRef = useRef(null);
  const isNearBottomRef = useRef(true);
  const turnElementRefs = useRef(new Map());
  const focusSeekAnchorRef = useRef(null);

  useEffect(() => {
    playhead.set(0);
    setActiveMarkerId(null);
    setFocusedTurnId(null);
    focusSeekAnchorRef.current = null;
    isNearBottomRef.current = true;
    multitrackRef.current = null;
    if (wavesurferCleanupRef.current) {
      wavesurferCleanupRef.current();
      wavesurferCleanupRef.current = null;
    }
  }, [trialKey, playhead]);

  useEffect(
    () => () => {
      if (wavesurferCleanupRef.current) {
        wavesurferCleanupRef.current();
        wavesurferCleanupRef.current = null;
      }
    },
    [],
  );

  const handleBodyScroll = useCallback((event) => {
    const container = event.currentTarget;
    const distanceFromBottom =
      container.scrollHeight - container.scrollTop - container.clientHeight;
    isNearBottomRef.current = distanceFromBottom <= NEAR_BOTTOM_THRESHOLD_PX;
  }, []);

  useEffect(() => {
    if (
      isCallLive &&
      showTranscript &&
      isNearBottomRef.current &&
      timeline.turns.length > 0
    ) {
      transcriptEndRef.current?.scrollIntoView?.({
        behavior: "smooth",
        block: "end",
      });
    }
  }, [isCallLive, showTranscript, timeline.turns.length]);

  const handleRecordingInstance = useCallback(({ multitrack, wavesurfers }) => {
    if (wavesurferCleanupRef.current) {
      wavesurferCleanupRef.current();
      wavesurferCleanupRef.current = null;
    }
    multitrackRef.current = multitrack ?? null;
    const primaryWave = Array.isArray(wavesurfers)
      ? wavesurfers.find(Boolean)
      : null;
    if (!primaryWave || typeof primaryWave.on !== "function") return;

    const handleTimeUpdate = (currentTime) => {
      if (typeof currentTime === "number" && Number.isFinite(currentTime)) {
        const anchor = focusSeekAnchorRef.current;
        if (anchor === null || Math.abs(currentTime - anchor) > 0.05) {
          focusSeekAnchorRef.current = null;
          setFocusedTurnId(null);
        }
        playhead.set(currentTime);
      }
    };
    const handleAudioInteraction = (currentTime) => {
      focusSeekAnchorRef.current = null;
      setFocusedTurnId(null);
      handleTimeUpdate(currentTime);
    };
    const unsubscribeAudioProcess = primaryWave.on(
      "audioprocess",
      handleTimeUpdate,
    );
    const unsubscribeInteraction = primaryWave.on(
      "interaction",
      handleAudioInteraction,
    );
    wavesurferCleanupRef.current = () => {
      if (typeof unsubscribeAudioProcess === "function") {
        unsubscribeAudioProcess();
      }
      if (typeof unsubscribeInteraction === "function") {
        unsubscribeInteraction();
      }
    };
  }, [playhead]);

  const seekToSeconds = useCallback(
    (targetSeconds) => {
      if (isCallLive) return null;
      const clamped = Math.max(0, Math.min(timeline.total, targetSeconds));
      playhead.set(clamped);
      if (typeof multitrackRef.current?.setTime === "function") {
        try {
          multitrackRef.current.setTime(clamped);
        } catch {
          // Ignore seek errors while WaveSurfer tracks initialize.
        }
      }
      return clamped;
    },
    [isCallLive, timeline.total, playhead],
  );

  const handleTimelineClick = useCallback(
    (event) => {
      if (isCallLive || timeline.total <= 0) return;
      const bounds = event.currentTarget.getBoundingClientRect();
      if (!bounds.width) return;
      const ratio = (event.clientX - bounds.left) / bounds.width;
      focusSeekAnchorRef.current = null;
      seekToSeconds(ratio * timeline.total);
      setActiveMarkerId(null);
      setFocusedTurnId(null);
    },
    [isCallLive, timeline.total, seekToSeconds],
  );

  const handleSelectMarker = useCallback(
    (marker) => {
      const isHandoffMarker =
        marker.kind === CALL_MARKER_KIND.HANDOFF ||
        marker.kind === CALL_MARKER_KIND.RETURN;
      setActiveMarkerId(marker.id);
      setFocusedTurnId(marker.turnId || null);
      if (!isCallLive) {
        const seekTarget = isHandoffMarker
          ? marker.at
          : Math.max(
              0,
              marker.at - CALL_TIMELINE_LAYOUT.FLAG_SEEK_LEAD_SECONDS,
            );
        focusSeekAnchorRef.current = seekToSeconds(seekTarget);
      }
      if (marker.turnId) {
        const targetNode = turnElementRefs.current.get(marker.turnId);
        targetNode?.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
      }
    },
    [isCallLive, seekToSeconds],
  );

  const handleJumpToTurn = useCallback(
    (stepLocation) => {
      const orderedRawTurns = orderLiveTurns(evidence?.turns);
      const targetIndex = findTurnIndexForSequenceStep(
        orderedRawTurns,
        stepLocation,
      );
      const targetTurn = targetIndex >= 0 ? timeline.turns[targetIndex] : null;
      if (!targetTurn) return;
      setFocusedTurnId(targetTurn.id);
      setActiveMarkerId(null);
      if (!isCallLive) {
        focusSeekAnchorRef.current = seekToSeconds(targetTurn.start);
      }
      if (!embedded) {
        setShowTranscript(true);
      }
    },
    [evidence?.turns, timeline.turns, isCallLive, seekToSeconds, embedded],
  );

  const lastHandledJumpNonceRef = useRef(0);
  useEffect(() => {
    const jump = participantsHost.jumpTarget;
    if (!jump || jump.nonce === lastHandledJumpNonceRef.current) return;
    lastHandledJumpNonceRef.current = jump.nonce;
    handleJumpToTurn(jump);
  }, [participantsHost.jumpTarget, handleJumpToTurn]);

  const handleNextFlag = useCallback(() => {
    const flags = timeline.navigableFlags;
    if (flags.length === 0) return;

    const currentIndex = activeMarkerId
      ? flags.findIndex((marker) => marker.id === activeMarkerId)
      : -1;

    let targetMarker;
    if (currentIndex >= 0) {
      targetMarker = flags[(currentIndex + 1) % flags.length];
    } else if (isCallLive) {
      targetMarker = flags[0];
    } else {
      targetMarker =
        flags.find(
          (marker) =>
            marker.at >
            playhead.get() + CALL_TIMELINE_LAYOUT.FLAG_SEEK_LEAD_SECONDS + 0.1,
        ) || flags[0];
    }

    handleSelectMarker(targetMarker);
  }, [
    timeline.navigableFlags,
    activeMarkerId,
    isCallLive,
    playhead,
    handleSelectMarker,
  ]);

  const hasEndedReason = !isCallLive && Boolean(trial?.ended_reason?.text);
  const panelFooter = (
    <>
      {hasEndedReason && (
        <EndedReasonDivider
          endedReason={trial.ended_reason}
          verdict={trial.verdict}
        />
      )}
      {after}
    </>
  );

  return (
    <Box
      data-testid="live-call-player"
      sx={{
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        flex: 1,
        bgcolor: "background.neutral",
      }}
    >
      {fallbackNote && (
        <Box
          sx={{
            px: 2.5,
            py: 1,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          }}
        >
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {fallbackNote}
          </Typography>
        </Box>
      )}

      {!embedded && !participantsHost.hosted && (
        <LiveParticipantsStrip
          run={run}
          trial={trial}
          evidence={evidence}
          isLive={isCallLive}
          participants={resolvedParticipants}
          variant={LIVE_PARTICIPANT_STRIP_VARIANT.COMPACT}
          onJumpToTurn={handleJumpToTurn}
        />
      )}

      <Box
        sx={{
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <CallPlayerToolbar
          run={run}
          trial={trial}
          trialKey={trialKey}
          evidence={evidence}
          isCallLive={isCallLive}
          serverNow={serverNow}
          timeline={timeline}
          playhead={playhead}
          onNextFlag={handleNextFlag}
        />

        <CallTimeline
          timeline={timeline}
          playhead={playhead}
          isCallLive={isCallLive}
          activeMarkerId={activeMarkerId}
          onTimelineClick={handleTimelineClick}
          onSelectMarker={handleSelectMarker}
        />

        <CallRecording
          run={run}
          trial={trial}
          recording={evidence?.recording ?? null}
          isTrialFinal={isTrialFinal}
          lanes={timeline.lanes}
          onInstance={handleRecordingInstance}
        />

        <Stack
          direction="row"
          alignItems="baseline"
          spacing={1.5}
          sx={{ px: 2.5, pb: 1.25, pt: 0.75 }}
        >
          <ActiveUtterance
            timeline={timeline}
            playhead={playhead}
            isCallLive={isCallLive}
            focusedTurnId={focusedTurnId}
            showTranscript={showTranscript}
            isLoadingEvidence={(isLoading || isFetching) && !evidence}
            isEvidenceError={isEvidenceError}
          />
          {!embedded && (
            <Button
              data-testid="call-toggle-transcript-button"
              size="small"
              color="inherit"
              onClick={() =>
                setShowTranscript((previous) => {
                  if (!previous) isNearBottomRef.current = true;
                  return !previous;
                })
              }
              sx={{ flexShrink: 0 }}
            >
              {showTranscript
                ? CALL_PLAYER_COPY.hideTranscriptLabel
                : CALL_PLAYER_COPY.showTranscriptLabel}
            </Button>
          )}
        </Stack>
      </Box>

      {!embedded && (
        <Box
          data-testid="call-body-scroll"
          onScroll={handleBodyScroll}
          sx={{ flex: 1, overflow: "auto" }}
        >
          {isEvidenceError && !isLoading && timeline.turns.length === 0 ? (
            <CallEvidenceError
              isFetching={isFetching}
              onRetryEvidence={onRetryEvidence}
            />
          ) : showTranscript ? (
            <CallTranscript
              timeline={timeline}
              focusedTurnId={focusedTurnId}
              turnElementRefs={turnElementRefs}
              transcriptEndRef={transcriptEndRef}
              footer={panelFooter}
            />
          ) : (
            <CallMoments
              markers={timeline.markers}
              activeMarkerId={activeMarkerId}
              onSelectMarker={handleSelectMarker}
              footer={panelFooter}
            />
          )}
        </Box>
      )}
    </Box>
  );
}

CallPlayer.propTypes = {
  run: PropTypes.object,
  trial: PropTypes.object,
  evidence: PropTypes.object,
  isLive: PropTypes.bool,
  serverNow: PropTypes.string,
  isFallback: PropTypes.bool,
  fallbackNote: PropTypes.string,
  isLoading: PropTypes.bool,
  isFetching: PropTypes.bool,
  isEvidenceError: PropTypes.bool,
  onRetryEvidence: PropTypes.func,
  embedded: PropTypes.bool,
  after: PropTypes.node,
  participants: PropTypes.arrayOf(PropTypes.object),
};

registerStage(LIVE_STAGE_TYPE.CALL, CallPlayer);
