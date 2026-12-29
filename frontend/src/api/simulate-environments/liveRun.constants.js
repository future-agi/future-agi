export const LIVE_RUN_STATUS = Object.freeze({
  QUEUED: "queued",
  RUNNING: "running",
  STOP_REQUESTED: "stop_requested",
  STOPPED: "stopped",
  STOP_UNCONFIRMED: "stop_unconfirmed",
  CLEANUP_FAILED: "cleanup_failed",
  COMPLETED: "completed",
  FAILED: "failed",
  INTERRUPTED: "interrupted",
});

export const TERMINAL_LIVE_RUN_STATUSES = new Set([
  LIVE_RUN_STATUS.STOPPED,
  LIVE_RUN_STATUS.STOP_UNCONFIRMED,
  LIVE_RUN_STATUS.CLEANUP_FAILED,
  LIVE_RUN_STATUS.COMPLETED,
  LIVE_RUN_STATUS.FAILED,
  LIVE_RUN_STATUS.INTERRUPTED,
]);

export const LIVE_TRIAL_STATE = Object.freeze({
  QUEUED: "queued",
  RUNNING: "running",
  GRADING: "grading",
  DONE: "done",
  INTERRUPTED: "interrupted",
  NOT_STARTED: "not_started",
});

export const FINAL_LIVE_TRIAL_STATES = new Set([
  LIVE_TRIAL_STATE.DONE,
  LIVE_TRIAL_STATE.INTERRUPTED,
  LIVE_TRIAL_STATE.NOT_STARTED,
]);

export const LIVE_TRIAL_VERDICT = Object.freeze({
  PASSED: "passed",
  FAILED: "failed",
  UNMEASURED: "unmeasured",
});

export const LIVE_AGENT_STAGE_TYPE = Object.freeze({
  CALL: "call",
  CHAT: "chat",
  TOOL_LOG: "tool_log",
});

export const LIVE_TURN_ROLE = Object.freeze({
  CALLER: "caller",
  USER: "user",
  AGENT: "agent",
  WORKER: "worker",
  SYSTEM: "system",
});

export const VOICE_NON_AGENT_TURN_ROLES = new Set([
  LIVE_TURN_ROLE.CALLER,
  LIVE_TURN_ROLE.USER,
  LIVE_TURN_ROLE.SYSTEM,
]);

export const LIVE_EVAL_STATUS = Object.freeze({
  SUCCEEDED: "succeeded",
  PENDING: "pending",
  FAILED: "failed",
  ERROR: "error",
  TIMED_OUT: "timed_out",
  SKIPPED: "skipped",
});

export const LIVE_LISTEN_UNAVAILABLE_REASON = Object.freeze({
  PROVIDER_UNSUPPORTED: "provider_unsupported",
  NOT_CONNECTED: "not_connected",
  CALL_ENDED: "call_ended",
  EXPIRED: "expired",
  UNAVAILABLE: "unavailable",
});

export const LIVE_VIEW_EVENT_TYPE = Object.freeze({
  STAGE_CHANGED: "stage_changed",
  PARALLELISM_DEGRADED: "parallelism_degraded",
  WORLD_UNHEALTHY: "world_unhealthy",
  SCENARIO_STARTED: "scenario_started",
  SCENARIO_RETRIED: "scenario_retried",
  CALL_CONNECTED: "call_connected",
  HEARTBEAT: "heartbeat",
  SCENARIO_TURN: "scenario_turn",
  SCENARIO_GRADING: "scenario_grading",
  PROVIDER_PAUSED: "provider_paused",
  PROVIDER_RESUMED: "provider_resumed",
  CALL_MONITOR: "call_monitor",
  TERMINAL: "terminal",
});

export const LIVE_WS_FRAME_TYPE = Object.freeze({
  EVENT: "event",
  RESYNC: "resync",
});

export const LIVE_SOCKET_STATUS = Object.freeze({
  IDLE: "idle",
  CONNECTING: "connecting",
  CONNECTED: "connected",
  RECONNECTING: "reconnecting",
  DISCONNECTED: "disconnected",
  AUTH_ERROR: "auth_error",
});

export const LIVE_WS_AUTH_CLOSE_CODES = new Set([4001, 4002, 4401, 4403, 1008]);

export const LIVE_POLL_INTERVAL_MS = 3000;
export const LIVE_EVENTS_DEFAULT_LIMIT = 200;
export const LIVE_EVENTS_MAX_PAGES = 25;
export const LIVE_WS_INITIAL_RETRY_MS = 1000;
export const LIVE_WS_MAX_RETRY_MS = 30000;

export const isTerminalLiveRunStatus = (status) =>
  TERMINAL_LIVE_RUN_STATUSES.has(status);

export function formatTrialAttemptLabel(trialIndex, attemptNumber) {
  if (trialIndex == null) return null;
  if (
    typeof attemptNumber === "number" &&
    Number.isFinite(attemptNumber) &&
    attemptNumber > 1
  ) {
    return `Trial ${trialIndex} · attempt ${Math.floor(attemptNumber)}`;
  }
  return `Trial ${trialIndex}`;
}
