import { LIVE_TOOL_CALL_STATUS, TOOL_LOG_COPY } from "./toolLog.constants";

/**
 * Format a millisecond latency into compact human-readable text (`240 ms`, `1.4 s`, `12 s`).
 *
 * @param {number | null | undefined} latencyMs
 * @returns {string}
 */
export function formatLatencyMs(latencyMs) {
  if (
    typeof latencyMs !== "number" ||
    !Number.isFinite(latencyMs) ||
    latencyMs < 0
  ) {
    return "";
  }
  if (latencyMs < 1000) {
    return `${Math.round(latencyMs)} ms`;
  }
  const seconds = latencyMs / 1000;
  return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)} s`;
}

function formatObjectAsInlinePairs(record) {
  const entries = Object.entries(record);
  if (entries.length === 0) {
    return "{}";
  }
  return entries
    .map(
      ([key, value]) =>
        `${key}=${typeof value === "string" ? value : JSON.stringify(value)}`,
    )
    .join(" ");
}

/**
 * Format a tool call arguments preview into a compact single-line summary.
 * JSON objects render as `key=value key2=value2`; plain or truncated strings
 * render normalized to a single line.
 *
 * @param {string | Record<string, unknown> | null | undefined} argsPreview
 * @returns {string}
 */
export function formatShortArgs(argsPreview) {
  if (argsPreview == null) {
    return TOOL_LOG_COPY.emptyPreview;
  }
  if (typeof argsPreview === "string") {
    const trimmed = argsPreview.trim();
    if (!trimmed) {
      return TOOL_LOG_COPY.emptyPreview;
    }
    try {
      const parsed = JSON.parse(trimmed);
      if (
        typeof parsed === "object" &&
        parsed !== null &&
        !Array.isArray(parsed)
      ) {
        return formatObjectAsInlinePairs(parsed);
      }
    } catch {
      // Truncated or non-JSON preview: render raw text cleanly.
    }
    return trimmed.replace(/\s+/g, " ");
  }
  if (typeof argsPreview === "object") {
    if (!Array.isArray(argsPreview)) {
      return formatObjectAsInlinePairs(argsPreview);
    }
    try {
      return JSON.stringify(argsPreview);
    } catch {
      return TOOL_LOG_COPY.emptyPreview;
    }
  }
  return String(argsPreview);
}

/**
 * Pretty-print a tool call arguments or result preview for the row inspector.
 *
 * @param {string | unknown} rawPreview
 * @returns {string}
 */
export function formatExpandedPreview(rawPreview) {
  if (rawPreview == null) {
    return "";
  }
  if (typeof rawPreview !== "string") {
    try {
      return JSON.stringify(rawPreview, null, 2);
    } catch {
      return String(rawPreview);
    }
  }
  const trimmed = rawPreview.trim();
  if (!trimmed) {
    return "";
  }
  try {
    const parsed = JSON.parse(trimmed);
    if (typeof parsed === "object" && parsed !== null) {
      return JSON.stringify(parsed, null, 2);
    }
    return trimmed;
  } catch {
    return trimmed;
  }
}

function normalizeToolCallStatus(status) {
  if (status === LIVE_TOOL_CALL_STATUS.ERROR) {
    return LIVE_TOOL_CALL_STATUS.ERROR;
  }
  if (status === LIVE_TOOL_CALL_STATUS.PENDING) {
    return LIVE_TOOL_CALL_STATUS.PENDING;
  }
  if (status === LIVE_TOOL_CALL_STATUS.OK) {
    return LIVE_TOOL_CALL_STATUS.OK;
  }
  return LIVE_TOOL_CALL_STATUS.OK;
}

/**
 * Extract ordered tool-call rows from `evidence.turns[].tool_calls`.
 * Repeated tool-call IDs update their existing row in place to keep row numbers
 * stable when a pending call transitions to ok/error.
 *
 * @param {Array<import("src/generated/api-contracts/api.schemas").LiveScenarioTurnApi> | null | undefined} turns
 * @returns {Array<{
 *   id: string,
 *   rowNumber: number,
 *   turnIndex: number,
 *   participant: string,
 *   name: string,
 *   status: string,
 *   latencyMs: number | null,
 *   argsPreview: string,
 *   resultPreview: string,
 *   shortArgs: string,
 *   formattedArgs: string,
 *   formattedResult: string,
 *   truncated: boolean,
 * }>}
 */
export function extractToolCallRows(turns) {
  if (!Array.isArray(turns) || turns.length === 0) {
    return [];
  }

  const orderedTurns = turns
    .map((turn, index) => ({ turn, index }))
    .sort((left, right) => {
      const leftTurn =
        typeof left.turn?.turn === "number" && Number.isFinite(left.turn.turn)
          ? left.turn.turn
          : left.index;
      const rightTurn =
        typeof right.turn?.turn === "number" && Number.isFinite(right.turn.turn)
          ? right.turn.turn
          : right.index;
      if (leftTurn !== rightTurn) {
        return leftTurn - rightTurn;
      }
      return left.index - right.index;
    })
    .map((entry) => entry.turn);

  const rows = [];
  const rowIndexByCallId = new Map();

  orderedTurns.forEach((turn, turnPosition) => {
    if (!turn || !Array.isArray(turn.tool_calls)) {
      return;
    }
    const turnIndex =
      typeof turn.turn === "number" && Number.isFinite(turn.turn)
        ? turn.turn
        : turnPosition;
    const participant =
      typeof turn.participant === "string" ? turn.participant : "";
    const truncated = Boolean(turn.truncated);

    turn.tool_calls.forEach((toolCall, callPosition) => {
      if (!toolCall || typeof toolCall !== "object") {
        return;
      }
      const explicitId =
        typeof toolCall.id === "string" ? toolCall.id.trim() : "";
      const rowId = explicitId || `turn-${turnIndex}-call-${callPosition}`;
      const name =
        typeof toolCall.name === "string" && toolCall.name.trim()
          ? toolCall.name.trim()
          : TOOL_LOG_COPY.unnamedTool;
      const status = normalizeToolCallStatus(toolCall.status);
      const latencyMs =
        typeof toolCall.latency_ms === "number" &&
        Number.isFinite(toolCall.latency_ms) &&
        toolCall.latency_ms >= 0
          ? toolCall.latency_ms
          : null;
      const argsPreview =
        typeof toolCall.args_preview === "string" ? toolCall.args_preview : "";
      const resultPreview =
        typeof toolCall.result_preview === "string"
          ? toolCall.result_preview
          : "";

      const existingIndex =
        explicitId && rowIndexByCallId.has(explicitId)
          ? rowIndexByCallId.get(explicitId)
          : -1;

      const row = {
        id: rowId,
        rowNumber: existingIndex >= 0 ? existingIndex + 1 : rows.length + 1,
        turnIndex,
        participant,
        name,
        status,
        latencyMs,
        argsPreview,
        resultPreview,
        shortArgs: formatShortArgs(toolCall.args_preview),
        formattedArgs: formatExpandedPreview(toolCall.args_preview),
        formattedResult: formatExpandedPreview(toolCall.result_preview),
        truncated,
      };

      if (existingIndex >= 0) {
        rows[existingIndex] = row;
      } else {
        if (explicitId) {
          rowIndexByCallId.set(explicitId, rows.length);
        }
        rows.push(row);
      }
    });
  });

  return rows;
}

/**
 * Sum latency in milliseconds across completed (non-pending) tool call rows.
 *
 * @param {Array<{ status: string, latencyMs: number | null }>} rows
 * @returns {number}
 */
export function sumCompletedLatencyMs(rows) {
  return rows.reduce((total, row) => {
    if (
      row.status === LIVE_TOOL_CALL_STATUS.PENDING ||
      typeof row.latencyMs !== "number"
    ) {
      return total;
    }
    return total + row.latencyMs;
  }, 0);
}
