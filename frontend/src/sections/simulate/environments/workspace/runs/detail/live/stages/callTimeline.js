import {
  CALL_LANE_ID,
  CALL_MARKER_KIND,
  CALL_PLAYER_COPY,
  CALL_TIMELINE_LAYOUT,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
  NAVIGABLE_CALL_MARKER_KINDS,
} from "./callPlayer.constants";

const clamp = (value, minValue, maxValue) =>
  Math.min(maxValue, Math.max(minValue, value));

const normalizeLabel = (value) =>
  typeof value === "string" ? value.trim() : "";

const toLowerKey = (value) => normalizeLabel(value).toLowerCase();

export const deterministicHash = (seedText) => {
  const input = String(seedText ?? "");
  let hash = 2166136261;
  for (let index = 0; index < input.length; index += 1) {
    hash ^= input.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
};

export const formatCallTime = (seconds) => {
  const safeSeconds = Number.isFinite(seconds)
    ? Math.max(0, Math.floor(seconds))
    : 0;
  const minutes = Math.floor(safeSeconds / 60);
  const remainingSeconds = safeSeconds % 60;
  return `${minutes}:${String(remainingSeconds).padStart(2, "0")}`;
};

const estimateFallbackDurationSeconds = (text) => {
  const charCount = normalizeLabel(text).length || 20;
  return clamp(
    charCount / CALL_TIMELINE_LAYOUT.FALLBACK_CHARS_PER_SECOND,
    CALL_TIMELINE_LAYOUT.MIN_FALLBACK_DURATION_SECONDS,
    CALL_TIMELINE_LAYOUT.MAX_FALLBACK_DURATION_SECONDS,
  );
};

const normalizeRole = (role) => {
  if (
    role === LIVE_TURN_ROLE.CALLER ||
    role === LIVE_TURN_ROLE.AGENT ||
    role === LIVE_TURN_ROLE.WORKER ||
    role === LIVE_TURN_ROLE.SYSTEM
  ) {
    return role;
  }
  return LIVE_TURN_ROLE.SYSTEM;
};

const toSafeSeconds = (milliseconds) => {
  if (typeof milliseconds !== "number" || !Number.isFinite(milliseconds)) {
    return null;
  }
  return Math.max(0, milliseconds / 1000);
};

/**
 * @param {Partial<import("./callPlayer/callPlayer.types").CallTurn> | null | undefined} turn
 * @param {number | { turnWidth?: number, barPitch?: number }} [optionsOrBarsPerSecond]
 */
export const buildTurnBars = (
  turn,
  optionsOrBarsPerSecond = CALL_TIMELINE_LAYOUT.BARS_PER_SECOND,
) => {
  const isOptionsObject =
    optionsOrBarsPerSecond !== null &&
    typeof optionsOrBarsPerSecond === "object";
  const renderedTurnWidth = isOptionsObject
    ? optionsOrBarsPerSecond.turnWidth
    : null;
  const barPitch =
    isOptionsObject &&
    Number.isFinite(optionsOrBarsPerSecond.barPitch) &&
    optionsOrBarsPerSecond.barPitch > 0
      ? optionsOrBarsPerSecond.barPitch
      : CALL_TIMELINE_LAYOUT.WAVEFORM_BAR_PITCH;

  let barCount;
  if (
    typeof renderedTurnWidth === "number" &&
    Number.isFinite(renderedTurnWidth) &&
    renderedTurnWidth > 0
  ) {
    barCount = Math.max(1, Math.round(renderedTurnWidth / barPitch));
  } else {
    const barsPerSecond =
      typeof optionsOrBarsPerSecond === "number" &&
      Number.isFinite(optionsOrBarsPerSecond) &&
      optionsOrBarsPerSecond > 0
        ? optionsOrBarsPerSecond
        : CALL_TIMELINE_LAYOUT.BARS_PER_SECOND;
    const durationSeconds = Math.max(
      CALL_TIMELINE_LAYOUT.MIN_TURN_DISPLAY_SECONDS,
      (turn?.end ?? 0) - (turn?.start ?? 0),
    );
    barCount = Math.max(
      CALL_TIMELINE_LAYOUT.MIN_BARS_PER_TURN,
      Math.round(durationSeconds * barsPerSecond),
    );
  }

  const turnKey = turn?.id ?? `${turn?.turn ?? 0}:${turn?.role ?? ""}`;

  return Array.from({ length: barCount }, (_, barIndex) => {
    const hashSample = deterministicHash(`${turnKey}:${barIndex}`) % 1000;
    const envelope = Math.sin((Math.PI * (barIndex + 0.5)) / barCount);
    return clamp(0.25 + (hashSample / 1000) * 0.55 + envelope * 0.2, 0.15, 1);
  });
};

export const buildCallTimeline = (
  rawTurns = [],
  {
    callerName = "",
    agentName = "",
    recordingDurationMs = null,
    participants = null,
  } = {},
) => {
  const sourceTurns = Array.isArray(rawTurns) ? rawTurns : [];
  const declaredParticipants = Array.isArray(participants) ? participants : [];
  const orderedSourceTurns = [...sourceTurns].sort((left, right) => {
    const leftTurn = Number.isFinite(left?.turn) ? left.turn : 0;
    const rightTurn = Number.isFinite(right?.turn) ? right.turn : 0;
    if (leftTurn !== rightTurn) return leftTurn - rightTurn;
    const leftStart = Number.isFinite(left?.start_ms) ? left.start_ms : 0;
    const rightStart = Number.isFinite(right?.start_ms) ? right.start_ms : 0;
    return leftStart - rightStart;
  });

  const turns = [];
  const markers = [];
  const workerMap = new Map();
  const workerLatestDelegationAt = new Map();
  const workerLatestReturnAt = new Map();
  const workerToolStatuses = new Map();
  const openDelegationParents = new Map();
  let maxEndSeconds = 0;

  let inferredCallerName = "";
  let inferredAgentName = "";

  const ensureWorkerEntry = (rawWorkerName, channel = "") => {
    const displayName =
      normalizeLabel(rawWorkerName) || CALL_PLAYER_COPY.defaultWorkerLabel;
    const workerKey = toLowerKey(displayName);
    const existing = workerMap.get(workerKey);
    if (existing) {
      if (!existing.channel && normalizeLabel(channel)) {
        existing.channel = normalizeLabel(channel);
      }
      return existing;
    }
    const entry = {
      id: CALL_LANE_ID.worker(displayName),
      name: displayName,
      channel: normalizeLabel(channel),
      start: null,
      end: null,
      hasError: false,
      returned: false,
      turnCount: 0,
      handoffCount: 0,
      ticks: [],
    };
    workerMap.set(workerKey, entry);
    return entry;
  };

  declaredParticipants.forEach((participant) => {
    const declaredRole = toLowerKey(participant?.role);
    const declaredName = normalizeLabel(participant?.name);
    if (!declaredName) return;
    if (declaredRole === LIVE_TURN_ROLE.WORKER) {
      ensureWorkerEntry(declaredName, participant?.channel);
    } else if (
      (declaredRole === "coordinator" ||
        declaredRole === LIVE_TURN_ROLE.AGENT) &&
      !inferredAgentName
    ) {
      inferredAgentName = declaredName;
    } else if (
      (declaredRole === LIVE_TURN_ROLE.CALLER || declaredRole === "customer") &&
      !inferredCallerName
    ) {
      inferredCallerName = declaredName;
    }
  });

  orderedSourceTurns.forEach((rawTurn, arrayIndex) => {
    const role = normalizeRole(rawTurn?.role);
    const participant = normalizeLabel(rawTurn?.participant);

    if (role === LIVE_TURN_ROLE.CALLER && !inferredCallerName && participant) {
      inferredCallerName = participant;
    }
    if (role === LIVE_TURN_ROLE.AGENT && !inferredAgentName && participant) {
      inferredAgentName = participant;
    }

    const startSeconds = toSafeSeconds(rawTurn?.start_ms) ?? maxEndSeconds;
    const rawEndSeconds = toSafeSeconds(rawTurn?.end_ms);
    const nextRawTurn = orderedSourceTurns[arrayIndex + 1];
    const nextStartSeconds = toSafeSeconds(nextRawTurn?.start_ms);

    let endSeconds;
    if (rawEndSeconds !== null && rawEndSeconds >= startSeconds) {
      endSeconds = rawEndSeconds;
    } else {
      const estimatedEnd =
        startSeconds + estimateFallbackDurationSeconds(rawTurn?.text);
      if (nextStartSeconds !== null && nextStartSeconds > startSeconds) {
        endSeconds = Math.min(nextStartSeconds, estimatedEnd);
      } else {
        endSeconds = estimatedEnd;
      }
    }

    const displayEndSeconds = Math.max(
      endSeconds,
      startSeconds + CALL_TIMELINE_LAYOUT.MIN_TURN_DISPLAY_SECONDS,
    );

    const turnNumber = Number.isFinite(rawTurn?.turn)
      ? rawTurn.turn
      : arrayIndex;
    const turnId = `${rawTurn?.scenario_key || "turn"}-${turnNumber}-${arrayIndex}`;
    const toolCalls = Array.isArray(rawTurn?.tool_calls)
      ? rawTurn.tool_calls
      : [];
    const hasErrorToolCall = toolCalls.some(
      (toolCall) => toolCall?.status === LIVE_TOOL_CALL_STATUS.ERROR,
    );

    const workerEntry =
      role === LIVE_TURN_ROLE.WORKER
        ? ensureWorkerEntry(participant, rawTurn?.channel)
        : null;

    const laneId =
      role === LIVE_TURN_ROLE.CALLER
        ? CALL_LANE_ID.CALLER
        : role === LIVE_TURN_ROLE.AGENT
          ? CALL_LANE_ID.AGENT
          : role === LIVE_TURN_ROLE.WORKER
            ? workerEntry.id
            : CALL_LANE_ID.SYSTEM;

    const normalizedTurn = {
      id: turnId,
      index: arrayIndex,
      turn: turnNumber,
      role,
      laneId,
      participant,
      text: typeof rawTurn?.text === "string" ? rawTurn.text : "",
      start: startSeconds,
      end: endSeconds,
      displayEnd: displayEndSeconds,
      hasExactEnd: rawEndSeconds !== null,
      truncated: Boolean(rawTurn?.truncated),
      interrupted: Boolean(rawTurn?.interrupted),
      hasError: hasErrorToolCall,
      toolCalls,
      handoff:
        rawTurn?.handoff &&
        normalizeLabel(rawTurn.handoff.from) &&
        normalizeLabel(rawTurn.handoff.to)
          ? {
              from: normalizeLabel(rawTurn.handoff.from),
              to: normalizeLabel(rawTurn.handoff.to),
              reason: normalizeLabel(rawTurn.handoff.reason) || null,
            }
          : null,
    };

    const previousTurn = turns[turns.length - 1] ?? null;

    if (
      previousTurn &&
      previousTurn.role === LIVE_TURN_ROLE.CALLER &&
      previousTurn.hasExactEnd &&
      (role === LIVE_TURN_ROLE.AGENT || role === LIVE_TURN_ROLE.WORKER)
    ) {
      const pauseGapSeconds = startSeconds - previousTurn.end;
      if (
        pauseGapSeconds >= CALL_TIMELINE_LAYOUT.LONG_PAUSE_THRESHOLD_SECONDS
      ) {
        markers.push({
          id: `${turnId}-pause`,
          kind: CALL_MARKER_KIND.PAUSE,
          at: previousTurn.end,
          to: startSeconds,
          turnIndex: arrayIndex,
          turnId,
          label: CALL_PLAYER_COPY.pauseMarkerLabel(pauseGapSeconds),
          textPreview: previousTurn.text,
        });
      }
    }

    const isAcousticCallerOverlap = Boolean(
      previousTurn &&
        role === LIVE_TURN_ROLE.CALLER &&
        (previousTurn.role === LIVE_TURN_ROLE.AGENT ||
          previousTurn.role === LIVE_TURN_ROLE.WORKER) &&
        previousTurn.hasExactEnd &&
        startSeconds <
          previousTurn.end -
            CALL_TIMELINE_LAYOUT.OVERLAP_CUTIN_THRESHOLD_SECONDS &&
        !previousTurn.interrupted,
    );

    const isDuplicatePreviousCutin = Boolean(
      normalizedTurn.interrupted &&
        previousTurn &&
        previousTurn.interrupted &&
        role === LIVE_TURN_ROLE.CALLER &&
        Math.abs(startSeconds - previousTurn.end) <= 1,
    );

    if (
      (normalizedTurn.interrupted && !isDuplicatePreviousCutin) ||
      isAcousticCallerOverlap
    ) {
      const cutinAt =
        role === LIVE_TURN_ROLE.CALLER
          ? startSeconds
          : normalizedTurn.hasExactEnd
            ? endSeconds
            : startSeconds;
      markers.push({
        id: `${turnId}-cutin`,
        kind: CALL_MARKER_KIND.CUTIN,
        at: cutinAt,
        turnIndex: arrayIndex,
        turnId,
        label: CALL_PLAYER_COPY.cutinMarkerLabel,
        textPreview: normalizedTurn.text,
      });
    }

    const spanDuration = Math.max(0, displayEndSeconds - startSeconds);
    const workerTicks = [];

    toolCalls.forEach((toolCall, toolIndex) => {
      const fraction = (toolIndex + 1) / (toolCalls.length + 1);
      const toolAt = startSeconds + spanDuration * fraction;
      const toolName = normalizeLabel(toolCall?.name) || "tool";
      const toolStatus = toolCall?.status || LIVE_TOOL_CALL_STATUS.OK;
      const isToolError = toolStatus === LIVE_TOOL_CALL_STATUS.ERROR;
      const markerLabel = CALL_PLAYER_COPY.toolMarkerLabel(
        toolName,
        toolStatus,
        toolCall?.latency_ms,
      );

      if (role === LIVE_TURN_ROLE.WORKER) {
        workerTicks.push({
          id: toolCall?.id || `${turnId}-tool-${toolIndex}`,
          at: toolAt,
          label: markerLabel,
          isError: isToolError,
          status: toolStatus,
        });
      }

      markers.push({
        id: `${turnId}-tool-${toolCall?.id || toolIndex}`,
        kind: isToolError ? CALL_MARKER_KIND.FLAG : CALL_MARKER_KIND.TOOL,
        at: toolAt,
        turnIndex: arrayIndex,
        turnId,
        laneId,
        label: markerLabel,
        toolCall,
      });
    });

    if (workerEntry) {
      workerEntry.start =
        workerEntry.start == null
          ? startSeconds
          : Math.min(workerEntry.start, startSeconds);
      workerEntry.end =
        workerEntry.end == null
          ? displayEndSeconds
          : Math.max(workerEntry.end, displayEndSeconds);
      if (toolCalls.length > 0) {
        let statusMap = workerToolStatuses.get(workerEntry.id);
        if (!statusMap) {
          statusMap = new Map();
          workerToolStatuses.set(workerEntry.id, statusMap);
        }
        toolCalls.forEach((toolCall, toolIndex) => {
          const toolKey = toolCall?.id || `${turnId}-tool-${toolIndex}`;
          statusMap.set(toolKey, toolCall?.status || LIVE_TOOL_CALL_STATUS.OK);
        });
      }
      workerEntry.hasError = workerEntry.hasError || hasErrorToolCall;
      workerEntry.turnCount += 1;
      workerEntry.ticks.push(...workerTicks);
    }

    turns.push(normalizedTurn);
    maxEndSeconds = Math.max(maxEndSeconds, endSeconds);
  });

  const resolvedCallerLabel =
    normalizeLabel(callerName) ||
    inferredCallerName ||
    CALL_PLAYER_COPY.defaultCallerLabel;
  const resolvedAgentLabel =
    inferredAgentName ||
    normalizeLabel(agentName) ||
    CALL_PLAYER_COPY.defaultAgentLabel;

  const isCallerParticipant = (participantName) => {
    const normalizedKey = toLowerKey(participantName);
    return (
      normalizedKey === toLowerKey(resolvedCallerLabel) ||
      normalizedKey === LIVE_TURN_ROLE.CALLER ||
      normalizedKey === "customer"
    );
  };

  const isAgentParticipant = (participantName) => {
    const normalizedKey = toLowerKey(participantName);
    if (!normalizedKey) return false;
    return (
      normalizedKey === toLowerKey(resolvedAgentLabel) ||
      normalizedKey === LIVE_TURN_ROLE.AGENT ||
      normalizedKey.includes("coordinator") ||
      normalizedKey.includes("front desk")
    );
  };

  // Ensure workers targeted by a hand-off get a dedicated lane under the
  // coordinator immediately, even before their own worker turn arrives.
  turns.forEach((turn) => {
    if (!turn.handoff) return;
    [turn.handoff.from, turn.handoff.to].forEach((participantName) => {
      const key = toLowerKey(participantName);
      if (
        !key ||
        workerMap.has(key) ||
        isCallerParticipant(participantName) ||
        isAgentParticipant(participantName) ||
        key === LIVE_TURN_ROLE.SYSTEM
      ) {
        return;
      }
      ensureWorkerEntry(participantName);
    });
  });

  const workers = Array.from(workerMap.values());
  const workerByLaneId = new Map(workers.map((worker) => [worker.id, worker]));
  const hasSystemTurns = turns.some(
    (turn) => turn.role === LIVE_TURN_ROLE.SYSTEM,
  );

  const resolveParticipantLaneId = (participantName) => {
    const normalizedKey = toLowerKey(participantName);
    if (!normalizedKey) return null;
    const matchedWorker = workerMap.get(normalizedKey);
    if (matchedWorker) return matchedWorker.id;
    if (isCallerParticipant(participantName)) {
      return CALL_LANE_ID.CALLER;
    }
    if (isAgentParticipant(participantName)) {
      return CALL_LANE_ID.AGENT;
    }
    if (hasSystemTurns && normalizedKey === LIVE_TURN_ROLE.SYSTEM) {
      return CALL_LANE_ID.SYSTEM;
    }
    return CALL_LANE_ID.AGENT;
  };

  const isDelegationAncestor = (candidateAncestorLaneId, workerLaneId) => {
    const visited = new Set();
    let cursorId = openDelegationParents.get(workerLaneId);
    while (cursorId && !visited.has(cursorId)) {
      if (cursorId === candidateAncestorLaneId) return true;
      visited.add(cursorId);
      cursorId = openDelegationParents.get(cursorId);
    }
    return false;
  };

  turns.forEach((turn) => {
    if (!turn.handoff) return;
    const fromLaneId = resolveParticipantLaneId(turn.handoff.from);
    const toLaneId = resolveParticipantLaneId(turn.handoff.to);
    const fromWorker = workerByLaneId.get(fromLaneId);
    const toWorker = workerByLaneId.get(toLaneId);
    const isReturnToCoordinator =
      fromLaneId !== CALL_LANE_ID.AGENT && toLaneId === CALL_LANE_ID.AGENT;
    const isReturnToWorkerAncestor =
      Boolean(fromWorker && toWorker) &&
      isDelegationAncestor(toLaneId, fromLaneId);
    const isReturn = isReturnToCoordinator || isReturnToWorkerAncestor;

    if (toWorker) {
      toWorker.handoffCount += 1;
      toWorker.start =
        toWorker.start == null
          ? turn.start
          : Math.min(toWorker.start, turn.start);
      if (!isReturn) {
        openDelegationParents.set(toWorker.id, fromLaneId);
        workerLatestDelegationAt.set(
          toWorker.id,
          Math.max(
            workerLatestDelegationAt.get(toWorker.id) ?? turn.start,
            turn.start,
          ),
        );
      }
    }

    if (fromWorker) {
      fromWorker.handoffCount += 1;
      fromWorker.start =
        fromWorker.start == null
          ? Math.max(
              0,
              turn.start - CALL_TIMELINE_LAYOUT.MIN_TURN_DISPLAY_SECONDS,
            )
          : Math.min(fromWorker.start, turn.start);
      const observedEnd = Math.max(
        fromWorker.start + CALL_TIMELINE_LAYOUT.MIN_TURN_DISPLAY_SECONDS,
        turn.start,
      );
      fromWorker.end =
        fromWorker.end == null
          ? observedEnd
          : Math.max(fromWorker.end, observedEnd);
      if (isReturn) {
        fromWorker.returned = true;
        openDelegationParents.delete(fromWorker.id);
        workerLatestReturnAt.set(
          fromWorker.id,
          Math.max(
            workerLatestReturnAt.get(fromWorker.id) ?? turn.start,
            turn.start,
          ),
        );
      }
    }

    markers.push({
      id: `${turn.id}-handoff`,
      kind: isReturn ? CALL_MARKER_KIND.RETURN : CALL_MARKER_KIND.HANDOFF,
      at: turn.start,
      turnIndex: turn.index,
      turnId: turn.id,
      fromLaneId,
      toLaneId,
      from: turn.handoff.from,
      to: turn.handoff.to,
      reason: turn.handoff.reason,
      label: CALL_PLAYER_COPY.handoffMarkerLabel(
        turn.handoff.from,
        turn.handoff.to,
      ),
    });
  });

  workers.forEach((worker) => {
    if (worker.start == null) return;
    const latestDelegationAt = workerLatestDelegationAt.get(worker.id);
    const latestReturnAt = workerLatestReturnAt.get(worker.id);
    const statusMap = workerToolStatuses.get(worker.id);
    const hasPendingTool = statusMap
      ? Array.from(statusMap.values()).some(
          (status) => status === LIVE_TOOL_CALL_STATUS.PENDING,
        )
      : false;
    const hasUnclosedDelegation =
      (latestDelegationAt != null &&
        (latestReturnAt == null || latestReturnAt < latestDelegationAt)) ||
      hasPendingTool;
    if (hasUnclosedDelegation || worker.end == null) {
      const minEnd =
        worker.start + CALL_TIMELINE_LAYOUT.MIN_TURN_DISPLAY_SECONDS;
      worker.end = Math.max(worker.end ?? 0, minEnd, maxEndSeconds);
    }
  });

  const lanes = [
    {
      id: CALL_LANE_ID.CALLER,
      role: LIVE_TURN_ROLE.CALLER,
      label: resolvedCallerLabel,
      height: CALL_TIMELINE_LAYOUT.MAIN_LANE_HEIGHT,
    },
    {
      id: CALL_LANE_ID.AGENT,
      role: LIVE_TURN_ROLE.AGENT,
      label: resolvedAgentLabel,
      height: CALL_TIMELINE_LAYOUT.MAIN_LANE_HEIGHT,
    },
    ...workers.map((worker) => ({
      id: worker.id,
      role: LIVE_TURN_ROLE.WORKER,
      label: worker.name,
      height: CALL_TIMELINE_LAYOUT.WORKER_LANE_HEIGHT,
      worker,
    })),
    ...(hasSystemTurns
      ? [
          {
            id: CALL_LANE_ID.SYSTEM,
            role: LIVE_TURN_ROLE.SYSTEM,
            label: CALL_PLAYER_COPY.defaultSystemLabel,
            height: CALL_TIMELINE_LAYOUT.WORKER_LANE_HEIGHT,
          },
        ]
      : []),
  ];

  markers.sort((left, right) => {
    if (left.at !== right.at) return left.at - right.at;
    return (left.turnIndex ?? 0) - (right.turnIndex ?? 0);
  });

  const recordingSeconds = toSafeSeconds(recordingDurationMs) ?? 0;
  const totalSeconds = Math.max(maxEndSeconds, recordingSeconds);

  const navigableFlags = markers.filter((marker) =>
    NAVIGABLE_CALL_MARKER_KINDS.has(marker.kind),
  );
  const errorFlagCount = markers.filter(
    (marker) => marker.kind === CALL_MARKER_KIND.FLAG,
  ).length;

  return {
    turns,
    lanes,
    workers,
    markers,
    navigableFlags,
    errorFlagCount,
    total: totalSeconds,
  };
};

export const findActiveTurnAtTime = (turns, headSeconds) => {
  if (!Array.isArray(turns) || turns.length === 0) return null;
  let activeTurn = null;
  for (const turn of turns) {
    if (turn.start <= headSeconds + 0.05) {
      activeTurn = turn;
    }
  }
  return activeTurn ?? turns[0];
};
