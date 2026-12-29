export const LIVE_TOOL_CALL_STATUS = Object.freeze({
  PENDING: "pending",
  OK: "ok",
  ERROR: "error",
});

export const TOOL_LOG_STATUS_DOT_TOKEN = Object.freeze({
  [LIVE_TOOL_CALL_STATUS.OK]: "status.success.solid",
  [LIVE_TOOL_CALL_STATUS.ERROR]: "status.danger.solid",
  [LIVE_TOOL_CALL_STATUS.PENDING]: "status.discovery.solid",
});

export const TOOL_LOG_MONO_FONT =
  "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace";

export const TOOL_LOG_GRID_COLUMNS =
  "28px minmax(120px, 180px) minmax(0, 1fr) 20px 76px 20px";

export const TOOL_LOG_COPY = Object.freeze({
  columns: Object.freeze({
    index: "#",
    tool: "Tool",
    arguments: "Arguments",
    status: "Status",
    time: "Time",
  }),
  statusLabel: Object.freeze({
    [LIVE_TOOL_CALL_STATUS.OK]: "OK",
    [LIVE_TOOL_CALL_STATUS.ERROR]: "Error",
    [LIVE_TOOL_CALL_STATUS.PENDING]: "Pending",
  }),
  liveBadge: "Live",
  errorsOnlyButton: "Errors only",
  pendingTime: "running",
  emptyTime: "—",
  emptyPreview: "—",
  unnamedTool: "Unnamed tool",
  zeroDuration: "0 ms",
  headerSummary: (count, durationText) =>
    `${count} ${count === 1 ? "call" : "calls"} · ${durationText}`,
  errorCount: (count) => `${count} ${count === 1 ? "error" : "errors"}`,
  inspector: Object.freeze({
    argumentsLabel: "Arguments",
    resultLabel: "Result",
    emptyArguments: "No arguments",
    emptyResult: "No result returned",
    pendingResult: "Waiting for result…",
    truncatedNote: "Preview truncated to stay within live event limits.",
    regionLabel: (toolName) => `${toolName} call details`,
  }),
  emptyState: Object.freeze({
    loading: "Loading tool calls…",
    live: "Waiting for tool calls…",
    idle: "No tool calls recorded.",
    noErrors: "No errors",
  }),
  evidenceErrorTitle: "Couldn't load tool calls",
  evidenceErrorBody:
    "The tool-call log couldn't be loaded for this trial.",
  retryLabel: "Try again",
  retryingLabel: "Retrying…",
});
