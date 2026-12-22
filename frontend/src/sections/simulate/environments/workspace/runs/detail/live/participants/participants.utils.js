import {
  FINAL_LIVE_TRIAL_STATES,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import { COORDINATOR_ID } from "../../participants/participantsFromRecord";
import { SEQUENCE_COPY } from "../../participants/sequence.constants";
import { sequenceOf } from "../../participants/sequenceOf";
import {
  LIVE_PARTICIPANT_CHANNEL_ICONS,
  LIVE_PARTICIPANT_CHANNEL_LABELS,
  LIVE_PARTICIPANT_ROLE,
  LIVE_PARTICIPANT_STATE,
  LIVE_PARTICIPANTS_COPY,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
} from "./participants.constants";

const normalizeLabel = (value) =>
  typeof value === "string" ? value.trim() : "";

export const normalizeParticipantKey = (value) =>
  normalizeLabel(value).toLowerCase();

const workerNodeIdFor = (name) => {
  const normalized = normalizeParticipantKey(name);
  return normalized
    ? `worker:${encodeURIComponent(normalized)}`
    : "worker::default";
};

const toSafeSeconds = (milliseconds) => {
  if (typeof milliseconds !== "number" || !Number.isFinite(milliseconds)) {
    return null;
  }
  return Math.max(0, milliseconds / 1000);
};

const parseToolPreview = (preview) => {
  if (preview == null) return null;
  if (typeof preview !== "string") return preview;
  const trimmed = preview.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      return JSON.parse(trimmed);
    } catch {
      return trimmed;
    }
  }
  return trimmed;
};

export function getParticipantInitials(name) {
  const words = normalizeLabel(name).split(/\s+/).filter(Boolean);
  if (words.length === 0) return "";
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return words
    .slice(0, 2)
    .map((word) => word[0].toUpperCase())
    .join("");
}

export function formatChannelLabel(channel) {
  const normalized = normalizeParticipantKey(channel);
  if (!normalized) return "";
  if (
    Object.prototype.hasOwnProperty.call(
      LIVE_PARTICIPANT_CHANNEL_LABELS,
      normalized,
    )
  ) {
    return LIVE_PARTICIPANT_CHANNEL_LABELS[normalized];
  }
  const spaced = normalized.replace(/[_-]+/g, " ");
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

export function getChannelIcon(channel) {
  const normalized = normalizeParticipantKey(channel);
  if (
    normalized &&
    Object.prototype.hasOwnProperty.call(
      LIVE_PARTICIPANT_CHANNEL_ICONS,
      normalized,
    )
  ) {
    return LIVE_PARTICIPANT_CHANNEL_ICONS[normalized];
  }
  return "solar:chat-round-dots-linear";
}

export function extractTurnHandoff(turn) {
  const handoff = turn?.handoff;
  if (!handoff || typeof handoff !== "object") return null;
  const from = normalizeLabel(handoff.from);
  const to = normalizeLabel(handoff.to);
  if (!from || !to) return null;
  const reason = normalizeLabel(handoff.reason) || null;
  return { from, to, reason };
}

export function orderLiveTurns(rawTurns) {
  if (!Array.isArray(rawTurns) || rawTurns.length === 0) return [];
  return rawTurns
    .map((turn, originalIndex) => ({ turn, originalIndex }))
    .sort((left, right) => {
      const leftTurn = Number.isFinite(left.turn?.turn)
        ? left.turn.turn
        : left.originalIndex;
      const rightTurn = Number.isFinite(right.turn?.turn)
        ? right.turn.turn
        : right.originalIndex;
      if (leftTurn !== rightTurn) return leftTurn - rightTurn;
      const leftStart = Number.isFinite(left.turn?.start_ms)
        ? left.turn.start_ms
        : left.originalIndex;
      const rightStart = Number.isFinite(right.turn?.start_ms)
        ? right.turn.start_ms
        : right.originalIndex;
      if (leftStart !== rightStart) return leftStart - rightStart;
      return left.originalIndex - right.originalIndex;
    })
    .map((entry) => entry.turn);
}

function resolveDeclaredParticipants(run, participantsProp) {
  if (Array.isArray(participantsProp)) return participantsProp;
  if (Array.isArray(run?.participants)) return run.participants;
  return [];
}

function normalizeDeclaredRole(role) {
  const key = normalizeParticipantKey(role);
  if (
    key === LIVE_PARTICIPANT_ROLE.CALLER ||
    key === "customer" ||
    key === "user"
  ) {
    return LIVE_PARTICIPANT_ROLE.CALLER;
  }
  if (
    key === LIVE_PARTICIPANT_ROLE.COORDINATOR ||
    key === LIVE_TURN_ROLE.AGENT ||
    key === "assistant"
  ) {
    return LIVE_PARTICIPANT_ROLE.COORDINATOR;
  }
  if (key === LIVE_PARTICIPANT_ROLE.WORKER || key === "participant") {
    return LIVE_PARTICIPANT_ROLE.WORKER;
  }
  return null;
}

function inferDefaultStageChannel(run) {
  const typeStage = normalizeParticipantKey(run?.agent?.type_stage);
  if (typeStage === "call") return "voice";
  if (typeStage === "chat") return "chat";
  if (typeStage === "tool_log") return "mcp";
  return "";
}

export function deriveLiveParticipantsModel({
  run = null,
  trial = null,
  evidence = null,
  isLive = undefined,
  participants = null,
} = {}) {
  const orderedTurns = orderLiveTurns(evidence?.turns);
  const declared = resolveDeclaredParticipants(run, participants);

  const isTrialFinal =
    Boolean(evidence?.final) ||
    (trial?.state != null && FINAL_LIVE_TRIAL_STATES.has(trial.state));
  const effectiveIsLive =
    typeof isLive === "boolean" ? isLive && !isTrialFinal : !isTrialFinal;
  const trialFailed = trial?.verdict === LIVE_TRIAL_VERDICT.FAILED;

  const declaredCaller = declared.find(
    (entry) =>
      normalizeDeclaredRole(entry?.role) === LIVE_PARTICIPANT_ROLE.CALLER,
  );
  const declaredCoordinator = declared.find(
    (entry) =>
      normalizeDeclaredRole(entry?.role) === LIVE_PARTICIPANT_ROLE.COORDINATOR,
  );
  const declaredWorkers = declared.filter(
    (entry) =>
      normalizeDeclaredRole(entry?.role) === LIVE_PARTICIPANT_ROLE.WORKER,
  );

  const firstCallerTurn = orderedTurns.find(
    (turn) =>
      turn?.role === LIVE_TURN_ROLE.CALLER && normalizeLabel(turn?.participant),
  );
  const firstAgentTurn = orderedTurns.find(
    (turn) =>
      turn?.role === LIVE_TURN_ROLE.AGENT && normalizeLabel(turn?.participant),
  );

  const callerName =
    normalizeLabel(trial?.persona_label) ||
    normalizeLabel(declaredCaller?.name) ||
    normalizeLabel(firstCallerTurn?.participant) ||
    LIVE_PARTICIPANTS_COPY.defaultCallerName;

  const coordinatorName =
    normalizeLabel(declaredCoordinator?.name) ||
    normalizeLabel(firstAgentTurn?.participant) ||
    LIVE_PARTICIPANTS_COPY.defaultCoordinatorName;

  const defaultChannel = inferDefaultStageChannel(run);
  const callerKey = normalizeParticipantKey(callerName);
  const coordinatorKey = normalizeParticipantKey(coordinatorName);

  const isCallerName = (name) => {
    const key = normalizeParticipantKey(name);
    return (
      Boolean(key) &&
      (key === callerKey ||
        key === LIVE_TURN_ROLE.CALLER ||
        key === "customer" ||
        key === "user")
    );
  };

  const isCoordinatorName = (name) => {
    const key = normalizeParticipantKey(name);
    if (!key) return false;
    if (
      key === coordinatorKey ||
      key === LIVE_TURN_ROLE.AGENT ||
      key === LIVE_PARTICIPANT_ROLE.COORDINATOR
    ) {
      return true;
    }
    if (
      coordinatorKey === LIVE_PARTICIPANT_ROLE.COORDINATOR &&
      (key.includes("coordinator") || key.includes("front desk"))
    ) {
      return true;
    }
    return false;
  };

  const workerByKey = new Map();
  const ensureWorker = (name, declaredEntry = null) => {
    const displayName =
      normalizeLabel(name) || LIVE_PARTICIPANTS_COPY.defaultWorkerName;
    const key = normalizeParticipantKey(displayName);
    const existing = workerByKey.get(key);
    if (existing) {
      if (!existing.channel && normalizeLabel(declaredEntry?.channel)) {
        existing.channel = normalizeLabel(declaredEntry.channel);
      }
      return existing;
    }
    const node = {
      id: workerNodeIdFor(displayName),
      name: displayName,
      initials: getParticipantInitials(displayName),
      role: LIVE_PARTICIPANT_ROLE.WORKER,
      channel: normalizeLabel(declaredEntry?.channel) || "",
      declared: Boolean(declaredEntry),
      turnCount: 0,
      handoffInCount: 0,
      handoffOutCount: 0,
      handoffCount: 0,
      toolCallCount: 0,
      errorCount: 0,
      returned: false,
      lastTurnIndex: -1,
      state: LIVE_PARTICIPANT_STATE.IDLE,
      isActive: false,
    };
    workerByKey.set(key, node);
    return node;
  };

  declaredWorkers.forEach((entry) => {
    if (normalizeLabel(entry?.name)) {
      ensureWorker(entry.name, entry);
    }
  });

  orderedTurns.forEach((turn) => {
    if (turn?.role === LIVE_TURN_ROLE.WORKER) {
      const workerName =
        normalizeLabel(turn?.participant) ||
        LIVE_PARTICIPANTS_COPY.defaultWorkerName;
      const worker = ensureWorker(workerName);
      if (!worker.channel && normalizeLabel(turn?.channel)) {
        worker.channel = normalizeLabel(turn.channel);
      }
    }
    const handoff = extractTurnHandoff(turn);
    if (handoff) {
      if (!isCallerName(handoff.from) && !isCoordinatorName(handoff.from)) {
        ensureWorker(handoff.from);
      }
      if (!isCallerName(handoff.to) && !isCoordinatorName(handoff.to)) {
        ensureWorker(handoff.to);
      }
    }
  });

  const callerNode = {
    id: LIVE_PARTICIPANT_ROLE.CALLER,
    name: callerName,
    initials: getParticipantInitials(callerName),
    role: LIVE_PARTICIPANT_ROLE.CALLER,
    channel: normalizeLabel(declaredCaller?.channel) || "",
    declared: Boolean(declaredCaller),
    turnCount: 0,
    handoffInCount: 0,
    handoffOutCount: 0,
    handoffCount: 0,
    toolCallCount: 0,
    errorCount: 0,
    lastTurnIndex: -1,
    state: LIVE_PARTICIPANT_STATE.IDLE,
    isActive: false,
  };

  const coordinatorNode = {
    id: COORDINATOR_ID,
    name: coordinatorName,
    initials: getParticipantInitials(coordinatorName),
    role: LIVE_PARTICIPANT_ROLE.COORDINATOR,
    channel: normalizeLabel(declaredCoordinator?.channel) || "",
    declared: Boolean(declaredCoordinator),
    turnCount: 0,
    handoffInCount: 0,
    handoffOutCount: 0,
    handoffCount: 0,
    toolCallCount: 0,
    errorCount: 0,
    lastTurnIndex: -1,
    state: LIVE_PARTICIPANT_STATE.IDLE,
    isActive: false,
  };

  const resolveNodeByName = (name) => {
    const key = normalizeParticipantKey(name);
    if (!key) return null;
    if (workerByKey.has(key)) return workerByKey.get(key);
    if (isCallerName(name)) return callerNode;
    if (isCoordinatorName(name)) return coordinatorNode;
    return coordinatorNode;
  };

  const handoffs = [];
  const openDelegations = new Map();
  const toolStatusesByNode = new Map();
  let activeNodeId = null;

  const isDelegationAncestor = (candidateAncestorId, workerId) => {
    const visited = new Set();
    let cursorId = openDelegations.get(workerId);
    while (cursorId && !visited.has(cursorId)) {
      if (cursorId === candidateAncestorId) return true;
      visited.add(cursorId);
      cursorId = openDelegations.get(cursorId);
    }
    return false;
  };

  orderedTurns.forEach((turn, arrayIndex) => {
    const toolCalls = Array.isArray(turn?.tool_calls) ? turn.tool_calls : [];
    const errorToolCount = toolCalls.filter(
      (toolCall) => toolCall?.status === LIVE_TOOL_CALL_STATUS.ERROR,
    ).length;

    let speakerNode = null;
    if (turn?.role === LIVE_TURN_ROLE.CALLER) {
      speakerNode = callerNode;
    } else if (turn?.role === LIVE_TURN_ROLE.AGENT) {
      speakerNode = coordinatorNode;
    } else if (turn?.role === LIVE_TURN_ROLE.WORKER) {
      speakerNode = ensureWorker(turn?.participant);
    }

    const handoff = extractTurnHandoff(turn);

    if (speakerNode) {
      const existingStatusMap = toolStatusesByNode.get(speakerNode.id);
      const allKnownToolIds =
        toolCalls.length > 0 &&
        Boolean(existingStatusMap) &&
        toolCalls.every(
          (toolCall) =>
            toolCall?.id != null && existingStatusMap.has(String(toolCall.id)),
        );
      const settlesPendingTool =
        allKnownToolIds &&
        toolCalls.some(
          (toolCall) =>
            existingStatusMap.get(String(toolCall.id)) ===
            LIVE_TOOL_CALL_STATUS.PENDING,
        );
      const isSettlingReturnedToolUpdate =
        speakerNode.role === LIVE_PARTICIPANT_ROLE.WORKER &&
        speakerNode.returned &&
        !openDelegations.has(speakerNode.id) &&
        !handoff &&
        allKnownToolIds &&
        (!normalizeLabel(turn?.text) || settlesPendingTool);

      speakerNode.turnCount += 1;
      speakerNode.toolCallCount += toolCalls.length;
      speakerNode.errorCount += errorToolCount;
      speakerNode.lastTurnIndex = arrayIndex;
      if (!speakerNode.channel && normalizeLabel(turn?.channel)) {
        speakerNode.channel = normalizeLabel(turn.channel);
      }
      if (toolCalls.length > 0) {
        let statusMap = existingStatusMap;
        if (!statusMap) {
          statusMap = new Map();
          toolStatusesByNode.set(speakerNode.id, statusMap);
        }
        toolCalls.forEach((toolCall, toolIndex) => {
          const key =
            toolCall?.id != null
              ? String(toolCall.id)
              : `${arrayIndex}-${toolIndex}`;
          statusMap.set(key, toolCall?.status || LIVE_TOOL_CALL_STATUS.OK);
        });
      }
      if (!isSettlingReturnedToolUpdate) {
        if (
          speakerNode.role === LIVE_PARTICIPANT_ROLE.WORKER &&
          !openDelegations.has(speakerNode.id)
        ) {
          speakerNode.returned = false;
          openDelegations.set(speakerNode.id, coordinatorNode.id);
        }
        activeNodeId = speakerNode.id;
      }
    }
    if (handoff) {
      const fromNode = resolveNodeByName(handoff.from);
      const toNode = resolveNodeByName(handoff.to);
      if (fromNode && toNode && fromNode.id !== toNode.id) {
        fromNode.handoffOutCount += 1;
        fromNode.handoffCount += 1;
        toNode.handoffInCount += 1;
        toNode.handoffCount += 1;

        const isReturnToCoordinator =
          fromNode.role === LIVE_PARTICIPANT_ROLE.WORKER &&
          toNode.role === LIVE_PARTICIPANT_ROLE.COORDINATOR;
        const isReturnToWorkerAncestor =
          fromNode.role === LIVE_PARTICIPANT_ROLE.WORKER &&
          toNode.role === LIVE_PARTICIPANT_ROLE.WORKER &&
          isDelegationAncestor(toNode.id, fromNode.id);
        const isReturn = isReturnToCoordinator || isReturnToWorkerAncestor;

        if (isReturn) {
          fromNode.returned = true;
          openDelegations.delete(fromNode.id);
        } else if (toNode.role === LIVE_PARTICIPANT_ROLE.WORKER) {
          toNode.returned = false;
          openDelegations.set(toNode.id, fromNode.id);
        }

        handoffs.push({
          id: `handoff-${turn?.turn ?? arrayIndex}-${arrayIndex}`,
          index: handoffs.length,
          turnIndex: arrayIndex,
          turnNumber: Number.isFinite(turn?.turn) ? turn.turn : arrayIndex,
          at: toSafeSeconds(turn?.start_ms) ?? 0,
          fromId: fromNode.id,
          toId: toNode.id,
          fromName: fromNode.name,
          toName: toNode.name,
          reason: handoff.reason,
          isReturn,
          isError: errorToolCount > 0,
        });

        activeNodeId = toNode.id;
      }
    }
  });

  const workers = Array.from(workerByKey.values());
  const nodes = [callerNode, coordinatorNode, ...workers];
  const waitingParentIds = new Set(openDelegations.values());

  nodes.forEach((node) => {
    const hasUnrecoveredError =
      node.errorCount > 0 && (trialFailed || effectiveIsLive);
    const statusMap = toolStatusesByNode.get(node.id);
    const hasPendingTool = statusMap
      ? Array.from(statusMap.values()).some(
          (status) => status === LIVE_TOOL_CALL_STATUS.PENDING,
        )
      : false;
    const isWorker = node.role === LIVE_PARTICIPANT_ROLE.WORKER;
    const hasOpenDelegation = isWorker && openDelegations.has(node.id);
    const isWaitingOnChild = waitingParentIds.has(node.id);

    if (effectiveIsLive) {
      if (node.id === activeNodeId) {
        node.isActive = true;
        node.state = hasUnrecoveredError
          ? LIVE_PARTICIPANT_STATE.ERROR
          : isWorker
            ? hasPendingTool || !isWaitingOnChild
              ? LIVE_PARTICIPANT_STATE.WORKING
              : LIVE_PARTICIPANT_STATE.WAITING
            : isWaitingOnChild
              ? LIVE_PARTICIPANT_STATE.WAITING
              : LIVE_PARTICIPANT_STATE.SPEAKING;
      } else if (hasUnrecoveredError) {
        node.state = LIVE_PARTICIPANT_STATE.ERROR;
      } else if (isWorker && (hasPendingTool || hasOpenDelegation)) {
        node.state =
          !hasPendingTool && isWaitingOnChild
            ? LIVE_PARTICIPANT_STATE.WAITING
            : LIVE_PARTICIPANT_STATE.WORKING;
      } else if (isWaitingOnChild) {
        node.state = LIVE_PARTICIPANT_STATE.WAITING;
      } else if (isWorker && node.returned) {
        node.state = LIVE_PARTICIPANT_STATE.DONE;
      } else {
        node.state = LIVE_PARTICIPANT_STATE.IDLE;
      }
    } else if (isWorker) {
      if (hasUnrecoveredError) {
        node.state = LIVE_PARTICIPANT_STATE.ERROR;
      } else if (node.turnCount > 0 || node.handoffCount > 0) {
        node.state = LIVE_PARTICIPANT_STATE.DONE;
      } else {
        node.state = LIVE_PARTICIPANT_STATE.IDLE;
      }
    } else {
      node.state = LIVE_PARTICIPANT_STATE.IDLE;
    }
  });

  const rawChannels = nodes
    .map((node) => normalizeParticipantKey(node.channel))
    .filter(Boolean);
  const uniqueChannels = Array.from(new Set(rawChannels));
  const channels =
    uniqueChannels.length > 0
      ? uniqueChannels
      : defaultChannel
        ? [defaultChannel]
        : [];
  const hasMultipleChannels = uniqueChannels.length > 1;

  const agentParticipantCount = 1 + workers.length;
  const shouldShow = agentParticipantCount > 1 || handoffs.length > 0;

  return {
    shouldShow,
    isLive: effectiveIsLive,
    agentParticipantCount,
    caller: callerNode,
    coordinator: coordinatorNode,
    workers,
    nodes,
    handoffs,
    activeNodeId: effectiveIsLive ? activeNodeId : null,
    channels,
    hasMultipleChannels,
  };
}

export function turnMatchesParticipant(turn, participantId, model) {
  if (!participantId || !model) return true;
  if (!turn) return false;

  const role = turn.originalRole || turn.role;
  if (
    participantId === LIVE_PARTICIPANT_ROLE.CALLER &&
    (role === LIVE_TURN_ROLE.CALLER || role === "customer")
  ) {
    return true;
  }
  if (participantId === COORDINATOR_ID && role === LIVE_TURN_ROLE.AGENT) {
    return true;
  }
  if (role === LIVE_TURN_ROLE.WORKER) {
    const workerId = workerNodeIdFor(
      turn.speakerName ||
        turn.participant ||
        LIVE_PARTICIPANTS_COPY.defaultWorkerName,
    );
    if (workerId === participantId) return true;
  }

  const handoff = extractTurnHandoff(turn);
  if (handoff) {
    const matchedNode = model.nodes.find((node) => node.id === participantId);
    if (matchedNode) {
      const targetKey = normalizeParticipantKey(matchedNode.name);
      if (
        normalizeParticipantKey(handoff.from) === targetKey ||
        normalizeParticipantKey(handoff.to) === targetKey
      ) {
        return true;
      }
    }
  }

  return false;
}

function mapToolCallsForSequence(toolCalls, parentKey, baseSeconds, turnKey) {
  if (!Array.isArray(toolCalls) || toolCalls.length === 0) return [];
  return toolCalls.map((toolCall, toolIndex) => {
    const callKey = toolCall?.id
      ? `${turnKey}-${toolCall.id}`
      : `${turnKey}-tool-${toolIndex}`;
    return {
      id: callKey,
      key: callKey,
      name: normalizeLabel(toolCall?.name) || "tool",
      at: baseSeconds != null ? baseSeconds + (toolIndex + 1) * 0.01 : null,
      durationMs:
        typeof toolCall?.latency_ms === "number" &&
        Number.isFinite(toolCall.latency_ms)
          ? toolCall.latency_ms
          : null,
      input: parseToolPreview(toolCall?.args_preview),
      output: parseToolPreview(toolCall?.result_preview),
      inputOmitted: false,
      outputOmitted: false,
      failed: toolCall?.status === LIVE_TOOL_CALL_STATUS.ERROR,
      refused: false,
      reason: null,
      spanId: null,
      traceId: null,
      parentKey,
    };
  });
}

function stripInFlightLiveNoReply(seq, openRoundNumber) {
  if (!seq || openRoundNumber == null) return seq;
  const openStep = seq.steps.find(
    (step) =>
      step.kind === "message" &&
      step.turn === openRoundNumber &&
      step.answer?.kind === "none" &&
      step.answer?.label === SEQUENCE_COPY.noReply,
  );
  if (!openStep) return seq;

  const updatedSteps = seq.steps.map((step) =>
    step.n === openStep.n ? { ...step, answer: null } : step,
  );
  const updatedRows = seq.rows.filter(
    (row) => !(row.n === openStep.n && row.type === "none"),
  );
  const updatedProblems = seq.problems.filter(
    (problem) => problem.n !== openStep.n,
  );

  const byN = Object.fromEntries(updatedSteps.map((step) => [step.n, step]));
  const updatedChain = new Set();
  updatedProblems.forEach(({ n }) => {
    let cursor = byN[n];
    while (cursor && !updatedChain.has(cursor.n)) {
      updatedChain.add(cursor.n);
      cursor = cursor.parent != null ? byN[cursor.parent] : null;
    }
  });

  const updatedTurnGroups = (seq.turnGroups || []).map((group) => {
    if (group.turn !== openRoundNumber) return group;
    const hasOtherBadStep = group.steps.some((stepNumber) => {
      const step = byN[stepNumber];
      return Boolean(step && (step.bad || step.answer?.bad));
    });
    return { ...group, bad: hasOtherBadStep };
  });

  return {
    ...seq,
    steps: updatedSteps,
    rows: updatedRows,
    problems: updatedProblems,
    chain: updatedChain,
    turnGroups: updatedTurnGroups,
  };
}

export function buildLiveSequenceModel({
  run = null,
  trial = null,
  evidence = null,
  isLive = undefined,
  participants = null,
} = {}) {
  const model = deriveLiveParticipantsModel({
    run,
    trial,
    evidence,
    isLive,
    participants,
  });
  if (!model.shouldShow) return null;

  const orderedTurns = orderLiveTurns(evidence?.turns);
  if (orderedTurns.length === 0) return null;

  const declaredWorkerKeys = new Set(
    model.workers
      .filter((worker) => worker.declared)
      .map((worker) => normalizeParticipantKey(worker.name)),
  );
  const hasDeclaredList = declaredWorkerKeys.size > 0;
  const workerKeySet = new Set(
    model.workers.map((worker) => normalizeParticipantKey(worker.name)),
  );

  const rounds = [];
  let currentRound = null;
  const openWorkerBlocks = new Map();
  const blocksByKey = new Map();
  const lastBlockByWorkerKey = new Map();
  const blockByWorkerToolId = new Map();
  const sourceTurnIndexByKey = new Map();
  let handoffCounter = 0;

  const ensureRound = (startSeconds, sourceTurnIndex = null) => {
    if (!currentRound) {
      currentRound = {
        n: rounds.length + 1,
        at: startSeconds ?? 0,
        request: null,
        reply: null,
        replyAt: null,
        workers: [],
        own: [],
        untied: [],
      };
      rounds.push(currentRound);
      if (sourceTurnIndex != null) {
        sourceTurnIndexByKey.set(`turn-${currentRound.n}`, sourceTurnIndex);
      }
    }
    return currentRound;
  };

  const isAncestorBlock = (candidateAncestorKey, block) => {
    if (!candidateAncestorKey || !block) return false;
    const visited = new Set();
    let cursorKey = block.parentKey;
    while (cursorKey && !visited.has(cursorKey)) {
      if (cursorKey === candidateAncestorKey) return true;
      visited.add(cursorKey);
      cursorKey = blocksByKey.get(cursorKey)?.parentKey ?? null;
    }
    return false;
  };

  const createWorkerBlock = (
    round,
    workerName,
    {
      parentId = null,
      parentKey = null,
      delegatedAt = null,
      task = null,
      sourceTurnIndex = null,
    } = {},
  ) => {
    const key = normalizeParticipantKey(workerName);
    handoffCounter += 1;
    const blockKey = `live-handoff-${round.n}-${handoffCounter}`;
    const block = {
      id: workerNodeIdFor(workerName),
      key: blockKey,
      name: workerName,
      undeclared: hasDeclaredList && !declaredWorkerKeys.has(key),
      state: "unknown",
      parentKey,
      transfer: false,
      unknownParent: false,
      parentId,
      delegatedAt,
      endedAt: null,
      task,
      taskShown: null,
      result: null,
      resultShown: null,
      recorded: true,
      endState: null,
      usage: null,
      spanId: null,
      traceId: null,
      calls: [],
      _hasWorkerActivity: false,
      _delegatedToChild: false,
      _returned: false,
      _progressText: [],
      _observedEnd: null,
      _returnFallbackResult: null,
      _toolStatuses: new Map(),
    };
    round.workers.push(block);
    openWorkerBlocks.set(key, block);
    blocksByKey.set(blockKey, block);
    lastBlockByWorkerKey.set(key, block);
    if (sourceTurnIndex != null) {
      sourceTurnIndexByKey.set(blockKey, sourceTurnIndex);
    }
    return block;
  };

  const openWorkerBlockForDelegation = (
    round,
    workerName,
    {
      parentId = null,
      parentKey = null,
      delegatedAt = null,
      task = null,
      sourceTurnIndex = null,
    } = {},
  ) => {
    const key = normalizeParticipantKey(workerName);
    const existing = openWorkerBlocks.get(key);
    if (existing && !existing._hasWorkerActivity) {
      if (task && !existing.task) existing.task = task;
      if (parentId && !existing.parentId) {
        existing.parentId = parentId;
        existing.parentKey = parentKey;
      }
      return existing;
    }
    if (existing) {
      existing._returned = true;
    }
    return createWorkerBlock(round, workerName, {
      parentId,
      parentKey,
      delegatedAt,
      task,
      sourceTurnIndex,
    });
  };

  const getOrCreateBlockForSpeakingWorker = (
    round,
    workerName,
    { delegatedAt = null, task = null, sourceTurnIndex = null } = {},
  ) => {
    const key = normalizeParticipantKey(workerName);
    const existing = openWorkerBlocks.get(key);
    if (existing) {
      if (task && !existing.task) existing.task = task;
      return existing;
    }
    return createWorkerBlock(round, workerName, {
      delegatedAt,
      task,
      sourceTurnIndex,
    });
  };

  const closeWorkerBlock = (
    workerKey,
    { endedAt = null, fallbackResult = null } = {},
  ) => {
    const openBlock = openWorkerBlocks.get(workerKey);
    if (!openBlock) return null;
    openBlock._returned = true;
    if (endedAt != null) {
      openBlock._observedEnd = Math.max(
        openBlock._observedEnd ?? endedAt,
        endedAt,
      );
    }
    if (fallbackResult && !openBlock._returnFallbackResult) {
      openBlock._returnFallbackResult = fallbackResult;
    }
    openWorkerBlocks.delete(workerKey);
    return openBlock;
  };

  const applyHandoff = (
    round,
    handoff,
    {
      delegationAt = null,
      returnAt = null,
      fallbackTask = null,
      sourceTurnIndex = null,
    } = {},
  ) => {
    if (!handoff) return;
    const fromKey = normalizeParticipantKey(handoff.from);
    const toKey = normalizeParticipantKey(handoff.to);
    if (!fromKey || !toKey || fromKey === toKey) return;

    const fromIsWorker = workerKeySet.has(fromKey);
    const toIsWorker = workerKeySet.has(toKey);
    const resolvedTask =
      handoff.reason ||
      fallbackTask ||
      LIVE_PARTICIPANTS_COPY.handoffArrowLabel(handoff.from, handoff.to);

    if (!fromIsWorker && toIsWorker) {
      openWorkerBlockForDelegation(round, handoff.to, {
        parentId: null,
        parentKey: null,
        delegatedAt: delegationAt ?? round.at,
        task: resolvedTask,
        sourceTurnIndex,
      });
      return;
    }

    if (fromIsWorker && !toIsWorker) {
      closeWorkerBlock(fromKey, {
        endedAt: returnAt ?? delegationAt,
        fallbackResult: handoff.reason || null,
      });
      return;
    }

    if (fromIsWorker && toIsWorker) {
      const fromBlock = openWorkerBlocks.get(fromKey);
      const toBlock = openWorkerBlocks.get(toKey);
      const isReturnToAncestor =
        fromBlock != null &&
        (fromBlock.parentId === workerNodeIdFor(handoff.to) ||
          (toBlock != null && isAncestorBlock(toBlock.key, fromBlock)));

      if (isReturnToAncestor) {
        closeWorkerBlock(fromKey, {
          endedAt: returnAt ?? delegationAt,
          fallbackResult: handoff.reason || null,
        });
        return;
      }

      const parentBlock =
        fromBlock || lastBlockByWorkerKey.get(fromKey) || null;
      if (parentBlock) {
        parentBlock._delegatedToChild = true;
      }
      openWorkerBlockForDelegation(round, handoff.to, {
        parentId: workerNodeIdFor(handoff.from),
        parentKey: parentBlock?.key ?? null,
        delegatedAt: delegationAt ?? round.at,
        task: resolvedTask,
        sourceTurnIndex,
      });
    }
  };

  const recordWorkerTurnActivity = (
    round,
    turn,
    workerName,
    {
      startSeconds,
      endSeconds,
      text,
      turnKey,
      sourceTurnIndex,
      handoff = null,
    },
  ) => {
    const workerKey = normalizeParticipantKey(workerName);
    const rawToolCalls = Array.isArray(turn?.tool_calls) ? turn.tool_calls : [];

    // Phase 1: apply any known tool-call updates directly to their owning
    // delegation blocks before deciding whether remaining activity needs a block.
    const matchedOwnerBlocks = new Set();
    const pendingSettledOwners = new Set();
    const unmatchedRawTools = [];
    const settledAt = endSeconds ?? startSeconds;

    rawToolCalls.forEach((rawTool, toolIndex) => {
      const rawToolId = rawTool?.id != null ? String(rawTool.id) : null;
      const ownerBlock =
        rawToolId != null
          ? blockByWorkerToolId.get(`${workerKey}::${rawToolId}`) || null
          : null;
      if (!ownerBlock) {
        unmatchedRawTools.push({ rawTool, toolIndex });
        return;
      }

      matchedOwnerBlocks.add(ownerBlock);
      const wasPending =
        ownerBlock._toolStatuses.get(rawToolId) ===
        LIVE_TOOL_CALL_STATUS.PENDING;
      if (wasPending) {
        pendingSettledOwners.add(ownerBlock);
      }

      const [mappedCall] = mapToolCallsForSequence(
        [rawTool],
        ownerBlock.key,
        startSeconds ?? ownerBlock.delegatedAt ?? round.at,
        `${turnKey}-known-${toolIndex}`,
      );
      ownerBlock._toolStatuses.set(
        rawToolId,
        rawTool?.status || LIVE_TOOL_CALL_STATUS.OK,
      );
      const existingIndex = ownerBlock.calls.findIndex(
        (candidate) => candidate._rawToolId === rawToolId,
      );
      const callWithRawId = {
        ...mappedCall,
        parentKey: ownerBlock.key,
        _rawToolId: rawToolId,
      };
      if (existingIndex >= 0) {
        const existingCall = ownerBlock.calls[existingIndex];
        callWithRawId.id = existingCall.id;
        callWithRawId.key = existingCall.key;
        ownerBlock.calls[existingIndex] = callWithRawId;
      } else {
        ownerBlock.calls.push(callWithRawId);
      }
      sourceTurnIndexByKey.set(callWithRawId.key, sourceTurnIndex);
      ownerBlock._hasWorkerActivity = true;
      if (settledAt != null) {
        ownerBlock._observedEnd = Math.max(
          ownerBlock._observedEnd ?? settledAt,
          settledAt,
        );
      }
    });

    // Pure status-only update spanning one or more existing owner blocks:
    // never invent a new delegation.
    if (
      !text &&
      !handoff &&
      unmatchedRawTools.length === 0 &&
      matchedOwnerBlocks.size > 0
    ) {
      return null;
    }

    // Text-bearing completion settling pending tool(s) on known owner block(s):
    // attach completion text to the settled owner(s) without altering a newer
    // open delegation or inventing a new one.
    if (
      text &&
      !handoff &&
      unmatchedRawTools.length === 0 &&
      pendingSettledOwners.size > 0
    ) {
      pendingSettledOwners.forEach((ownerBlock) => {
        ownerBlock._progressText.push(text);
        if (settledAt != null) {
          ownerBlock._observedEnd = Math.max(
            ownerBlock._observedEnd ?? settledAt,
            settledAt,
          );
        }
      });
      return null;
    }

    // Phase 2: attach remaining new worker activity to the open block (or open one).
    const block = getOrCreateBlockForSpeakingWorker(round, workerName, {
      delegatedAt: startSeconds ?? round.at,
      task: round.request || LIVE_PARTICIPANTS_COPY.defaultWorkerName,
      sourceTurnIndex,
    });

    if (unmatchedRawTools.length > 0) {
      const unmatchedCalls = mapToolCallsForSequence(
        unmatchedRawTools.map((entry) => entry.rawTool),
        block.key,
        startSeconds ?? block.delegatedAt ?? round.at,
        turnKey,
      );
      unmatchedCalls.forEach((call, idx) => {
        const { rawTool } = unmatchedRawTools[idx];
        const rawToolId = rawTool?.id != null ? String(rawTool.id) : null;
        const statusKey = rawToolId || call.id;
        block._toolStatuses.set(
          statusKey,
          rawTool?.status || LIVE_TOOL_CALL_STATUS.OK,
        );
        if (rawToolId) {
          blockByWorkerToolId.set(`${workerKey}::${rawToolId}`, block);
          const callWithRawId = { ...call, _rawToolId: rawToolId };
          sourceTurnIndexByKey.set(callWithRawId.key, sourceTurnIndex);
          block.calls.push(callWithRawId);
          return;
        }
        sourceTurnIndexByKey.set(call.key, sourceTurnIndex);
        block.calls.push(call);
      });
    }

    block._hasWorkerActivity = true;

    if (text) {
      block._progressText.push(text);
    }

    const turnObservedEnd =
      endSeconds != null ? endSeconds : text ? startSeconds : null;
    if (turnObservedEnd != null) {
      block._observedEnd = Math.max(
        block._observedEnd ?? turnObservedEnd,
        turnObservedEnd,
      );
    }

    return block;
  };

  orderedTurns.forEach((turn, arrayIndex) => {
    const startSeconds = toSafeSeconds(turn?.start_ms);
    const endSeconds = toSafeSeconds(turn?.end_ms);
    const text = normalizeLabel(turn?.text);
    const handoff = extractTurnHandoff(turn);
    const turnKey = `live-turn-${turn?.turn ?? arrayIndex}-${arrayIndex}`;

    if (turn?.role === LIVE_TURN_ROLE.CALLER) {
      currentRound = {
        n: rounds.length + 1,
        at: startSeconds ?? 0,
        request: text || null,
        reply: null,
        replyAt: null,
        workers: [],
        own: [],
        untied: [],
      };
      rounds.push(currentRound);
      sourceTurnIndexByKey.set(`turn-${currentRound.n}`, arrayIndex);
      return;
    }

    const round = ensureRound(startSeconds, arrayIndex);

    if (turn?.role === LIVE_TURN_ROLE.AGENT) {
      const ownCalls = mapToolCallsForSequence(
        turn?.tool_calls,
        null,
        startSeconds ?? round.at,
        turnKey,
      );
      ownCalls.forEach((call) => {
        sourceTurnIndexByKey.set(call.key, arrayIndex);
      });
      round.own.push(...ownCalls);

      if (handoff) {
        applyHandoff(round, handoff, {
          delegationAt: startSeconds ?? round.at,
          returnAt: startSeconds ?? endSeconds,
          fallbackTask: text,
          sourceTurnIndex: arrayIndex,
        });
      }

      if (text) {
        round.reply = text;
        round.replyAt = endSeconds ?? startSeconds ?? round.at;
      }
      return;
    }

    if (turn?.role === LIVE_TURN_ROLE.WORKER) {
      const workerName =
        normalizeLabel(turn?.participant) ||
        LIVE_PARTICIPANTS_COPY.defaultWorkerName;
      const workerKey = normalizeParticipantKey(workerName);
      const isIncomingToSpeaker = Boolean(
        handoff && normalizeParticipantKey(handoff.to) === workerKey,
      );

      if (isIncomingToSpeaker) {
        applyHandoff(round, handoff, {
          delegationAt: startSeconds ?? round.at,
          returnAt: startSeconds ?? endSeconds,
          sourceTurnIndex: arrayIndex,
        });
        recordWorkerTurnActivity(round, turn, workerName, {
          startSeconds,
          endSeconds,
          text,
          turnKey,
          sourceTurnIndex: arrayIndex,
          handoff,
        });
        return;
      }

      recordWorkerTurnActivity(round, turn, workerName, {
        startSeconds,
        endSeconds,
        text,
        turnKey,
        sourceTurnIndex: arrayIndex,
        handoff,
      });

      if (handoff) {
        applyHandoff(round, handoff, {
          delegationAt: startSeconds ?? round.at,
          returnAt: endSeconds ?? startSeconds,
          fallbackTask: text,
          sourceTurnIndex: arrayIndex,
        });
      }
      return;
    }

    if (handoff) {
      applyHandoff(round, handoff, {
        delegationAt: startSeconds ?? round.at,
        returnAt: startSeconds ?? endSeconds,
        fallbackTask: text,
        sourceTurnIndex: arrayIndex,
      });
    }
  });

  const allBlocks = rounds.flatMap((round) => round.workers);
  const progressTextByKey = new Map();
  rounds.forEach((round) => {
    round.workers.forEach((block) => {
      const toolStatuses = Array.from(block._toolStatuses.values());
      const hasPendingTool = toolStatuses.some(
        (status) => status === LIVE_TOOL_CALL_STATUS.PENDING,
      );
      const hasFailedCall =
        toolStatuses.some((status) => status === LIVE_TOOL_CALL_STATUS.ERROR) ||
        block.calls.some((call) => call.failed);
      const combinedText = block._progressText.join("\n") || null;

      if (model.isLive) {
        if (block._returned && !hasPendingTool) {
          block.result = combinedText || block._returnFallbackResult || null;
          block.endedAt = block._observedEnd;
          block.state = hasFailedCall ? "failed" : "done";
        } else {
          block.result = null;
          block.endedAt = null;
          block.state = "unknown";
          if (combinedText) {
            progressTextByKey.set(block.key, combinedText);
          }
        }
      } else {
        block.result = combinedText || block._returnFallbackResult || null;
        block.endedAt = block._observedEnd;
        if (hasFailedCall) {
          block.state = "failed";
        } else if (block.result || block._returned) {
          block.state = "done";
        } else if (block._delegatedToChild) {
          const childBlocks = allBlocks.filter(
            (candidate) => candidate.parentKey === block.key,
          );
          const childEnd = childBlocks.reduce(
            (latest, child) =>
              Math.max(
                latest,
                child._observedEnd ?? child.endedAt ?? child.delegatedAt ?? 0,
              ),
            block.delegatedAt ?? 0,
          );
          if (block.endedAt == null && childEnd > 0) {
            block.endedAt = childEnd;
          }
          block.state = "done";
        } else {
          block.state = "timeout";
        }
      }

      block.calls.forEach((call) => {
        delete call._rawToolId;
      });
      delete block._hasWorkerActivity;
      delete block._delegatedToChild;
      delete block._returned;
      delete block._progressText;
      delete block._observedEnd;
      delete block._returnFallbackResult;
      delete block._toolStatuses;
    });
  });

  const rawSeq = sequenceOf(
    {
      coordinator: {
        id: COORDINATOR_ID,
        name: model.coordinator.name,
      },
      turns: rounds,
    },
    { callerName: model.caller.name },
  );

  if (!rawSeq || rawSeq.steps.length === 0) return null;

  const annotatedSeq = {
    ...rawSeq,
    steps: rawSeq.steps.map((step) => {
      const sourceTurnIndex = sourceTurnIndexByKey.get(step.key);
      const progressText = progressTextByKey.get(step.key);
      if (sourceTurnIndex == null && progressText == null) return step;
      return {
        ...step,
        ...(sourceTurnIndex != null ? { sourceTurnIndex } : {}),
        ...(progressText != null ? { progressText } : {}),
      };
    }),
  };

  const lastRound = rounds[rounds.length - 1];
  if (model.isLive && lastRound?.request && !lastRound.reply) {
    return stripInFlightLiveNoReply(annotatedSeq, lastRound.n);
  }

  return annotatedSeq;
}

export function findTurnIndexForSequenceStep(orderedTurns, stepLocation) {
  if (
    !Array.isArray(orderedTurns) ||
    orderedTurns.length === 0 ||
    !stepLocation
  ) {
    return -1;
  }

  if (
    typeof stepLocation.sourceTurnIndex === "number" &&
    Number.isInteger(stepLocation.sourceTurnIndex) &&
    stepLocation.sourceTurnIndex >= 0 &&
    stepLocation.sourceTurnIndex < orderedTurns.length
  ) {
    return stepLocation.sourceTurnIndex;
  }

  const targetAt =
    typeof stepLocation.at === "number" && Number.isFinite(stepLocation.at)
      ? stepLocation.at
      : null;

  if (targetAt != null) {
    let bestIndex = -1;
    let bestDelta = Infinity;
    orderedTurns.forEach((turn, index) => {
      const startSeconds = toSafeSeconds(turn?.start_ms);
      if (startSeconds == null) return;
      const delta = Math.abs(startSeconds - targetAt);
      if (delta < bestDelta) {
        bestDelta = delta;
        bestIndex = index;
      }
    });
    if (bestIndex >= 0 && bestDelta <= 1.0) {
      return bestIndex;
    }
  }

  const targetRound =
    typeof stepLocation.turn === "number" && Number.isFinite(stepLocation.turn)
      ? stepLocation.turn
      : null;
  if (targetRound != null && targetRound >= 1) {
    let seenCallerTurns = 0;
    for (let index = 0; index < orderedTurns.length; index += 1) {
      if (orderedTurns[index]?.role === LIVE_TURN_ROLE.CALLER) {
        seenCallerTurns += 1;
        if (seenCallerTurns === targetRound) return index;
      }
    }
  }

  return 0;
}
