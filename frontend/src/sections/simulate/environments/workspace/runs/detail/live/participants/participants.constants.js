export const LIVE_PARTICIPANT_ROLE = Object.freeze({
  CALLER: "caller",
  COORDINATOR: "coordinator",
  WORKER: "worker",
});

export const LIVE_PARTICIPANT_STATE = Object.freeze({
  IDLE: "idle",
  SPEAKING: "speaking",
  WAITING: "waiting",
  WORKING: "working",
  DONE: "done",
  ERROR: "error",
});

export const LIVE_PARTICIPANT_STRIP_VARIANT = Object.freeze({
  FULL: "full",
  COMPACT: "compact",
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

export const LIVE_PARTICIPANT_STATE_META = Object.freeze({
  [LIVE_PARTICIPANT_STATE.IDLE]: Object.freeze({
    label: "Idle",
    role: "neutral",
  }),
  [LIVE_PARTICIPANT_STATE.SPEAKING]: Object.freeze({
    label: "Speaking",
    role: "info",
  }),
  [LIVE_PARTICIPANT_STATE.WAITING]: Object.freeze({
    label: "Waiting",
    role: "warning",
  }),
  [LIVE_PARTICIPANT_STATE.WORKING]: Object.freeze({
    label: "Working",
    role: "discovery",
  }),
  [LIVE_PARTICIPANT_STATE.DONE]: Object.freeze({
    label: "Done",
    role: "success",
  }),
  [LIVE_PARTICIPANT_STATE.ERROR]: Object.freeze({
    label: "Error",
    role: "danger",
  }),
});

export const LIVE_PARTICIPANT_CHANNEL_LABELS = Object.freeze({
  voice: "Voice",
  phone: "Phone",
  chat: "Chat",
  chat_message: "Chat",
  audio_mix: "Audio",
  email: "Email",
  sms: "SMS",
  web: "Web",
  api: "API",
  mcp: "MCP",
});

export const LIVE_PARTICIPANT_CHANNEL_ICONS = Object.freeze({
  voice: "solar:phone-linear",
  phone: "solar:phone-linear",
  audio_mix: "solar:microphone-linear",
  chat: "solar:chat-round-dots-linear",
  chat_message: "solar:chat-round-dots-linear",
  email: "solar:letter-linear",
  sms: "solar:chat-line-linear",
  web: "solar:globe-linear",
  api: "solar:code-linear",
  mcp: "solar:widget-linear",
});

export const LIVE_PARTICIPANTS_LAYOUT = Object.freeze({
  ARC_VIEWBOX_UNIT: 100,
  ARC_SVG_HEIGHT: 44,
  ARC_BASE_Y: 38,
  ARC_MIN_PEAK_Y: 8,
  ARC_STEP_OFFSET_Y: 7,
  NODE_MIN_WIDTH: 116,
});

export const LIVE_PARTICIPANTS_COPY = Object.freeze({
  stripHeading: "Participants",
  defaultCallerName: "Caller",
  defaultCoordinatorName: "Coordinator",
  defaultWorkerName: "Worker",
  roleLabel: Object.freeze({
    [LIVE_PARTICIPANT_ROLE.CALLER]: "Caller",
    [LIVE_PARTICIPANT_ROLE.COORDINATOR]: "Coordinator",
    [LIVE_PARTICIPANT_ROLE.WORKER]: "Worker",
  }),
  liveStatusLabel: "Live",
  endedStatusLabel: "Ended",
  showSequenceLabel: "Sequence diagram",
  hideSequenceLabel: "Hide sequence",
  showAllLabel: "Show all",
  sequenceEmptyNotice:
    "Sequence steps appear here as participants exchange turns and hand-offs.",
  workerCount: (count) => (count === 1 ? "1 worker" : `${count} workers`),
  handoffCount: (count) => (count === 1 ? "1 hand-off" : `${count} hand-offs`),
  turnCount: (count) => (count === 1 ? "1 turn" : `${count} turns`),
  handoffArrowLabel: (fromName, toName) => `${fromName} → ${toName}`,
  handoffSummaryLabel: (fromName, toName, reason) =>
    reason ? `${fromName} → ${toName} · ${reason}` : `${fromName} → ${toName}`,
  filterActiveLabel: (participantName, shownCount, totalCount) =>
    `Showing ${participantName} · ${shownCount} of ${totalCount} ${totalCount === 1 ? "turn" : "turns"}`,
  nodeAriaLabel: (name, roleLabel, stateLabel, isSelected) =>
    `${name} (${roleLabel}, ${stateLabel})${isSelected ? " — filtered, click to show all" : " — click to filter turns"}`,
  stripAriaLabel: "Multi-agent participants strip and live hand-offs",
  handoffArcsAriaLabel: "Participant hand-off arrows",
});
