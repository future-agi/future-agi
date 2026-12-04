import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import {
  FAILURE_NON_AGENT_DOMAINS,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
  THREAD_VIEW_COPY,
} from "./threadView.constants";

function clipText(value, maxLength) {
  const text = typeof value === "string" ? value : JSON.stringify(value);
  if (!text) return "";
  return text.length > maxLength ? `${text.slice(0, maxLength - 1)}…` : text;
}

export function parsePreviewValue(preview) {
  if (preview == null) return "";
  if (typeof preview !== "string") return preview;
  const trimmed = preview.trim();
  if (!trimmed) return "";
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      return JSON.parse(trimmed);
    } catch {
      return trimmed;
    }
  }
  return trimmed;
}

export function formatToolArgsSummary(
  argsPreview,
  maxEntries = 2,
  maxValueLength = 22,
) {
  if (typeof argsPreview !== "string") return "";
  const trimmed = argsPreview.trim();
  if (!trimmed) return "";

  const parsed = parsePreviewValue(trimmed);
  if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
    const entries = Object.entries(parsed).slice(0, maxEntries);
    if (entries.length === 0) return "";
    return entries
      .map(([key, value]) => `${key} ${clipText(value, maxValueLength)}`)
      .join(" · ");
  }

  return clipText(trimmed, 48);
}

export function normalizeOrderedTurns(turns) {
  if (!Array.isArray(turns) || turns.length === 0) return [];
  return turns
    .map((turn, originalIndex) => ({ turn, originalIndex }))
    .sort((left, right) => {
      const leftTurnNumber =
        typeof left.turn?.turn === "number" && Number.isFinite(left.turn.turn)
          ? left.turn.turn
          : left.originalIndex;
      const rightTurnNumber =
        typeof right.turn?.turn === "number" && Number.isFinite(right.turn.turn)
          ? right.turn.turn
          : right.originalIndex;
      if (leftTurnNumber !== rightTurnNumber) {
        return leftTurnNumber - rightTurnNumber;
      }
      return left.originalIndex - right.originalIndex;
    })
    .map((entry) => entry.turn);
}

export function countToolCalls(turns) {
  if (!Array.isArray(turns)) return 0;
  return turns.reduce(
    (total, turn) =>
      total + (Array.isArray(turn?.tool_calls) ? turn.tool_calls.length : 0),
    0,
  );
}

export function hasErrorToolCall(turn) {
  return (
    Array.isArray(turn?.tool_calls) &&
    turn.tool_calls.some(
      (toolCall) => toolCall?.status === LIVE_TOOL_CALL_STATUS.ERROR,
    )
  );
}

export function getFlaggedTurnIndices(turns, trial) {
  if (
    !Array.isArray(turns) ||
    turns.length === 0 ||
    trial?.verdict !== LIVE_TRIAL_VERDICT.FAILED
  ) {
    return [];
  }

  const toolErrorIndices = [];
  turns.forEach((turn, turnIndex) => {
    if (hasErrorToolCall(turn)) {
      toolErrorIndices.push(turnIndex);
    }
  });
  if (toolErrorIndices.length > 0) {
    return toolErrorIndices;
  }

  for (let turnIndex = turns.length - 1; turnIndex >= 0; turnIndex -= 1) {
    const role = turns[turnIndex]?.role;
    if (role === LIVE_TURN_ROLE.AGENT || role === LIVE_TURN_ROLE.WORKER) {
      return [turnIndex];
    }
  }
  return [turns.length - 1];
}

export function mapLiveTurnsToTranscript(orderedTurns) {
  return orderedTurns.map((turn) => ({
    role: turn.role === LIVE_TURN_ROLE.CALLER ? "customer" : turn.role,
    originalRole: turn.role,
    turnNumber: turn.turn,
    scenarioKey: turn.scenario_key,
    speakerName: turn.participant || "",
    at:
      typeof turn.start_ms === "number" && Number.isFinite(turn.start_ms)
        ? Math.floor(turn.start_ms / 1000)
        : null,
    text: turn.text ?? "",
    truncated: Boolean(turn.truncated),
    interrupted: Boolean(turn.interrupted),
    channel: turn.channel || null,
    handoff: turn.handoff
      ? {
          from: turn.handoff.from,
          to: turn.handoff.to,
          reason: turn.handoff.reason || null,
        }
      : null,
    toolCalls: Array.isArray(turn.tool_calls) ? turn.tool_calls : [],
  }));
}

export function getPersonaInitials(label) {
  if (typeof label !== "string") return "";
  const words = label.trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return "";
  return words
    .slice(0, 2)
    .map((word) => word[0].toUpperCase())
    .join("");
}

export function resolveThreadLeadLabel(trial, turns) {
  const personaLabel = trial?.persona_label?.trim();
  if (personaLabel) return personaLabel;

  const firstCallerTurn = turns.find(
    (turn) => turn?.role === LIVE_TURN_ROLE.CALLER && turn?.participant?.trim(),
  );
  if (firstCallerTurn) return firstCallerTurn.participant.trim();

  const scenarioName = trial?.scenario_name?.trim();
  if (scenarioName) return scenarioName;

  return THREAD_VIEW_COPY.defaultLeadLabel;
}

export function resolveEndedFooter(trial, evidence, isLive) {
  if (isLive || !trial) return null;

  const endedReason = trial.ended_reason;
  if (endedReason?.text) {
    const tone = FAILURE_NON_AGENT_DOMAINS.has(endedReason.domain)
      ? "warning"
      : "neutral";
    return {
      label: endedReason.text,
      code: endedReason.code || null,
      tone,
    };
  }

  if (evidence?.final || trial.state === LIVE_TRIAL_STATE.DONE) {
    return {
      label: THREAD_VIEW_COPY.conversationEndedDefault,
      code: null,
      tone: "neutral",
    };
  }

  return null;
}
