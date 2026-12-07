export const CHAT_TRANSCRIPT_VARIANT = Object.freeze({
  LIST: "list",
  THREAD: "thread",
});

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

export const FAILURE_NON_AGENT_DOMAINS = new Set([
  "connectivity",
  "infrastructure",
  "environment",
  "simulator",
  "grading",
  "platform_sync",
  "artifact",
]);

export const TOOL_CALL_STATUS_DOT_COLOR = Object.freeze({
  [LIVE_TOOL_CALL_STATUS.OK]: "status.success.solid",
  [LIVE_TOOL_CALL_STATUS.PENDING]: "status.info.solid",
  [LIVE_TOOL_CALL_STATUS.ERROR]: "status.danger.solid",
});

export const NEAR_BOTTOM_THRESHOLD_PX = 48;

export const THREAD_VIEW_COPY = Object.freeze({
  defaultLeadLabel: "Conversation",
  roleLabel: Object.freeze({
    [LIVE_TURN_ROLE.CALLER]: "Caller",
    [LIVE_TURN_ROLE.AGENT]: "Agent",
    [LIVE_TURN_ROLE.WORKER]: "Worker",
    [LIVE_TURN_ROLE.SYSTEM]: "System",
  }),
  toolStatusLabel: Object.freeze({
    [LIVE_TOOL_CALL_STATUS.PENDING]: "Running",
    [LIVE_TOOL_CALL_STATUS.OK]: "OK",
    [LIVE_TOOL_CALL_STATUS.ERROR]: "Error",
  }),
  liveStateLabel: "Live",
  gradingStateLabel: "Grading",
  closedStateLabel: "Closed",
  failedHereLabel: "Failed here",
  nextFlagButton: "Next flag",
  flagCount: (count) => (count === 1 ? "1 flag" : `${count} flags`),
  turnCount: (turnCount, toolCount) => {
    const turnText = `${turnCount} ${turnCount === 1 ? "turn" : "turns"}`;
    if (!toolCount) return turnText;
    return `${turnText} · ${toolCount} ${toolCount === 1 ? "tool" : "tools"}`;
  },
  latencyMs: (milliseconds) => `${milliseconds} ms`,
  toolCallAriaLabel: (toolName, statusLabel) => `${toolName} (${statusLabel})`,
  toolArgsLabel: "Arguments",
  toolResultLabel: "Tool result",
  toolNoArgsPlaceholder: "No arguments",
  toolPendingResultPlaceholder: "Waiting for tool result…",
  toolEmptyResultPlaceholder: "No result preview",
  truncatedNotice: "Truncated to stay within live payload limits",
  interruptedLabel: "Interrupted",
  coordinatorBadge: "Coordinator",
  workerBadge: "Worker",
  handoffLabel: (fromParticipant, toParticipant, reason = null) => {
    const baseLabel = `Handed off from ${fromParticipant} to ${toParticipant}`;
    return reason ? `${baseLabel} · ${reason}` : baseLabel;
  },
  loadingLabel: "Loading…",
  loadingTitle: "Loading conversation…",
  loadingAriaLabel: "Loading conversation transcript",
  emptyLiveTitle: "Waiting for the first message…",
  emptyLiveBody: "Turns and tool calls appear here as the conversation runs.",
  emptySettledTitle: "No messages captured for this conversation.",
  emptySettledBody: "No transcript turns were recorded for this trial.",
  evidenceErrorTitle: "Couldn't load conversation",
  evidenceErrorBody:
    "The conversation transcript couldn't be loaded for this trial.",
  retryLabel: "Try again",
  retryingLabel: "Retrying…",
  conversationEndedDefault: "Conversation ended",
  endedReasonTooltip: (code) => `Reported as “${code}”`,
});
