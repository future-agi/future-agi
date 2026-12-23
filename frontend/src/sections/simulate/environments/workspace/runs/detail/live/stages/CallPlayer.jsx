import PropTypes from "prop-types";
import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { alpha, useTheme } from "@mui/material/styles";
import {
  Alert,
  Box,
  Button,
  Collapse,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import MultiTrackAudioPlayer, {
  MemoizedBarsIcon,
} from "src/components/multi-track-audio-player/MultiTrackAudioPlayer";
import useStereoChannels from "src/hooks/use-stereo-channels";
import { liveTrialEvidenceKey } from "src/api/simulate-environments/liveRun";
import {
  FINAL_LIVE_TRIAL_STATES,
  LIVE_LISTEN_UNAVAILABLE_REASON,
  LIVE_TRIAL_VERDICT,
  isTerminalLiveRunStatus,
} from "src/api/simulate-environments/liveRun.constants";
import {
  computeEstimatedServerNowMs,
  parseIsoMs,
} from "../liveRunTiming";
import { registerStage } from "../stageFor";
import {
  LIVE_AGENT_CONNECTOR,
  LIVE_STAGE_TYPE,
} from "../stageRegistry.constants";
import {
  CALL_FAILURE_DOMAIN,
  CALL_LANE_ID,
  CALL_MARKER_KIND,
  CALL_PLAYER_COPY,
  CALL_TIMELINE_LAYOUT,
  LISTEN_LIVE_MODE,
  LISTEN_LIVE_STATUS,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
  NORMAL_ENDED_REASON_CODES,
} from "./callPlayer.constants";
import { createPlaybackClock } from "../../playbackClock";
import PlaybackTime from "../../PlaybackTime";
import { useLiveParticipantsHost } from "../participants/LiveParticipantsContext";
import LiveParticipantsStrip from "../participants/LiveParticipantsStrip";
import { LIVE_PARTICIPANT_STRIP_VARIANT } from "../participants/participants.constants";
import {
  findTurnIndexForSequenceStep,
  orderLiveTurns,
} from "../participants/participants.utils";
import {
  buildCallTimeline,
  buildTurnBars,
  findActiveTurnAtTime,
  formatCallTime,
} from "./callTimeline";
import CallPlayheadLine from "./CallPlayheadLine";
import { createLivekitListenClient } from "./livekitListenClient";

const VAPI_PCM_SAMPLE_RATE = 16000;
const NEAR_BOTTOM_THRESHOLD_PX = 48;
const MAX_LISTEN_EXPIRY_TIMEOUT_MS = 2147483647;
const LISTEN_REFRESH_MIN_INTERVAL_MS = 30000;
const LISTEN_LIVE_EXPIRED_TOOLTIP =
  "Live listen link expired — refreshing availability";

function parseListenExpiresAtMs(expiresAt) {
  if (expiresAt == null || expiresAt === "") return null;
  if (typeof expiresAt !== "string") return Number.NaN;
  const trimmed = expiresAt.trim();
  if (!trimmed) return null;
  return Date.parse(trimmed);
}

function isListenCapabilityExpiredAt(expiresAt, nowMs = Date.now()) {
  const expiresAtMs = parseListenExpiresAtMs(expiresAt);
  if (expiresAtMs === null) return false;
  if (Number.isNaN(expiresAtMs)) return true;
  return nowMs >= expiresAtMs;
}

function decodeInt16PcmToFloat32(arrayBuffer) {
  const int16Samples = new Int16Array(arrayBuffer);
  const float32Samples = new Float32Array(int16Samples.length);
  for (let index = 0; index < int16Samples.length; index += 1) {
    float32Samples[index] = int16Samples[index] / 32768;
  }
  return float32Samples;
}

function speakerDisplayName(turn, lanes) {
  if (!turn) return "";
  if (turn.participant) return turn.participant;
  const matchedLane = lanes.find((lane) => lane.id === turn.laneId);
  if (matchedLane) return matchedLane.label;
  if (turn.role === LIVE_TURN_ROLE.AGENT) {
    return CALL_PLAYER_COPY.defaultAgentLabel;
  }
  if (turn.role === LIVE_TURN_ROLE.WORKER) {
    return CALL_PLAYER_COPY.defaultWorkerLabel;
  }
  if (turn.role === LIVE_TURN_ROLE.SYSTEM) {
    return CALL_PLAYER_COPY.defaultSystemLabel;
  }
  return CALL_PLAYER_COPY.defaultCallerLabel;
}

function toolStatusLabel(status) {
  if (status === LIVE_TOOL_CALL_STATUS.ERROR) {
    return CALL_PLAYER_COPY.toolStatusError;
  }
  if (status === LIVE_TOOL_CALL_STATUS.PENDING) {
    return CALL_PLAYER_COPY.toolStatusPending;
  }
  return CALL_PLAYER_COPY.toolStatusOk;
}

function endedReasonToneColor(endedReason, verdict) {
  if (
    verdict === LIVE_TRIAL_VERDICT.PASSED ||
    NORMAL_ENDED_REASON_CODES.has(endedReason?.code)
  ) {
    return "text.tertiary";
  }
  const domain = endedReason?.domain;
  if (domain === CALL_FAILURE_DOMAIN.AGENT) return "status.danger.fg";
  if (
    domain === CALL_FAILURE_DOMAIN.CONNECTIVITY ||
    domain === CALL_FAILURE_DOMAIN.INFRASTRUCTURE ||
    domain === CALL_FAILURE_DOMAIN.ENVIRONMENT ||
    domain === CALL_FAILURE_DOMAIN.SIMULATOR ||
    domain === CALL_FAILURE_DOMAIN.GRADING
  ) {
    return "status.warning.fg";
  }
  return "text.tertiary";
}

function InlineToolCallRow({ toolCall }) {
  const [expanded, setExpanded] = useState(false);
  const status = toolCall?.status || LIVE_TOOL_CALL_STATUS.OK;
  const isError = status === LIVE_TOOL_CALL_STATUS.ERROR;
  const isPending = status === LIVE_TOOL_CALL_STATUS.PENDING;
  const hasDetails = Boolean(
    toolCall?.args_preview || toolCall?.result_preview,
  );

  const iconName = isError
    ? "solar:close-circle-bold"
    : isPending
      ? "solar:clock-circle-linear"
      : "solar:code-linear";

  const iconColor = isError
    ? "status.danger.fg"
    : isPending
      ? "status.info.fg"
      : "status.discovery.fg";

  return (
    <Box
      sx={{
        mt: 0.75,
        borderRadius: 1,
        border: "1px solid",
        borderColor: isError ? "status.danger.border" : "divider",
        bgcolor: isError ? "status.danger.bg" : "background.neutral",
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        role={hasDetails ? "button" : undefined}
        tabIndex={hasDetails ? 0 : undefined}
        aria-expanded={hasDetails ? expanded : undefined}
        onClick={() => {
          if (hasDetails) setExpanded((previous) => !previous);
        }}
        onKeyDown={(event) => {
          if (hasDetails && (event.key === "Enter" || event.key === " ")) {
            event.preventDefault();
            setExpanded((previous) => !previous);
          }
        }}
        sx={{
          px: 1,
          py: 0.5,
          cursor: hasDetails ? "pointer" : "default",
          "&:hover": hasDetails ? { bgcolor: "action.hover" } : undefined,
        }}
      >
        <Iconify
          icon={iconName}
          width={14}
          sx={{ color: iconColor, flexShrink: 0 }}
        />
        <Typography
          noWrap
          sx={{
            typography: "code_sm",
            fontWeight: 600,
            color: isError ? "status.danger.fg" : "text.primary",
            flex: 1,
            minWidth: 0,
          }}
        >
          {toolCall?.name || "tool"}
        </Typography>
        {typeof toolCall?.latency_ms === "number" &&
          Number.isFinite(toolCall.latency_ms) && (
            <Typography
              sx={{
                typography: "s3",
                fontVariantNumeric: "tabular-nums",
                color: "text.tertiary",
                flexShrink: 0,
              }}
            >
              {`${Math.round(toolCall.latency_ms)} ms`}
            </Typography>
          )}
        <Typography
          sx={{
            typography: "s3",
            fontWeight: 600,
            color: isError
              ? "status.danger.fg"
              : isPending
                ? "status.info.fg"
                : "text.tertiary",
            flexShrink: 0,
          }}
        >
          {toolStatusLabel(status)}
        </Typography>
        {hasDetails && (
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={13}
            sx={{ color: "text.tertiary", flexShrink: 0 }}
          />
        )}
      </Stack>
      {hasDetails && (
        <Collapse in={expanded}>
          <Stack
            spacing={0.5}
            sx={{
              px: 1,
              pb: 0.75,
              pt: 0.25,
              borderTop: "1px solid",
              borderColor: isError ? "status.danger.border" : "divider",
            }}
          >
            {toolCall?.args_preview && (
              <Box>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {CALL_PLAYER_COPY.toolArgsLabel}
                </Typography>
                <Typography
                  sx={{
                    typography: "code_sm",
                    color: "text.secondary",
                    wordBreak: "break-word",
                  }}
                >
                  {toolCall.args_preview}
                </Typography>
              </Box>
            )}
            {toolCall?.result_preview && (
              <Box>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {CALL_PLAYER_COPY.toolResultLabel}
                </Typography>
                <Typography
                  sx={{
                    typography: "code_sm",
                    color: isError ? "status.danger.fg" : "text.secondary",
                    wordBreak: "break-word",
                  }}
                >
                  {toolCall.result_preview}
                </Typography>
              </Box>
            )}
          </Stack>
        </Collapse>
      )}
    </Box>
  );
}

InlineToolCallRow.propTypes = {
  toolCall: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    status: PropTypes.string,
    latency_ms: PropTypes.number,
    args_preview: PropTypes.string,
    result_preview: PropTypes.string,
  }).isRequired,
};

function TranscriptBubble({ turn, speakerName, highlighted, bubbleRef }) {
  const isAgent = turn.role === LIVE_TURN_ROLE.AGENT;
  const isWorker = turn.role === LIVE_TURN_ROLE.WORKER;
  const isSystem = turn.role === LIVE_TURN_ROLE.SYSTEM;
  const alignRight = isAgent || isWorker;

  return (
    <Stack
      ref={bubbleRef}
      direction="row"
      data-testid={`call-transcript-turn-${turn.turn}`}
      sx={{
        justifyContent: isSystem
          ? "center"
          : alignRight
            ? "flex-end"
            : "flex-start",
      }}
    >
      <Box
        sx={{
          maxWidth: isSystem ? "88%" : "78%",
          px: 1.75,
          py: 1.125,
          borderRadius: 1,
          border: isSystem ? "1px dashed" : "1px solid",
          borderColor:
            turn.hasError || highlighted
              ? turn.hasError
                ? "status.danger.border"
                : "border.selected"
              : alignRight
                ? "status.discovery.border"
                : "divider",
          bgcolor: isSystem
            ? "background.neutral"
            : alignRight
              ? "status.discovery.bg"
              : "background.paper",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          flexWrap="wrap"
          sx={{ mb: 0.375 }}
        >
          <Typography
            sx={{
              typography: "s3",
              fontWeight: 600,
              color: alignRight ? "status.discovery.fg" : "text.secondary",
            }}
          >
            {speakerName}
          </Typography>
          <Typography
            sx={{
              typography: "s3",
              fontVariantNumeric: "tabular-nums",
              color: "text.tertiary",
            }}
          >
            {formatCallTime(turn.start)}
          </Typography>
          {turn.interrupted && (
            <Typography
              component="span"
              sx={{
                typography: "s3",
                fontWeight: 600,
                color: "status.warning.fg",
                bgcolor: "status.warning.bg",
                px: 0.75,
                borderRadius: 1,
              }}
            >
              {CALL_PLAYER_COPY.interruptedBadge}
            </Typography>
          )}
          {turn.truncated && (
            <Typography
              component="span"
              sx={{
                typography: "s3",
                color: "text.tertiary",
                bgcolor: "background.neutral",
                px: 0.75,
                borderRadius: 1,
              }}
            >
              {CALL_PLAYER_COPY.truncatedBadge}
            </Typography>
          )}
        </Stack>

        {turn.handoff && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            sx={{ mb: 0.5, color: "status.discovery.fg" }}
          >
            <Iconify icon="solar:transfer-horizontal-linear" width={13} />
            <Typography
              sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}
            >
              {CALL_PLAYER_COPY.handoffMarkerLabel(
                turn.handoff.from,
                turn.handoff.to,
              )}
            </Typography>
          </Stack>
        )}

        <Typography
          sx={{
            typography: "s1",
            color: isSystem ? "text.secondary" : "text.primary",
            fontStyle: isSystem ? "italic" : "normal",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          {turn.text}
        </Typography>

        {turn.toolCalls.length > 0 && (
          <Box>
            {turn.toolCalls.map((toolCall, toolIndex) => (
              <InlineToolCallRow
                key={toolCall?.id || `${turn.id}-tool-${toolIndex}`}
                toolCall={toolCall}
              />
            ))}
          </Box>
        )}
      </Box>
    </Stack>
  );
}

TranscriptBubble.propTypes = {
  turn: PropTypes.object.isRequired,
  speakerName: PropTypes.string.isRequired,
  highlighted: PropTypes.bool,
  bubbleRef: PropTypes.func,
};

function EndedReasonDivider({ endedReason, verdict }) {
  if (!endedReason?.text) return null;
  const color = endedReasonToneColor(endedReason, verdict);
  const content = (
    <Stack direction="row" alignItems="center" spacing={0.5} sx={{ color }}>
      <Iconify icon="solar:end-call-linear" width={14} />
      <Typography sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}>
        {endedReason.text}
      </Typography>
    </Stack>
  );

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ pt: 1.5 }}
      data-testid="call-ended-reason"
    >
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
      {endedReason.code ? (
        <Tooltip
          arrow
          title={CALL_PLAYER_COPY.endedReasonTooltip(endedReason.code)}
        >
          <Box component="span" sx={{ display: "inline-flex" }}>
            {content}
          </Box>
        </Tooltip>
      ) : (
        content
      )}
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
    </Stack>
  );
}

EndedReasonDivider.propTypes = {
  endedReason: PropTypes.shape({
    code: PropTypes.string,
    domain: PropTypes.string,
    text: PropTypes.string,
  }),
  verdict: PropTypes.string,
};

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
  const theme = useTheme();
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
  const queryClient = useContext(QueryClientContext);
  const [listenStatus, setListenStatus] = useState(LISTEN_LIVE_STATUS.IDLE);
  const [listenMuted, setListenMuted] = useState(false);
  const [listenExpiryTick, setListenExpiryTick] = useState(0);

  const refreshedExpiredListenRef = useRef(null);
  const lastExpiredListenRefreshAtRef = useRef(new Map());
  const clockAnchorRef = useRef({
    serverNowKey: null,
    serverMs: null,
    clientMs: null,
  });

  if (serverNow == null) {
    if (clockAnchorRef.current.serverNowKey !== null) {
      clockAnchorRef.current = {
        serverNowKey: null,
        serverMs: null,
        clientMs: null,
      };
    }
  } else if (serverNow !== clockAnchorRef.current.serverNowKey) {
    const parsedServerNowMs = parseIsoMs(serverNow);
    if (parsedServerNowMs != null) {
      clockAnchorRef.current = {
        serverNowKey: serverNow,
        serverMs: parsedServerNowMs,
        clientMs: Date.now(),
      };
    }
  }

  const getEstimatedServerNowMs = useCallback(
    () =>
      computeEstimatedServerNowMs({
        serverNow,
        anchorServerMs: clockAnchorRef.current.serverMs,
        anchorClientMs: clockAnchorRef.current.clientMs,
        clientNowMs: Date.now(),
      }),
    [serverNow],
  );
  const multitrackRef = useRef(null);
  const wavesurferCleanupRef = useRef(null);
  const listenSocketRef = useRef(null);
  const livekitClientRef = useRef(null);
  const audioContextRef = useRef(null);
  const audioGainRef = useRef(null);
  const listenMutedRef = useRef(false);
  const nextPcmTimeRef = useRef(0);
  const transcriptEndRef = useRef(null);
  const isNearBottomRef = useRef(true);
  const turnElementRefs = useRef(new Map());
  const focusSeekAnchorRef = useRef(null);

  const stopLiveListen = useCallback(() => {
    if (livekitClientRef.current) {
      const client = livekitClientRef.current;
      livekitClientRef.current = null;
      client.stop();
    }
    if (listenSocketRef.current) {
      const socket = listenSocketRef.current;
      listenSocketRef.current = null;
      socket.onopen = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
      try {
        socket.close();
      } catch {
        // Ignore already-closed WebSocket teardown errors.
      }
    }
    if (audioContextRef.current) {
      const audioContext = audioContextRef.current;
      audioContextRef.current = null;
      audioGainRef.current = null;
      nextPcmTimeRef.current = 0;
      try {
        audioContext.close();
      } catch {
        // Ignore AudioContext close errors.
      }
    }
    listenMutedRef.current = false;
    setListenMuted(false);
    setListenStatus(LISTEN_LIVE_STATUS.IDLE);
  }, []);

  useEffect(() => {
    playhead.set(0);
    setActiveMarkerId(null);
    setFocusedTurnId(null);
    focusSeekAnchorRef.current = null;
    isNearBottomRef.current = true;
    refreshedExpiredListenRef.current = null;
    multitrackRef.current = null;
    if (wavesurferCleanupRef.current) {
      wavesurferCleanupRef.current();
      wavesurferCleanupRef.current = null;
    }
    stopLiveListen();
  }, [trialKey, stopLiveListen, playhead]);

  useEffect(() => () => stopLiveListen(), [stopLiveListen]);

  useEffect(
    () => () => {
      if (wavesurferCleanupRef.current) {
        wavesurferCleanupRef.current();
        wavesurferCleanupRef.current = null;
      }
    },
    [],
  );

  const isRunTerminal = isTerminalLiveRunStatus(run?.status);
  const hasExplicitNonVapiAgent = Boolean(
    run?.agent &&
      run.agent.connector !== LIVE_AGENT_CONNECTOR.VAPI &&
      run.agent.provider !== LIVE_AGENT_CONNECTOR.VAPI,
  );
  const listenConfig = evidence?.listen ?? null;
  const rawListenMode =
    typeof listenConfig?.mode === "string" &&
    listenConfig.mode.trim().length > 0
      ? listenConfig.mode.trim().toLowerCase()
      : null;
  const rawListenUrl =
    typeof listenConfig?.url === "string" && listenConfig.url.trim().length > 0
      ? listenConfig.url.trim()
      : null;
  const rawLivekitUrl =
    typeof listenConfig?.livekit_url === "string" &&
    listenConfig.livekit_url.trim().length > 0
      ? listenConfig.livekit_url.trim()
      : null;
  const rawLivekitToken =
    typeof listenConfig?.livekit_token === "string" &&
    listenConfig.livekit_token.trim().length > 0
      ? listenConfig.livekit_token.trim()
      : null;

  const isLivekitListenReady = Boolean(
    rawListenMode === LISTEN_LIVE_MODE.LIVEKIT &&
      rawLivekitUrl &&
      rawLivekitToken,
  );
  const isVapiWsListenReady = Boolean(
    !hasExplicitNonVapiAgent &&
      (rawListenMode === null || rawListenMode === LISTEN_LIVE_MODE.VAPI_WS) &&
      rawListenUrl,
  );
  const activeListenMode = isLivekitListenReady
    ? LISTEN_LIVE_MODE.LIVEKIT
    : isVapiWsListenReady
      ? LISTEN_LIVE_MODE.VAPI_WS
      : null;

  const isListeningActive =
    listenStatus === LISTEN_LIVE_STATUS.LISTENING ||
    listenStatus === LISTEN_LIVE_STATUS.CONNECTING;

  const rawListenExpiresAt = listenConfig?.expires_at ?? null;
  const listenExpiresAtMs = parseListenExpiresAtMs(rawListenExpiresAt);
  const estimatedServerNowMs = getEstimatedServerNowMs();
  const isListenExpired =
    listenExpiryTick >= 0 &&
    isListenCapabilityExpiredAt(rawListenExpiresAt, estimatedServerNowMs);

  const canKeepListenSession = Boolean(
    isCallLive &&
      !isRunTerminal &&
      run?.listen_live?.supported !== false &&
      listenConfig?.available,
  );
  const canStartListenLive = Boolean(
    canKeepListenSession && !isListenExpired && activeListenMode !== null,
  );
  const isListenButtonEnabled = isListeningActive || canStartListenLive;

  const requestExpiredListenRefresh = useCallback(
    (expiredMarker) => {
      if (!queryClient || !isCallLive || isRunTerminal) return;
      const executionId = run?.test_execution_id;
      const callExecutionId = trial?.call_execution_id;
      if (!executionId || !callExecutionId) return;
      const refreshKey = `${trialKey}:${String(expiredMarker ?? "")}`;
      if (refreshedExpiredListenRef.current === refreshKey) return;
      const nowMs = Date.now();
      const lastRefreshMs = lastExpiredListenRefreshAtRef.current.get(trialKey);
      if (
        lastRefreshMs != null &&
        nowMs - lastRefreshMs < LISTEN_REFRESH_MIN_INTERVAL_MS
      ) {
        return;
      }
      refreshedExpiredListenRef.current = refreshKey;
      lastExpiredListenRefreshAtRef.current.set(trialKey, nowMs);
      queryClient.invalidateQueries({
        queryKey: liveTrialEvidenceKey(executionId, callExecutionId),
      });
    },
    [
      isCallLive,
      isRunTerminal,
      queryClient,
      run?.test_execution_id,
      trial?.call_execution_id,
      trialKey,
    ],
  );

  useEffect(() => {
    if (
      !isCallLive ||
      isRunTerminal ||
      !listenConfig?.available ||
      isListeningActive
    ) {
      return undefined;
    }
    if (isListenExpired) {
      requestExpiredListenRefresh(rawListenExpiresAt);
      return undefined;
    }
    if (listenExpiresAtMs === null || Number.isNaN(listenExpiresAtMs)) {
      return undefined;
    }
    const remainingMs = listenExpiresAtMs - getEstimatedServerNowMs();
    if (remainingMs <= 0) {
      setListenExpiryTick((tick) => tick + 1);
      requestExpiredListenRefresh(rawListenExpiresAt);
      return undefined;
    }
    const timeoutId = setTimeout(
      () => {
        setListenExpiryTick((tick) => tick + 1);
      },
      Math.min(remainingMs, MAX_LISTEN_EXPIRY_TIMEOUT_MS),
    );
    return () => clearTimeout(timeoutId);
  }, [
    getEstimatedServerNowMs,
    isCallLive,
    isListenExpired,
    isListeningActive,
    isRunTerminal,
    listenConfig?.available,
    listenExpiresAtMs,
    rawListenExpiresAt,
    requestExpiredListenRefresh,
  ]);

  useEffect(() => {
    if (
      !canKeepListenSession &&
      (listenSocketRef.current || livekitClientRef.current)
    ) {
      stopLiveListen();
    }
  }, [canKeepListenSession, stopLiveListen]);

  const toggleListenMute = useCallback(() => {
    const nextMuted = !listenMutedRef.current;
    listenMutedRef.current = nextMuted;
    setListenMuted(nextMuted);
    livekitClientRef.current?.setMuted(nextMuted);
    if (audioGainRef.current?.gain) {
      audioGainRef.current.gain.value = nextMuted ? 0 : 1;
    }
  }, []);

  const toggleListenLive = useCallback(() => {
    if (
      listenStatus === LISTEN_LIVE_STATUS.LISTENING ||
      listenStatus === LISTEN_LIVE_STATUS.CONNECTING
    ) {
      stopLiveListen();
      return;
    }
    if (!canStartListenLive || !activeListenMode) return;
    if (
      isListenCapabilityExpiredAt(
        rawListenExpiresAt,
        getEstimatedServerNowMs(),
      )
    ) {
      setListenExpiryTick((tick) => tick + 1);
      requestExpiredListenRefresh(rawListenExpiresAt);
      return;
    }

    if (activeListenMode === LISTEN_LIVE_MODE.LIVEKIT) {
      if (!rawLivekitUrl || !rawLivekitToken) return;
      setListenStatus(LISTEN_LIVE_STATUS.CONNECTING);
      const client = createLivekitListenClient({
        initialMuted: listenMutedRef.current,
        onConnected: () => {
          if (livekitClientRef.current !== client) return;
          setListenStatus(LISTEN_LIVE_STATUS.LISTENING);
        },
        onDisconnected: () => {
          if (livekitClientRef.current !== client) return;
          stopLiveListen();
          setListenStatus(LISTEN_LIVE_STATUS.ERROR);
        },
        onError: () => {
          if (livekitClientRef.current !== client) return;
          stopLiveListen();
          setListenStatus(LISTEN_LIVE_STATUS.ERROR);
        },
      });
      livekitClientRef.current = client;
      client.connect(rawLivekitUrl, rawLivekitToken);
      return;
    }

    if (!rawListenUrl) return;

    const WebSocketImpl =
      typeof window !== "undefined" ? window.WebSocket : undefined;
    const AudioContextImpl =
      typeof window !== "undefined"
        ? window.AudioContext || window.webkitAudioContext
        : undefined;
    if (
      typeof WebSocketImpl !== "function" ||
      typeof AudioContextImpl !== "function"
    ) {
      setListenStatus(LISTEN_LIVE_STATUS.ERROR);
      return;
    }

    let audioContext;
    let gainNode = null;
    try {
      audioContext = new AudioContextImpl({
        sampleRate: VAPI_PCM_SAMPLE_RATE,
      });
      if (typeof audioContext.createGain === "function") {
        gainNode = audioContext.createGain();
        gainNode.gain.value = listenMutedRef.current ? 0 : 1;
        gainNode.connect(audioContext.destination);
      }
    } catch {
      if (audioContext && typeof audioContext.close === "function") {
        try {
          audioContext.close();
        } catch {
          // Ignore AudioContext cleanup errors on failed setup.
        }
      }
      setListenStatus(LISTEN_LIVE_STATUS.ERROR);
      return;
    }

    setListenStatus(LISTEN_LIVE_STATUS.CONNECTING);
    let socket;
    try {
      socket = new WebSocketImpl(rawListenUrl);
    } catch {
      try {
        audioContext.close?.();
      } catch {
        // Ignore AudioContext close errors.
      }
      setListenStatus(LISTEN_LIVE_STATUS.ERROR);
      return;
    }

    audioContextRef.current = audioContext;
    audioGainRef.current = gainNode;
    nextPcmTimeRef.current = audioContext.currentTime ?? 0;
    socket.binaryType = "arraybuffer";
    listenSocketRef.current = socket;

    socket.onopen = () => {
      if (listenSocketRef.current !== socket) return;
      setListenStatus(LISTEN_LIVE_STATUS.LISTENING);
    };

    socket.onmessage = (event) => {
      if (listenSocketRef.current !== socket) return;
      const audioContext = audioContextRef.current;
      if (!audioContext || !(event.data instanceof ArrayBuffer)) return;
      try {
        const samples = decodeInt16PcmToFloat32(event.data);
        if (samples.length === 0) return;
        const audioBuffer = audioContext.createBuffer(
          1,
          samples.length,
          audioContext.sampleRate || VAPI_PCM_SAMPLE_RATE,
        );
        audioBuffer.copyToChannel(samples, 0);
        const sourceNode = audioContext.createBufferSource();
        sourceNode.buffer = audioBuffer;
        sourceNode.connect(audioGainRef.current || audioContext.destination);
        const startAt = Math.max(
          audioContext.currentTime,
          nextPcmTimeRef.current,
        );
        sourceNode.start(startAt);
        nextPcmTimeRef.current = startAt + audioBuffer.duration;
      } catch {
        // Ignore malformed PCM frames without logging capability URLs.
      }
    };

    socket.onerror = () => {
      if (listenSocketRef.current !== socket) return;
      stopLiveListen();
      setListenStatus(LISTEN_LIVE_STATUS.ERROR);
    };

    socket.onclose = () => {
      if (listenSocketRef.current !== socket) return;
      stopLiveListen();
    };
  }, [
    activeListenMode,
    canStartListenLive,
    getEstimatedServerNowMs,
    listenStatus,
    rawListenExpiresAt,
    rawListenUrl,
    rawLivekitToken,
    rawLivekitUrl,
    requestExpiredListenRefresh,
    stopLiveListen,
  ]);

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

  const recording = evidence?.recording ?? null;
  const hasSeparateTracks = Boolean(
    recording?.customer_url || recording?.assistant_url,
  );
  const stereoSourceUrl =
    isTrialFinal && !hasSeparateTracks && recording?.stereo_url
      ? recording.stereo_url
      : "";

  const {
    assistantUrl: stereoAssistantUrl,
    customerUrl: stereoCustomerUrl,
    assistantPeaks,
    customerPeaks,
    loading: stereoLoading,
    error: stereoError,
  } = useStereoChannels(
    stereoSourceUrl,
    false,
    run?.agent?.provider || run?.agent?.connector || null,
  );

  const agentColor =
    theme.palette.status?.discovery?.solid ?? theme.palette.primary.main;
  const infoColor = theme.palette.status?.info?.fg ?? theme.palette.info.main;
  const dangerColor =
    theme.palette.status?.danger?.fg ?? theme.palette.error.main;
  const warnColor =
    theme.palette.status?.warning?.solid ?? theme.palette.warning.main;
  const laneBackdropAlpha = theme.palette.mode === "dark" ? 0.12 : 0.05;

  const laneColors = useMemo(
    () => ({
      [LIVE_TURN_ROLE.AGENT]: agentColor,
      [LIVE_TURN_ROLE.CALLER]: alpha(theme.palette.text.secondary, 0.75),
      [LIVE_TURN_ROLE.WORKER]: alpha(agentColor, 0.65),
      [LIVE_TURN_ROLE.SYSTEM]: alpha(infoColor, 0.85),
    }),
    [agentColor, infoColor, theme.palette.text.secondary],
  );

  const markerColors = useMemo(
    () => ({
      [CALL_MARKER_KIND.FLAG]: dangerColor,
      [CALL_MARKER_KIND.CUTIN]: warnColor,
      [CALL_MARKER_KIND.PAUSE]: warnColor,
      [CALL_MARKER_KIND.TOOL]: agentColor,
      [CALL_MARKER_KIND.HANDOFF]: agentColor,
      [CALL_MARKER_KIND.RETURN]: theme.palette.text.secondary,
    }),
    [agentColor, dangerColor, theme.palette.text.secondary, warnColor],
  );

  const callerLaneLabel =
    timeline.lanes.find((lane) => lane.id === CALL_LANE_ID.CALLER)?.label ||
    CALL_PLAYER_COPY.defaultCallerLabel;
  const agentLaneLabel =
    timeline.lanes.find((lane) => lane.id === CALL_LANE_ID.AGENT)?.label ||
    CALL_PLAYER_COPY.defaultAgentLabel;

  const recordingTrackUrls = useMemo(() => {
    if (!isTrialFinal || !recording) return [];
    if (hasSeparateTracks) {
      return [
        {
          url: recording.customer_url,
          color: infoColor,
          name: callerLaneLabel,
        },
        {
          url: recording.assistant_url,
          color: agentColor,
          name: agentLaneLabel,
        },
      ].filter((track) => Boolean(track.url));
    }
    if (
      stereoSourceUrl &&
      !stereoError &&
      (stereoCustomerUrl || stereoAssistantUrl)
    ) {
      return [
        {
          url: stereoCustomerUrl,
          color: infoColor,
          name: callerLaneLabel,
          peaks: customerPeaks,
        },
        {
          url: stereoAssistantUrl,
          color: agentColor,
          name: agentLaneLabel,
          peaks: assistantPeaks,
        },
      ].filter((track) => Boolean(track.url));
    }
    const fallbackUrl = recording.combined_url || recording.stereo_url;
    if (fallbackUrl) {
      return [
        {
          url: fallbackUrl,
          color: agentColor,
          name: CALL_PLAYER_COPY.recordingTrackCombined,
        },
      ];
    }
    return [];
  }, [
    isTrialFinal,
    recording,
    hasSeparateTracks,
    stereoSourceUrl,
    stereoError,
    stereoCustomerUrl,
    stereoAssistantUrl,
    customerPeaks,
    assistantPeaks,
    infoColor,
    agentColor,
    callerLaneLabel,
    agentLaneLabel,
  ]);

  const recordingAudioUrls = useMemo(
    () =>
      recording
        ? {
            combined: recording.combined_url || "",
            stereo: recording.stereo_url || "",
            assistant: recording.assistant_url || "",
            customer: recording.customer_url || "",
          }
        : null,
    [recording],
  );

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

  // The turn itself, not the time: the player renders again only when it changes.
  const turnAtHead = useSyncExternalStore(playhead.subscribe, () =>
    findActiveTurnAtTime(
      timeline.turns,
      isCallLive ? timeline.total : playhead.get(),
    ),
  );
  const activeTurn =
    (focusedTurnId &&
      timeline.turns.find((turn) => turn.id === focusedTurnId)) ||
    turnAtHead;

  const spanSeconds = isCallLive
    ? Math.max(timeline.total, CALL_TIMELINE_LAYOUT.LIVE_MIN_SPAN_SECONDS)
    : Math.max(timeline.total, CALL_TIMELINE_LAYOUT.MIN_FINISHED_SPAN_SECONDS);

  const toX = (seconds) =>
    (Math.max(0, seconds) / spanSeconds) * CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH;

  const laneRows = useMemo(() => {
    let cursorY = CALL_TIMELINE_LAYOUT.TOP_PADDING;
    return timeline.lanes.map((lane) => {
      const row = {
        ...lane,
        y: cursorY,
        cy: cursorY + lane.height / 2,
      };
      cursorY += lane.height + CALL_TIMELINE_LAYOUT.LANE_GAP;
      return row;
    });
  }, [timeline.lanes]);

  const svgHeight =
    laneRows.length > 0
      ? laneRows[laneRows.length - 1].y +
        laneRows[laneRows.length - 1].height +
        CALL_TIMELINE_LAYOUT.LANE_GAP
      : CALL_TIMELINE_LAYOUT.TOP_PADDING +
        CALL_TIMELINE_LAYOUT.MAIN_LANE_HEIGHT * 2 +
        CALL_TIMELINE_LAYOUT.LANE_GAP * 2;
  const lanesBodyHeight = Math.max(
    0,
    svgHeight -
      CALL_TIMELINE_LAYOUT.LANE_GAP -
      CALL_TIMELINE_LAYOUT.TOP_PADDING,
  );

  const rowByLaneId = useMemo(
    () => new Map(laneRows.map((row) => [row.id, row])),
    [laneRows],
  );
  const hasInlineLabeledLanes = useMemo(
    () =>
      laneRows.some(
        (lane) =>
          lane.role === LIVE_TURN_ROLE.WORKER ||
          lane.role === LIVE_TURN_ROLE.SYSTEM,
      ),
    [laneRows],
  );

  const isListenExpiredReason =
    isListenExpired ||
    listenConfig?.reason === LIVE_LISTEN_UNAVAILABLE_REASON.EXPIRED;

  const listenTooltipTitle = isListeningActive
    ? CALL_PLAYER_COPY.listenLiveTooltipActive
    : !canStartListenLive
      ? isListenExpiredReason
        ? LISTEN_LIVE_EXPIRED_TOOLTIP
        : CALL_PLAYER_COPY.listenLiveTooltipUnavailable
      : CALL_PLAYER_COPY.listenLiveTooltipEnabled;

  const listenButtonLabel =
    listenStatus === LISTEN_LIVE_STATUS.CONNECTING
      ? CALL_PLAYER_COPY.connectingListenLabel
      : listenStatus === LISTEN_LIVE_STATUS.LISTENING
        ? CALL_PLAYER_COPY.listeningLabel
        : CALL_PLAYER_COPY.listenLiveLabel;

  const isPreparingStereo = Boolean(stereoSourceUrl) && stereoLoading;
  const showRecordingPlayer =
    isTrialFinal && (recordingTrackUrls.length > 0 || isPreparingStereo);
  const hasEndedReason = !isCallLive && Boolean(trial?.ended_reason?.text);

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
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          flexWrap="wrap"
          useFlexGap
          sx={{ px: 2.5, pt: 1.5 }}
        >
          {isCallLive && (
            <Stack direction="row" alignItems="center" spacing={0.5}>
              <Tooltip arrow title={listenTooltipTitle}>
                <Box component="span" sx={{ display: "inline-flex" }}>
                  <Button
                    data-testid="call-listen-live-button"
                    size="small"
                    variant="contained"
                    color={isListenButtonEnabled ? "primary" : "inherit"}
                    disabled={!isListenButtonEnabled}
                    onClick={toggleListenLive}
                    startIcon={
                      <Iconify
                        icon={
                          isListeningActive
                            ? "solar:stop-bold"
                            : canStartListenLive
                              ? "solar:headphones-round-sound-bold"
                              : "solar:headphones-round-sound-linear"
                        }
                        width={15}
                      />
                    }
                  >
                    {listenButtonLabel}
                  </Button>
                </Box>
              </Tooltip>
              {listenStatus === LISTEN_LIVE_STATUS.LISTENING && (
                <Tooltip
                  arrow
                  title={
                    listenMuted
                      ? CALL_PLAYER_COPY.unmuteListenLabel
                      : CALL_PLAYER_COPY.muteListenLabel
                  }
                >
                  <IconButton
                    data-testid="call-listen-mute-button"
                    size="small"
                    aria-label={
                      listenMuted
                        ? CALL_PLAYER_COPY.unmuteListenLabel
                        : CALL_PLAYER_COPY.muteListenLabel
                    }
                    aria-pressed={listenMuted}
                    onClick={toggleListenMute}
                    sx={{
                      border: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Iconify
                      icon={
                        listenMuted
                          ? "solar:volume-cross-linear"
                          : "solar:volume-loud-linear"
                      }
                      width={16}
                    />
                  </IconButton>
                </Tooltip>
              )}
            </Stack>
          )}

          <Typography
            data-testid="call-player-time"
            sx={{
              typography: "s3",
              fontVariantNumeric: "tabular-nums",
              color: "text.secondary",
            }}
          >
            {isCallLive ? (
              `${formatCallTime(timeline.total)} · ${CALL_PLAYER_COPY.liveStatusSuffix}`
            ) : (
              <>
                <PlaybackTime clock={playhead} />
                {` / ${formatCallTime(timeline.total)}`}
              </>
            )}
          </Typography>

          {listenStatus === LISTEN_LIVE_STATUS.ERROR && isCallLive && (
            <Typography sx={{ typography: "s3", color: "status.warning.fg" }}>
              {CALL_PLAYER_COPY.listenLiveStreamError}
            </Typography>
          )}

          {timeline.errorFlagCount > 0 && (
            <Typography
              component="span"
              data-testid="call-flag-count"
              sx={{
                typography: "s3",
                fontWeight: 600,
                color: "status.danger.fg",
                bgcolor: "status.danger.bg",
                px: 1,
                py: 0.25,
                borderRadius: 10,
              }}
            >
              {CALL_PLAYER_COPY.flagCountLabel(timeline.errorFlagCount)}
            </Typography>
          )}

          {!hasInlineLabeledLanes &&
            timeline.lanes
              .filter((lane) => lane.role !== LIVE_TURN_ROLE.WORKER)
              .map((lane) => (
              <Stack
                key={lane.id}
                direction="row"
                alignItems="center"
                spacing={0.5}
                sx={{ minWidth: 0 }}
              >
                <Box
                  sx={{
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    bgcolor: laneColors[lane.role],
                    flexShrink: 0,
                  }}
                />
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    maxWidth: 160,
                  }}
                >
                  {lane.label}
                </Typography>
              </Stack>
            ))}

          <Box sx={{ flex: 1 }} />

          {timeline.navigableFlags.length > 0 && (
            <Button
              data-testid="call-next-flag-button"
              size="small"
              color="inherit"
              variant="outlined"
              onClick={handleNextFlag}
            >
              {CALL_PLAYER_COPY.nextFlagLabel}
            </Button>
          )}
        </Stack>

        <Box
          sx={{
            px: 2.5,
            pt: 0.75,
            ...(hasInlineLabeledLanes
              ? { display: "flex", alignItems: "stretch", gap: 1 }
              : {}),
          }}
        >
          {hasInlineLabeledLanes && (
            <Box
              data-testid="call-timeline-lane-labels"
              sx={{ position: "relative", width: 120, flexShrink: 0 }}
            >
              {laneRows.map((lane) => (
                <Box
                  key={lane.id}
                  data-testid="call-lane-label"
                  data-lane-label-role={lane.role}
                  sx={{
                    position: "absolute",
                    left: 0,
                    right: 0,
                    top: `${(lane.y / svgHeight) * 100}%`,
                    height: `${(lane.height / svgHeight) * 100}%`,
                    display: "flex",
                    alignItems: "center",
                    gap: 0.5,
                    pr: 0.5,
                  }}
                >
                  <Box
                    sx={{
                      width: 6,
                      height: 6,
                      borderRadius: "50%",
                      bgcolor: laneColors[lane.role],
                      flexShrink: 0,
                    }}
                  />
                  <Typography
                    noWrap
                    title={lane.label}
                    sx={{
                      typography: "s3",
                      fontWeight:
                        lane.role === LIVE_TURN_ROLE.WORKER ? 600 : 500,
                      color: "text.secondary",
                      minWidth: 0,
                    }}
                  >
                    {lane.label}
                  </Typography>
                </Box>
              ))}
            </Box>
          )}
          <Box sx={{ flex: 1, minWidth: 0 }}>
          <svg
            data-testid="call-timeline-svg"
            viewBox={`0 0 ${CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH} ${svgHeight}`}
            style={{
              width: "100%",
              height: "auto",
              display: "block",
              cursor: isCallLive ? "default" : "pointer",
            }}
            role="img"
            aria-label={CALL_PLAYER_COPY.svgAriaLabel}
            onClick={handleTimelineClick}
          >
            {laneRows.map((lane) =>
              lane.role === LIVE_TURN_ROLE.WORKER ? (
                <g
                  key={lane.id}
                  data-lane-role={lane.role}
                  data-lane-name={lane.label}
                >
                  <rect
                    x="0"
                    y={lane.y}
                    width={CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH}
                    height={lane.height}
                    rx="4"
                    fill={alpha(theme.palette.text.secondary, laneBackdropAlpha)}
                  />
                  {lane.worker.start != null && lane.worker.end != null && (
                    <rect
                      x={toX(lane.worker.start)}
                      y={lane.cy - CALL_TIMELINE_LAYOUT.WORKER_BAR_HEIGHT / 2}
                      width={Math.max(
                        4,
                        toX(lane.worker.end) - toX(lane.worker.start),
                      )}
                      height={CALL_TIMELINE_LAYOUT.WORKER_BAR_HEIGHT}
                      rx="4"
                      fill={alpha(
                        lane.worker.hasError ? dangerColor : agentColor,
                        lane.worker.hasError ? 0.24 : 0.3,
                      )}
                    />
                  )}
                  {lane.worker.ticks.map((tick) => (
                    <circle
                      key={tick.id}
                      cx={toX(tick.at)}
                      cy={lane.cy}
                      r="3.5"
                      fill={tick.isError ? dangerColor : agentColor}
                    >
                      <title>{tick.label}</title>
                    </circle>
                  ))}
                  <title>{lane.label}</title>
                </g>
              ) : (
                <g key={lane.id} data-lane-role={lane.role}>
                  <rect
                    x="0"
                    y={lane.y}
                    width={CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH}
                    height={lane.height}
                    rx="4"
                    fill={alpha(
                      lane.role === LIVE_TURN_ROLE.AGENT
                        ? agentColor
                        : lane.role === LIVE_TURN_ROLE.SYSTEM
                          ? infoColor
                          : theme.palette.text.secondary,
                      laneBackdropAlpha,
                    )}
                  />
                  {timeline.turns
                    .filter((turn) => turn.laneId === lane.id)
                    .map((turn) => {
                      const startX = toX(turn.start);
                      const endX = Math.min(
                        CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH,
                        toX(turn.displayEnd),
                      );
                      const turnWidth = Math.max(
                        CALL_TIMELINE_LAYOUT.MIN_TURN_WIDTH,
                        endX - startX,
                      );
                      const clampedStartX = Math.max(
                        0,
                        Math.min(
                          startX,
                          CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH - turnWidth,
                        ),
                      );
                      const bars = buildTurnBars(turn, { turnWidth });
                      const slotWidth = turnWidth / bars.length;
                      const barWidth = Math.min(
                        slotWidth,
                        CALL_TIMELINE_LAYOUT.MAX_WAVEFORM_BAR_WIDTH,
                        Math.max(
                          CALL_TIMELINE_LAYOUT.MIN_WAVEFORM_BAR_WIDTH,
                          slotWidth *
                            CALL_TIMELINE_LAYOUT.WAVEFORM_BAR_WIDTH_RATIO,
                        ),
                      );
                      const slotInset = (slotWidth - barWidth) / 2;
                      return bars.map((barHeightRatio, barIndex) => {
                        const barX =
                          clampedStartX + barIndex * slotWidth + slotInset;
                        const barHeight = barHeightRatio * (lane.height - 8);
                        return (
                          <rect
                            key={`${turn.id}-${barIndex}`}
                            data-waveform-bar="true"
                            data-turn-id={turn.id}
                            x={barX}
                            y={lane.cy - barHeight / 2}
                            width={barWidth}
                            height={barHeight}
                            rx="1"
                            fill={
                              turn.hasError
                                ? dangerColor
                                : laneColors[lane.role]
                            }
                            opacity={turn.hasError ? 0.95 : 0.85}
                          />
                        );
                      });
                    })}
                  {lane.role === LIVE_TURN_ROLE.SYSTEM && (
                    <title>{lane.label}</title>
                  )}
                </g>
              ),
            )}

            {timeline.markers
              .filter((marker) => marker.kind === CALL_MARKER_KIND.PAUSE)
              .map((marker) => (
                <rect
                  key={marker.id}
                  x={toX(marker.at)}
                  y={CALL_TIMELINE_LAYOUT.TOP_PADDING}
                  width={Math.max(3, toX(marker.to) - toX(marker.at))}
                  height={lanesBodyHeight}
                  fill={alpha(markerColors[CALL_MARKER_KIND.PAUSE], 0.14)}
                >
                  <title>{marker.label}</title>
                </rect>
              ))}

            {timeline.markers
              .filter(
                (marker) =>
                  marker.kind === CALL_MARKER_KIND.HANDOFF ||
                  marker.kind === CALL_MARKER_KIND.RETURN,
              )
              .map((marker, markerIndex, allHandoffs) => {
                const offsetX =
                  6 *
                  allHandoffs
                    .slice(0, markerIndex)
                    .filter(
                      (earlier) =>
                        earlier.kind === marker.kind &&
                        Math.abs(earlier.at - marker.at) < 0.4,
                    ).length;
                const fromRow = rowByLaneId.get(marker.fromLaneId);
                const toRow = rowByLaneId.get(marker.toLaneId);
                if (!fromRow || !toRow || fromRow.id === toRow.id) return null;
                const downward = toRow.y > fromRow.y;
                const yStart = downward
                  ? fromRow.y + fromRow.height
                  : fromRow.y;
                const yTip = downward
                  ? toRow.cy - CALL_TIMELINE_LAYOUT.WORKER_BAR_HEIGHT / 2
                  : toRow.y + toRow.height;
                const direction = downward ? 1 : -1;
                const arrowColor = markerColors[marker.kind];
                const lineX = toX(marker.at) + offsetX;
                const isSelected = activeMarkerId === marker.id;
                return (
                  <g
                    key={marker.id}
                    data-testid="call-handoff-arrow"
                    data-handoff-kind={marker.kind}
                    data-active={isSelected ? "true" : "false"}
                    role="button"
                    tabIndex={0}
                    aria-label={marker.label}
                    onClick={(event) => {
                      event.stopPropagation();
                      handleSelectMarker(marker);
                    }}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        event.stopPropagation();
                        handleSelectMarker(marker);
                      }
                    }}
                    style={{ cursor: "pointer" }}
                  >
                    <line
                      x1={lineX}
                      x2={lineX}
                      y1={yStart}
                      y2={yTip - direction * 4}
                      stroke={arrowColor}
                      strokeWidth={isSelected ? "2.25" : "1.5"}
                      strokeDasharray={
                        marker.kind === CALL_MARKER_KIND.RETURN
                          ? "3 3"
                          : undefined
                      }
                    />
                    <path
                      d={`M${lineX} ${yTip} l-3.5 ${-direction * 6} h7 z`}
                      fill={arrowColor}
                    >
                      <title>{marker.label}</title>
                    </path>
                  </g>
                );
              })}

            {timeline.markers
              .filter(
                (marker) =>
                  marker.kind === CALL_MARKER_KIND.FLAG ||
                  marker.kind === CALL_MARKER_KIND.CUTIN ||
                  marker.kind === CALL_MARKER_KIND.TOOL,
              )
              .map((marker) => {
                const isToolDot = marker.kind === CALL_MARKER_KIND.TOOL;
                const ownerRow = marker.laneId
                  ? rowByLaneId.get(marker.laneId)
                  : rowByLaneId.get(CALL_LANE_ID.AGENT);
                if (isToolDot && ownerRow?.role === LIVE_TURN_ROLE.WORKER) {
                  return null;
                }
                const dotY = isToolDot
                  ? (ownerRow?.y ?? CALL_TIMELINE_LAYOUT.TOP_PADDING) +
                    (ownerRow?.height ??
                      CALL_TIMELINE_LAYOUT.MAIN_LANE_HEIGHT) +
                    2
                  : 9;
                const markerColor = markerColors[marker.kind];
                return (
                  <g key={marker.id}>
                    {!isToolDot && (
                      <line
                        x1={toX(marker.at)}
                        x2={toX(marker.at)}
                        y1={CALL_TIMELINE_LAYOUT.TOP_PADDING - 4}
                        y2={svgHeight - 4}
                        stroke={markerColor}
                        strokeWidth="1.5"
                        strokeDasharray="3 3"
                      />
                    )}
                    <circle
                      cx={toX(marker.at)}
                      cy={dotY}
                      r={isToolDot ? "3.5" : "5"}
                      fill={markerColor}
                    >
                      <title>{marker.label}</title>
                    </circle>
                  </g>
                );
              })}

            <CallPlayheadLine
              clock={playhead}
              liveSeconds={isCallLive ? timeline.total : null}
              toX={toX}
              y1={CALL_TIMELINE_LAYOUT.TOP_PADDING - 6}
              y2={svgHeight - 2}
              stroke={theme.palette.text.primary}
              strokeWidth="2"
            />
          </svg>
          </Box>
        </Box>

        {showRecordingPlayer && (
          <Box
            data-testid="call-recording-player"
            sx={{
              mx: 2.5,
              mt: 1,
              mb: 0.5,
              px: 1.5,
              py: 1,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.neutral",
            }}
          >
            {isPreparingStereo ? (
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="center"
                spacing={1.25}
                sx={{ py: 2 }}
              >
                <MemoizedBarsIcon />
                <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                  {CALL_PLAYER_COPY.recordingPreparingStereo}
                </Typography>
              </Stack>
            ) : (
              <MultiTrackAudioPlayer
                trackUrls={recordingTrackUrls}
                audioUrls={recordingAudioUrls}
                id={trial?.call_execution_id || trial?.scenario_key || "call"}
                height={CALL_TIMELINE_LAYOUT.RECORDING_TRACK_HEIGHT}
                allowDownload
                onInstance={handleRecordingInstance}
              />
            )}
          </Box>
        )}

        <Stack
          direction="row"
          alignItems="baseline"
          spacing={1.5}
          sx={{ px: 2.5, pb: 1.25, pt: 0.75 }}
        >
          <Typography
            data-testid="call-active-utterance"
            sx={{ typography: "s1", flex: 1, minWidth: 0 }}
            noWrap={!showTranscript}
          >
            {(isLoading || isFetching) &&
            !evidence &&
            timeline.turns.length === 0 ? (
              <Box component="span" sx={{ color: "text.tertiary" }}>
                {CALL_PLAYER_COPY.loadingEvidence}
              </Box>
            ) : isEvidenceError && timeline.turns.length === 0 ? (
              <Box component="span" sx={{ color: "status.danger.fg" }}>
                {CALL_PLAYER_COPY.evidenceErrorTitle}
              </Box>
            ) : activeTurn ? (
              <>
                <Box
                  component="span"
                  sx={{
                    fontWeight: 600,
                    color:
                      activeTurn.role === LIVE_TURN_ROLE.AGENT ||
                      activeTurn.role === LIVE_TURN_ROLE.WORKER
                        ? "status.discovery.fg"
                        : "text.secondary",
                    mr: 1,
                  }}
                >
                  {speakerDisplayName(activeTurn, timeline.lanes)}
                </Box>
                {activeTurn.text}
              </>
            ) : (
              <Box component="span" sx={{ color: "text.tertiary" }}>
                {isCallLive
                  ? CALL_PLAYER_COPY.waitingForCall
                  : CALL_PLAYER_COPY.recordingUnavailable}
              </Box>
            )}
          </Typography>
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
            <Box data-testid="call-evidence-error" sx={{ p: 2.5 }}>
              <Alert severity="error">
                <Stack spacing={1} alignItems="flex-start">
                  <Box>
                    <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                      {CALL_PLAYER_COPY.evidenceErrorTitle}
                    </Typography>
                    <Typography sx={{ typography: "s3", mt: 0.25 }}>
                      {CALL_PLAYER_COPY.evidenceErrorBody}
                    </Typography>
                  </Box>
                  {onRetryEvidence && (
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      disabled={isFetching}
                      onClick={onRetryEvidence}
                      data-testid="call-evidence-retry"
                    >
                      {isFetching
                        ? CALL_PLAYER_COPY.retryingLabel
                        : CALL_PLAYER_COPY.retryLabel}
                    </Button>
                  )}
                </Stack>
              </Alert>
            </Box>
          ) : showTranscript ? (
            <Box data-testid="call-transcript-panel" sx={{ p: 2.5 }}>
              {timeline.turns.length === 0 ? (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {CALL_PLAYER_COPY.transcriptEmpty}
                </Typography>
              ) : (
                <Stack spacing={1.5}>
                  {timeline.turns.map((turn) => (
                    <TranscriptBubble
                      key={turn.id}
                      turn={turn}
                      speakerName={speakerDisplayName(turn, timeline.lanes)}
                      highlighted={focusedTurnId === turn.id}
                      bubbleRef={(node) => {
                        if (node) {
                          turnElementRefs.current.set(turn.id, node);
                        } else {
                          turnElementRefs.current.delete(turn.id);
                        }
                      }}
                    />
                  ))}
                  <Box ref={transcriptEndRef} />
                </Stack>
              )}
              {hasEndedReason && (
                <EndedReasonDivider
                  endedReason={trial.ended_reason}
                  verdict={trial.verdict}
                />
              )}
              {after}
            </Box>
          ) : (
            <Box data-testid="call-moments-panel" sx={{ p: 2.5 }}>
              <Typography
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "text.tertiary",
                  mb: 0.75,
                }}
              >
                {CALL_PLAYER_COPY.momentsHeading}
              </Typography>
              {timeline.markers.length === 0 ? (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {CALL_PLAYER_COPY.momentsEmpty}
                </Typography>
              ) : (
                <Stack spacing={0.25}>
                  {timeline.markers.map((marker) => {
                    const isSelected = activeMarkerId === marker.id;
                    const previewText =
                      marker.kind === CALL_MARKER_KIND.HANDOFF ||
                      marker.kind === CALL_MARKER_KIND.RETURN
                        ? marker.reason || ""
                        : marker.kind === CALL_MARKER_KIND.PAUSE ||
                            marker.kind === CALL_MARKER_KIND.CUTIN
                          ? marker.textPreview || ""
                          : "";
                    const showPreview = Boolean(previewText);
                    return (
                      <Stack
                        key={marker.id}
                        data-testid={`call-moment-${marker.kind}`}
                        data-active={isSelected ? "true" : "false"}
                        direction="row"
                        alignItems="baseline"
                        spacing={1.25}
                        role="button"
                        tabIndex={0}
                        onClick={() => handleSelectMarker(marker)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter" || event.key === " ") {
                            event.preventDefault();
                            handleSelectMarker(marker);
                          }
                        }}
                        sx={{
                          py: 0.875,
                          px: 1,
                          borderRadius: 1,
                          cursor: "pointer",
                          bgcolor: isSelected ? "action.selected" : undefined,
                          "&:hover": { bgcolor: "action.hover" },
                        }}
                      >
                        <Box
                          sx={{
                            width: 8,
                            height: 8,
                            borderRadius: "50%",
                            bgcolor: markerColors[marker.kind],
                            flexShrink: 0,
                            alignSelf: "center",
                          }}
                        />
                        <Typography
                          sx={{
                            typography: "s3",
                            color: "text.tertiary",
                            fontVariantNumeric: "tabular-nums",
                            width: 36,
                            flexShrink: 0,
                          }}
                        >
                          {formatCallTime(marker.at)}
                        </Typography>
                        <Typography
                          sx={{
                            typography: "s1",
                            fontWeight: 600,
                            color:
                              marker.kind === CALL_MARKER_KIND.FLAG
                                ? "status.danger.fg"
                                : "text.primary",
                            flexShrink: 0,
                          }}
                        >
                          {marker.label}
                        </Typography>
                        {showPreview && (
                          <Typography
                            noWrap
                            sx={{
                              typography: "s3",
                              color: "text.secondary",
                              minWidth: 0,
                            }}
                          >
                            {previewText}
                          </Typography>
                        )}
                      </Stack>
                    );
                  })}
                </Stack>
              )}
              {hasEndedReason && (
                <EndedReasonDivider
                  endedReason={trial.ended_reason}
                  verdict={trial.verdict}
                />
              )}
              {after}
            </Box>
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
