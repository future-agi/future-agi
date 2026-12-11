export const LIVE_STAGE_TYPE = Object.freeze({
  CALL: "call",
  CHAT: "chat",
  TOOL_LOG: "tool_log",
});

export const LIVE_AGENT_CONNECTOR = Object.freeze({
  LIVEKIT: "livekit",
  VAPI: "vapi",
  RETELL: "retell",
  RETELL_CHAT: "retell_chat",
  PHONE: "phone",
  AUTO: "auto",
  HOSTED_AGENT: "hosted_agent",
  MCP_CLIENT: "mcp_client",
  REMOTE: "remote",
  GITHUB: "github",
  ARCHIVE: "archive",
});

export const CONNECTOR_STAGE_MAP = Object.freeze({
  [LIVE_AGENT_CONNECTOR.VAPI]: LIVE_STAGE_TYPE.CALL,
  [LIVE_AGENT_CONNECTOR.RETELL]: LIVE_STAGE_TYPE.CALL,
  [LIVE_AGENT_CONNECTOR.LIVEKIT]: LIVE_STAGE_TYPE.CALL,
  [LIVE_AGENT_CONNECTOR.PHONE]: LIVE_STAGE_TYPE.CALL,
  [LIVE_AGENT_CONNECTOR.GITHUB]: LIVE_STAGE_TYPE.CHAT,
  [LIVE_AGENT_CONNECTOR.ARCHIVE]: LIVE_STAGE_TYPE.CHAT,
  [LIVE_AGENT_CONNECTOR.REMOTE]: LIVE_STAGE_TYPE.CHAT,
  [LIVE_AGENT_CONNECTOR.HOSTED_AGENT]: LIVE_STAGE_TYPE.CHAT,
  [LIVE_AGENT_CONNECTOR.RETELL_CHAT]: LIVE_STAGE_TYPE.CHAT,
  [LIVE_AGENT_CONNECTOR.MCP_CLIENT]: LIVE_STAGE_TYPE.TOOL_LOG,
});

export const FALLBACK_STAGE_TYPE = LIVE_STAGE_TYPE.CHAT;

export const STAGE_REGISTRY_COPY = Object.freeze({
  stageLabel: Object.freeze({
    [LIVE_STAGE_TYPE.CALL]: "Call player",
    [LIVE_STAGE_TYPE.CHAT]: "Chat thread",
    [LIVE_STAGE_TYPE.TOOL_LOG]: "Tool-call log",
  }),
  stagePendingNotice: (stageLabel) => `${stageLabel} is not available yet.`,
  fallbackNoteDefault:
    "This agent type doesn't have a dedicated live view yet — showing the chat thread instead.",
  fallbackNoteForStage: (stageIdentifier) =>
    `No dedicated live view for "${stageIdentifier}" yet — showing the chat thread instead.`,
});
