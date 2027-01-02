export const LIVE_TURN_ROLE = Object.freeze({
  CALLER: "caller",
  AGENT: "agent",
  WORKER: "worker",
  SYSTEM: "system",
});

export const LIVE_TOOL_CALL_STATUS = Object.freeze({
  PENDING: "pending",
  OK: "ok",
  ERROR: "error",
});

export const CALL_MARKER_KIND = Object.freeze({
  FLAG: "flag",
  PAUSE: "pause",
  CUTIN: "cutin",
  TOOL: "tool",
  HANDOFF: "handoff",
  RETURN: "return",
});

export const NAVIGABLE_CALL_MARKER_KINDS = new Set([
  CALL_MARKER_KIND.FLAG,
  CALL_MARKER_KIND.PAUSE,
  CALL_MARKER_KIND.CUTIN,
]);

export const LISTEN_LIVE_STATUS = Object.freeze({
  IDLE: "idle",
  CONNECTING: "connecting",
  LISTENING: "listening",
  ERROR: "error",
});

export const LISTEN_LIVE_MODE = Object.freeze({
  VAPI_WS: "vapi_ws",
  LIVEKIT: "livekit",
});

export const NORMAL_ENDED_REASON_CODES = new Set([
  "simulator-ended-call",
  "assistant-ended-call",
  "assistant-forwarded-call",
]);

export const CALL_FAILURE_DOMAIN = Object.freeze({
  AGENT: "agent",
  SIMULATOR: "simulator",
  ENVIRONMENT: "environment",
  CONNECTIVITY: "connectivity",
  INFRASTRUCTURE: "infrastructure",
  GRADING: "grading",
  PLATFORM_SYNC: "platform_sync",
  ARTIFACT: "artifact",
});

export const CALL_TIMELINE_LAYOUT = Object.freeze({
  VIEWBOX_WIDTH: 1000,
  TOP_PADDING: 22,
  MAIN_LANE_HEIGHT: 56,
  WORKER_LANE_HEIGHT: 44,
  LANE_GAP: 6,
  WORKER_BAR_HEIGHT: 20,
  LIVE_MIN_SPAN_SECONDS: 40,
  MIN_FINISHED_SPAN_SECONDS: 1,
  LONG_PAUSE_THRESHOLD_SECONDS: 2.5,
  OVERLAP_CUTIN_THRESHOLD_SECONDS: 0.15,
  BARS_PER_SECOND: 6,
  MIN_BARS_PER_TURN: 3,
  WAVEFORM_BAR_PITCH: 4.2,
  WAVEFORM_BAR_WIDTH_RATIO: 0.62,
  MIN_WAVEFORM_BAR_WIDTH: 1.6,
  MAX_WAVEFORM_BAR_WIDTH: 3,
  MIN_TURN_WIDTH: 4,
  MIN_TURN_DISPLAY_SECONDS: 0.35,
  FALLBACK_CHARS_PER_SECOND: 16,
  MIN_FALLBACK_DURATION_SECONDS: 1.2,
  MAX_FALLBACK_DURATION_SECONDS: 6,
  FLAG_SEEK_LEAD_SECONDS: 0.3,
  RECORDING_TRACK_HEIGHT: 48,
});

export const CALL_LANE_ID = Object.freeze({
  CALLER: "lane-caller",
  AGENT: "lane-agent",
  SYSTEM: "lane-system",
  worker: (participantName) => `lane-worker-${participantName}`,
});

export const CALL_PLAYER_COPY = Object.freeze({
  defaultCallerLabel: "Caller",
  defaultAgentLabel: "Your agent",
  defaultWorkerLabel: "Worker",
  defaultSystemLabel: "System",
  versionedAgentLabel: (agentLabel) => `Your agent ${agentLabel}`,
  liveStatusSuffix: "live",
  listenLiveLabel: "Listen live",
  listeningLabel: "Stop listening",
  connectingListenLabel: "Connecting...",
  listenLiveTooltipEnabled: "Listen live to this call",
  listenLiveTooltipActive: "Stop live audio",
  listenLiveTooltipUnavailable: "Plays when the call ends",
  listenLiveStreamError: "Live audio connection ended",
  muteListenLabel: "Mute live audio",
  unmuteListenLabel: "Unmute live audio",
  nextFlagLabel: "Next flag",
  showTranscriptLabel: "Show transcript",
  hideTranscriptLabel: "Hide transcript",
  momentsHeading: "Moments",
  momentsEmpty: "Nothing flagged so far.",
  waitingForCall: "Waiting for the call",
  loadingEvidence: "Loading call evidence...",
  recordingUnavailable: "No audio recording attached for this call.",
  evidenceErrorTitle: "Couldn't load call transcript",
  evidenceErrorBody:
    "The call transcript and moments couldn't be loaded for this trial.",
  retryLabel: "Try again",
  retryingLabel: "Retrying…",
  recordingHeading: "Call recording",
  recordingTrackCombined: "Call recording",
  recordingPreparingStereo: "Preparing stereo tracks...",
  transcriptEmpty: "No turns recorded yet.",
  interruptedBadge: "Interrupted",
  truncatedBadge: "Truncated",
  toolStatusPending: "running",
  toolStatusOk: "ok",
  toolStatusError: "failed",
  toolArgsLabel: "Arguments",
  toolResultLabel: "Result",
  svgAriaLabel: "Call timeline lanes by speaker with event markers",
  endedReasonTooltip: (code) => `Reported by the pipeline as "${code}"`,
  flagCountLabel: (count) => (count === 1 ? "1 flag" : `${count} flags`),
  pauseMarkerLabel: (seconds) =>
    `${seconds.toFixed(1)} s pause before the agent answered`,
  cutinMarkerLabel: "Caller spoke over the agent",
  handoffMarkerLabel: (from, to) => `${from} → ${to}`,
  toolMarkerLabel: (name, status, latencyMs) => {
    const latencySuffix =
      typeof latencyMs === "number" && Number.isFinite(latencyMs)
        ? ` · ${Math.round(latencyMs)} ms`
        : "";
    if (status === LIVE_TOOL_CALL_STATUS.ERROR) {
      return `${name} failed${latencySuffix}`;
    }
    if (status === LIVE_TOOL_CALL_STATUS.PENDING) {
      return `${name} · running`;
    }
    return `${name}${latencySuffix}`;
  },
});
