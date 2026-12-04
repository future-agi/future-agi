import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import { useLiveRunSocket } from "src/hooks/useLiveRunSocket";
import axios from "src/utils/axios";
import logger from "src/utils/logger";
import {
  FINAL_LIVE_TRIAL_STATES,
  LIVE_EVENTS_DEFAULT_LIMIT,
  LIVE_EVENTS_MAX_PAGES,
  LIVE_LISTEN_UNAVAILABLE_REASON,
  LIVE_POLL_INTERVAL_MS,
  LIVE_RUN_STATUS,
  LIVE_TERMINAL_STAGE,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
  LIVE_VIEW_EVENT_TYPE,
  isTerminalLiveRunStatus,
} from "./liveRun.constants";

export {
  LIVE_EVENTS_DEFAULT_LIMIT,
  LIVE_LISTEN_UNAVAILABLE_REASON,
  LIVE_POLL_INTERVAL_MS,
  LIVE_RUN_STATUS,
  LIVE_SOCKET_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
  LIVE_VIEW_EVENT_TYPE,
  LIVE_WS_FRAME_TYPE,
  TERMINAL_LIVE_RUN_STATUSES,
  isTerminalLiveRunStatus,
} from "./liveRun.constants";

const EMPTY_TRIALS = Object.freeze([]);
const EMPTY_TURNS = Object.freeze([]);
const EMPTY_LIST = Object.freeze([]);

export const liveRunSnapshotPath = (executionId) =>
  apiPath("/simulate/v3/test-executions/{test_execution_id}/live/", {
    test_execution_id: executionId,
  });

export const liveRunEventsPath = (executionId) =>
  apiPath("/simulate/v3/test-executions/{test_execution_id}/live/events/", {
    test_execution_id: executionId,
  });

export const liveTrialEvidencePath = (executionId, callExecutionId) =>
  apiPath(
    "/simulate/v3/test-executions/{test_execution_id}/live/trials/{call_execution_id}/",
    {
      test_execution_id: executionId,
      call_execution_id: callExecutionId,
    },
  );

export const liveRunKey = (executionId) => ["simulation-live-run", executionId];

export const liveRunTrialsKeyPrefix = (executionId) => [
  "simulation-live-trial",
  executionId,
];

export const liveTrialEvidenceKey = (executionId, callExecutionId) => [
  "simulation-live-trial",
  executionId,
  callExecutionId,
];

/**
 * Parses an opaque numeric cursor string into a non-negative integer sequence.
 * @param {string|number|null|undefined} cursor
 * @returns {number}
 */
export function parseLiveCursor(cursor) {
  if (typeof cursor === "number" && Number.isFinite(cursor) && cursor >= 0) {
    return Math.floor(cursor);
  }
  if (typeof cursor === "string" && /^\d+$/.test(cursor.trim())) {
    return Number.parseInt(cursor.trim(), 10);
  }
  return 0;
}

function maxIsoTimestamp(current, candidate) {
  if (typeof candidate !== "string" || candidate.length === 0) {
    return current;
  }
  if (typeof current !== "string" || current.length === 0) {
    return candidate;
  }
  const currentMs = Date.parse(current);
  const candidateMs = Date.parse(candidate);
  if (Number.isNaN(currentMs) || Number.isNaN(candidateMs)) {
    return candidate > current ? candidate : current;
  }
  return candidateMs >= currentMs ? candidate : current;
}

function isTrialFinalized(trial) {
  return trial.verdict !== null || FINAL_LIVE_TRIAL_STATES.has(trial.state);
}

function extractScenarioKey(event) {
  if (typeof event.scenario_key === "string" && event.scenario_key.length > 0) {
    return event.scenario_key;
  }
  const payloadKey = event.payload?.scenario_key;
  if (typeof payloadKey === "string" && payloadKey.length > 0) {
    return payloadKey;
  }
  return null;
}

function normalizeOrderedEvents(events, minSeqExclusive = 0) {
  const seenSeqs = new Set();
  const filtered = [];

  for (const event of events) {
    if (!event || typeof event !== "object") continue;
    const hasNumericSeq =
      typeof event.seq === "number" && Number.isFinite(event.seq);
    if (hasNumericSeq) {
      if (event.seq <= minSeqExclusive || seenSeqs.has(event.seq)) continue;
      seenSeqs.add(event.seq);
    }
    filtered.push(event);
  }

  return filtered
    .map((event, index) => ({ event, index }))
    .sort((left, right) => {
      const leftSeq =
        typeof left.event.seq === "number" && Number.isFinite(left.event.seq)
          ? left.event.seq
          : Number.MAX_SAFE_INTEGER;
      const rightSeq =
        typeof right.event.seq === "number" && Number.isFinite(right.event.seq)
          ? right.event.seq
          : Number.MAX_SAFE_INTEGER;
      if (leftSeq !== rightSeq) return leftSeq - rightSeq;
      return left.index - right.index;
    })
    .map((entry) => entry.event);
}

/**
 * Recomputes run counts and critical counts from trial rows so contract
 * invariants hold after live trial transitions.
 * @param {Array<Object>} trials
 * @returns {{ counts: Object, critical: Object }}
 */
export function computeLiveRunCounts(trials) {
  let queued = 0;
  let running = 0;
  let grading = 0;
  let passed = 0;
  let failed = 0;
  let notScored = 0;
  let interrupted = 0;
  let notStarted = 0;

  let criticalTotal = 0;
  let criticalPassed = 0;
  let criticalFailed = 0;

  for (const trial of trials) {
    if (trial.critical) {
      criticalTotal += 1;
    }

    switch (trial.state) {
      case LIVE_TRIAL_STATE.QUEUED:
        queued += 1;
        break;
      case LIVE_TRIAL_STATE.RUNNING:
        running += 1;
        break;
      case LIVE_TRIAL_STATE.GRADING:
        grading += 1;
        break;
      case LIVE_TRIAL_STATE.DONE:
        if (trial.verdict === LIVE_TRIAL_VERDICT.PASSED) {
          passed += 1;
          if (trial.critical) criticalPassed += 1;
        } else if (trial.verdict === LIVE_TRIAL_VERDICT.FAILED) {
          failed += 1;
          if (trial.critical) criticalFailed += 1;
        } else {
          notScored += 1;
        }
        break;
      case LIVE_TRIAL_STATE.INTERRUPTED:
        interrupted += 1;
        break;
      case LIVE_TRIAL_STATE.NOT_STARTED:
        notStarted += 1;
        break;
      default:
        notStarted += 1;
        break;
    }
  }

  const done = passed + failed + notScored;
  const total = queued + running + grading + done + interrupted + notStarted;

  return {
    counts: {
      total,
      queued,
      running,
      grading,
      done,
      passed,
      failed,
      not_scored: notScored,
      interrupted,
      not_started: notStarted,
    },
    critical: {
      total: criticalTotal,
      passed: criticalPassed,
      failed: criticalFailed,
    },
  };
}

function turnKeyFor(scenarioKey, turnIndex) {
  return `${scenarioKey}::${turnIndex}`;
}

function buildLiveTurn(payload, fallbackScenarioKey) {
  return {
    scenario_key: payload.scenario_key ?? fallbackScenarioKey ?? "",
    turn: payload.turn,
    role: payload.role,
    participant: payload.participant,
    start_ms: payload.start_ms,
    end_ms: payload.end_ms,
    text: payload.text,
    truncated: payload.truncated,
    interrupted: payload.interrupted,
    tool_calls: Array.isArray(payload.tool_calls) ? payload.tool_calls : [],
    handoff: payload.handoff ?? null,
  };
}

function mergeLiveTrialTurns(evidence, extraTurns) {
  const turnsByKey = new Map();
  for (const turn of evidence.turns) {
    turnsByKey.set(turnKeyFor(turn.scenario_key, turn.turn), turn);
  }

  let added = false;
  for (const turn of extraTurns) {
    const key = turnKeyFor(turn.scenario_key, turn.turn);
    if (!turnsByKey.has(key)) {
      turnsByKey.set(key, turn);
      added = true;
    }
  }

  if (!added) return evidence;

  const sortedTurns = Array.from(turnsByKey.values()).sort(
    (left, right) => left.turn - right.turn,
  );
  return {
    ...evidence,
    turns: sortedTurns,
  };
}

/**
 * Pure reducer that applies ordered live events onto a LiveRunSnapshotApi
 * without mutating the input. Deduplicates by `seq` and `(scenario_key, turn)`,
 * preserves finalized trial receipts, and keeps run count invariants intact.
 *
 * @param {?Object} snapshot
 * @param {Array<Object>} events
 * @returns {?Object}
 */
export function applyLiveEventsToSnapshot(snapshot, events) {
  if (!snapshot || !Array.isArray(events) || events.length === 0) {
    return snapshot;
  }

  const currentCursorSeq = parseLiveCursor(snapshot.cursor);
  const orderedEvents = normalizeOrderedEvents(events, currentCursorSeq);
  if (orderedEvents.length === 0) {
    return snapshot;
  }

  let nextCursorSeq = currentCursorSeq;
  let nextServerNow = snapshot.server_now;
  let nextRun = { ...snapshot.run };
  const nextTrials = snapshot.trials.map((trial) => trial);
  const trialIndexByKey = new Map();
  nextTrials.forEach((trial, index) => {
    trialIndexByKey.set(trial.scenario_key, index);
  });

  let trialsChanged = false;
  const seenTurns = new Set();

  const updateTrial = (scenarioKey, updater) => {
    if (!scenarioKey) return;
    const trialIndex = trialIndexByKey.get(scenarioKey);
    if (trialIndex === undefined) return;
    const currentTrial = nextTrials[trialIndex];
    if (isTrialFinalized(currentTrial)) return;
    const updatedTrial = updater(currentTrial);
    if (updatedTrial !== currentTrial) {
      nextTrials[trialIndex] = updatedTrial;
      trialsChanged = true;
    }
  };

  const promoteQueuedRunToRunning = () => {
    if (nextRun.status === LIVE_RUN_STATUS.QUEUED) {
      nextRun.status = LIVE_RUN_STATUS.RUNNING;
    }
  };

  for (const event of orderedEvents) {
    if (typeof event.seq === "number" && event.seq > nextCursorSeq) {
      nextCursorSeq = event.seq;
    }
    if (typeof event.at === "string" && event.at.length > 0) {
      nextRun.last_event_at = maxIsoTimestamp(nextRun.last_event_at, event.at);
      nextServerNow = maxIsoTimestamp(nextServerNow, event.at);
    }

    const payload =
      event.payload && typeof event.payload === "object" ? event.payload : null;
    const scenarioKey = extractScenarioKey(event);

    switch (event.type) {
      case LIVE_VIEW_EVENT_TYPE.STAGE_CHANGED: {
        if (payload?.to === LIVE_RUN_STATUS.RUNNING) {
          promoteQueuedRunToRunning();
        }
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.HEARTBEAT: {
        const activeKeys = Array.isArray(payload?.active) ? payload.active : [];
        if (activeKeys.length > 0) {
          promoteQueuedRunToRunning();
        }
        for (const activeKey of activeKeys) {
          updateTrial(activeKey, (trial) => {
            if (trial.state !== LIVE_TRIAL_STATE.QUEUED) return trial;
            return {
              ...trial,
              state: LIVE_TRIAL_STATE.RUNNING,
              started_at: trial.started_at ?? event.at ?? null,
            };
          });
        }
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.SCENARIO_STARTED:
      case LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED: {
        promoteQueuedRunToRunning();
        updateTrial(scenarioKey, (trial) => {
          const nextStartedAt = trial.started_at ?? event.at ?? null;
          if (
            trial.state === LIVE_TRIAL_STATE.RUNNING &&
            trial.started_at === nextStartedAt
          ) {
            return trial;
          }
          return {
            ...trial,
            state: LIVE_TRIAL_STATE.RUNNING,
            started_at: nextStartedAt,
          };
        });
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.CALL_CONNECTED: {
        promoteQueuedRunToRunning();
        updateTrial(scenarioKey, (trial) => {
          if (trial.state !== LIVE_TRIAL_STATE.QUEUED) return trial;
          return {
            ...trial,
            state: LIVE_TRIAL_STATE.RUNNING,
            started_at: trial.started_at ?? event.at ?? null,
          };
        });
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN: {
        promoteQueuedRunToRunning();
        const turnIndex = payload?.turn;
        const hasValidTurn =
          typeof turnIndex === "number" &&
          Number.isInteger(turnIndex) &&
          turnIndex >= 0;
        if (scenarioKey && hasValidTurn) {
          const dedupeKey = turnKeyFor(scenarioKey, turnIndex);
          if (seenTurns.has(dedupeKey)) break;
          seenTurns.add(dedupeKey);
        }
        updateTrial(scenarioKey, (trial) => {
          const nextState =
            trial.state === LIVE_TRIAL_STATE.QUEUED
              ? LIVE_TRIAL_STATE.RUNNING
              : trial.state;
          const nextStartedAt =
            nextState === LIVE_TRIAL_STATE.RUNNING
              ? trial.started_at ?? event.at ?? null
              : trial.started_at;
          const nextTurnCount = hasValidTurn
            ? Math.max(trial.turn_count, turnIndex + 1)
            : trial.turn_count;
          if (
            nextState === trial.state &&
            nextStartedAt === trial.started_at &&
            nextTurnCount === trial.turn_count
          ) {
            return trial;
          }
          return {
            ...trial,
            state: nextState,
            started_at: nextStartedAt,
            turn_count: nextTurnCount,
          };
        });
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.SCENARIO_GRADING: {
        updateTrial(scenarioKey, (trial) => {
          if (trial.state === LIVE_TRIAL_STATE.GRADING) return trial;
          return {
            ...trial,
            state: LIVE_TRIAL_STATE.GRADING,
          };
        });
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.PROVIDER_PAUSED: {
        if (
          !isTerminalLiveRunStatus(nextRun.status) &&
          payload?.provider &&
          payload.status_code != null
        ) {
          nextRun.pause = {
            provider: payload.provider,
            status_code: payload.status_code,
            retry_after_s: payload.retry_after_s,
            since: event.at ?? nextRun.last_event_at ?? nextServerNow,
          };
        }
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.PROVIDER_RESUMED: {
        if (
          nextRun.pause &&
          (!payload?.provider || nextRun.pause.provider === payload.provider)
        ) {
          nextRun.pause = null;
        }
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.CALL_MONITOR: {
        const trialIndex = scenarioKey
          ? trialIndexByKey.get(scenarioKey)
          : undefined;
        const trialFinalized =
          trialIndex !== undefined && isTrialFinalized(nextTrials[trialIndex]);
        if (!isTerminalLiveRunStatus(nextRun.status) && !trialFinalized) {
          nextRun.listen_live = {
            available: true,
            reason: null,
          };
        }
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.TERMINAL: {
        nextRun.pause = null;
        nextRun.ended_at = nextRun.ended_at ?? event.at ?? null;
        nextRun.listen_live = {
          available: false,
          reason: LIVE_LISTEN_UNAVAILABLE_REASON.CALL_ENDED,
        };
        if (!isTerminalLiveRunStatus(nextRun.status)) {
          if (payload?.stage === LIVE_TERMINAL_STAGE.COMPLETED) {
            nextRun.status = LIVE_RUN_STATUS.COMPLETED;
          } else if (payload?.stage === LIVE_TERMINAL_STAGE.FAILED) {
            nextRun.status = LIVE_RUN_STATUS.FAILED;
          } else if (payload?.stage === LIVE_TERMINAL_STAGE.CANCELED) {
            // Never mark a user-requested stop as confirmed "stopped" before
            // the authoritative server snapshot confirms provider/sandbox cleanup.
            if (nextRun.status !== LIVE_RUN_STATUS.STOP_REQUESTED) {
              nextRun.status = LIVE_RUN_STATUS.INTERRUPTED;
            }
          }
        }
        break;
      }

      default:
        break;
    }
  }

  if (trialsChanged && nextTrials.length > 0) {
    const recomputed = computeLiveRunCounts(nextTrials);
    nextRun = {
      ...nextRun,
      counts: recomputed.counts,
      critical: recomputed.critical,
    };
  }

  const nextCursor =
    nextCursorSeq > currentCursorSeq ? String(nextCursorSeq) : snapshot.cursor;

  return {
    ...snapshot,
    cursor: nextCursor,
    server_now: nextServerNow,
    run: nextRun,
    trials: trialsChanged ? nextTrials : snapshot.trials,
  };
}

/**
 * Pure reducer that merges live turn/lifecycle events into a per-trial
 * LiveTrialEvidenceResponseApi payload. Finalized trials (`final === true`)
 * are immutable because receipts are authoritative over live projections.
 *
 * @param {?Object} trialEvidence
 * @param {Array<Object>} events
 * @param {?string} [scenarioKey]
 * @returns {?Object}
 */
export function applyLiveEventsToTrial(
  trialEvidence,
  events,
  scenarioKey = null,
) {
  if (
    !trialEvidence ||
    trialEvidence.final === true ||
    !Array.isArray(events) ||
    events.length === 0
  ) {
    return trialEvidence;
  }

  const orderedEvents = normalizeOrderedEvents(events, 0);
  if (orderedEvents.length === 0) {
    return trialEvidence;
  }

  const existingTurns = Array.isArray(trialEvidence.turns)
    ? trialEvidence.turns
    : [];
  const targetScenarioKey =
    scenarioKey ?? existingTurns[0]?.scenario_key ?? null;

  const turnsByKey = new Map();
  for (const turn of existingTurns) {
    turnsByKey.set(turnKeyFor(turn.scenario_key, turn.turn), turn);
  }

  let turnsChanged = false;
  let nextListen = trialEvidence.listen;
  let listenChanged = false;

  for (const event of orderedEvents) {
    const eventScenarioKey = extractScenarioKey(event);
    if (
      targetScenarioKey &&
      event.type !== LIVE_VIEW_EVENT_TYPE.TERMINAL &&
      eventScenarioKey !== targetScenarioKey
    ) {
      continue;
    }

    if (event.type === LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN) {
      const payload =
        event.payload && typeof event.payload === "object"
          ? event.payload
          : null;
      if (
        !payload ||
        typeof payload.turn !== "number" ||
        !Number.isInteger(payload.turn) ||
        payload.turn < 0
      ) {
        continue;
      }
      const turnScenarioKey =
        payload.scenario_key ?? eventScenarioKey ?? targetScenarioKey ?? "";
      const key = turnKeyFor(turnScenarioKey, payload.turn);
      if (!turnsByKey.has(key)) {
        turnsByKey.set(key, buildLiveTurn(payload, turnScenarioKey));
        turnsChanged = true;
      }
    } else if (
      event.type === LIVE_VIEW_EVENT_TYPE.SCENARIO_GRADING ||
      event.type === LIVE_VIEW_EVENT_TYPE.TERMINAL
    ) {
      if (nextListen?.available) {
        nextListen = {
          available: false,
          url: null,
          reason: LIVE_LISTEN_UNAVAILABLE_REASON.CALL_ENDED,
        };
        listenChanged = true;
      }
    }
  }

  if (!turnsChanged && !listenChanged) {
    return trialEvidence;
  }

  const nextTurns = turnsChanged
    ? Array.from(turnsByKey.values()).sort(
        (left, right) => left.turn - right.turn,
      )
    : existingTurns;

  return {
    ...trialEvidence,
    turns: nextTurns,
    listen: nextListen,
  };
}

/**
 * Fetches the authoritative live run snapshot (`GET .../live/`).
 * @param {string} executionId
 * @param {{ signal?: AbortSignal }} [options]
 */
export async function fetchLiveRunSnapshot(executionId, { signal } = {}) {
  const response = await axios.get(liveRunSnapshotPath(executionId), {
    signal,
  });
  return response.data;
}

/**
 * Fetches one page of live run events after an opaque cursor (`GET .../live/events/`).
 * @param {string} executionId
 * @param {{ after?: string|number, limit?: number, scenarioKey?: string, signal?: AbortSignal }} [options]
 */
export async function fetchLiveRunEvents(
  executionId,
  { after, limit = LIVE_EVENTS_DEFAULT_LIMIT, scenarioKey, signal } = {},
) {
  const params = { limit };
  if (after !== undefined && after !== null && after !== "") {
    params.after = String(after);
  }
  if (scenarioKey) {
    params.scenario_key = scenarioKey;
  }
  const response = await axios.get(liveRunEventsPath(executionId), {
    params,
    signal,
  });
  return response.data;
}

/**
 * Drains `/live/events/?after=<cursor>` across pages while `has_more` is true,
 * bounded to prevent unbounded fan-out or non-advancing cursor loops.
 * @param {string} executionId
 * @param {{ after?: string|number, limit?: number, scenarioKey?: string, maxPages?: number, signal?: AbortSignal }} [options]
 */
export async function fetchAllLiveRunEvents(
  executionId,
  {
    after,
    limit = LIVE_EVENTS_DEFAULT_LIMIT,
    scenarioKey,
    maxPages = LIVE_EVENTS_MAX_PAGES,
    signal,
  } = {},
) {
  const collectedEvents = [];
  let cursor =
    after !== undefined && after !== null && after !== "" ? String(after) : "";
  let hasMore = true;
  let pagesFetched = 0;

  while (hasMore && pagesFetched < maxPages) {
    if (signal?.aborted) break;
    const page = await fetchLiveRunEvents(executionId, {
      after: cursor || undefined,
      limit,
      scenarioKey,
      signal,
    });
    const pageEvents = Array.isArray(page.events) ? page.events : [];
    collectedEvents.push(...pageEvents);
    const nextCursor = page.cursor ?? cursor;
    hasMore = Boolean(page.has_more);
    pagesFetched += 1;
    if (!hasMore || nextCursor === cursor) {
      cursor = nextCursor;
      break;
    }
    cursor = nextCursor;
  }

  return {
    events: collectedEvents,
    cursor,
    hasMore,
  };
}

/**
 * Fetches per-trial live evidence (`GET .../live/trials/{call_execution_id}/`).
 * @param {string} executionId
 * @param {string} callExecutionId
 * @param {{ signal?: AbortSignal }} [options]
 */
export async function fetchLiveTrialEvidence(
  executionId,
  callExecutionId,
  { signal } = {},
) {
  const response = await axios.get(
    liveTrialEvidencePath(executionId, callExecutionId),
    { signal },
  );
  return response.data;
}

function isAbortError(error) {
  return (
    error?.name === "AbortError" ||
    error?.name === "CanceledError" ||
    error?.code === "ERR_CANCELED"
  );
}

/**
 * Live data layer for a simulation run: loads the initial snapshot via
 * react-query, streams incremental updates over WebSocket, catches up via
 * `/live/events/?after=<cursor>` on connect/reconnect/gap/resync, falls back
 * to 3 s snapshot polling when WS is unavailable, and shuts down cleanly at
 * terminal run status or unmount.
 *
 * @param {?string} executionId
 * @param {{ enabled?: boolean }} [options]
 */
export function useLiveRun(executionId, { enabled = true } = {}) {
  const queryClient = useQueryClient();
  const [isPollingFallback, setIsPollingFallback] = useState(false);

  const previousExecutionIdRef = useRef(executionId);
  const lastSeqRef = useRef(null);
  const cursorRef = useRef("");
  const activeStreamRef = useRef(false);
  const catchUpInFlightRef = useRef(false);
  const catchUpAbortRef = useRef(null);
  const catchUpQueuedRef = useRef({
    force: false,
    refreshSnapshotOnEmpty: false,
    targetSeq: null,
  });

  if (previousExecutionIdRef.current !== executionId) {
    previousExecutionIdRef.current = executionId;
    lastSeqRef.current = null;
    cursorRef.current = "";
  }

  const snapshotQuery = useQuery({
    queryKey: liveRunKey(executionId),
    queryFn: async ({ signal }) => {
      const freshSnapshot = await fetchLiveRunSnapshot(executionId, { signal });
      const currentSnapshot = queryClient.getQueryData(liveRunKey(executionId));
      if (
        currentSnapshot &&
        !isTerminalLiveRunStatus(freshSnapshot.run.status) &&
        parseLiveCursor(freshSnapshot.cursor) <
          parseLiveCursor(currentSnapshot.cursor)
      ) {
        return currentSnapshot;
      }
      return freshSnapshot;
    },
    enabled: Boolean(executionId) && enabled,
    staleTime: 0,
    refetchOnMount: true,
    refetchInterval: isPollingFallback
      ? (query) =>
          isTerminalLiveRunStatus(query.state.data?.run?.status)
            ? false
            : LIVE_POLL_INTERVAL_MS
      : false,
    meta: { errorHandled: true },
  });

  const snapshot = snapshotQuery.data ?? null;
  const isTerminal = isTerminalLiveRunStatus(snapshot?.run?.status);
  const shouldConnectSocket =
    Boolean(executionId) && enabled && Boolean(snapshot) && !isTerminal;
  activeStreamRef.current = shouldConnectSocket;

  if (snapshot) {
    const snapshotSeq = parseLiveCursor(snapshot.cursor);
    if (lastSeqRef.current === null || snapshotSeq > lastSeqRef.current) {
      lastSeqRef.current = snapshotSeq;
      cursorRef.current = snapshot.cursor;
    }
  }

  const applyEventsToCaches = useCallback(
    (events, nextCursor = null) => {
      if (!executionId || !Array.isArray(events) || events.length === 0) {
        return;
      }

      const snapshotCacheKey = liveRunKey(executionId);
      const currentSnapshot = queryClient.getQueryData(snapshotCacheKey);
      let updatedSnapshot = currentSnapshot;

      if (currentSnapshot) {
        updatedSnapshot = applyLiveEventsToSnapshot(currentSnapshot, events);
        if (
          nextCursor !== null &&
          parseLiveCursor(nextCursor) > parseLiveCursor(updatedSnapshot.cursor)
        ) {
          updatedSnapshot = {
            ...updatedSnapshot,
            cursor: String(nextCursor),
          };
        }
        if (updatedSnapshot !== currentSnapshot) {
          queryClient.setQueryData(snapshotCacheKey, updatedSnapshot);
        }
      }

      let highestSeq = lastSeqRef.current ?? 0;
      for (const event of events) {
        if (typeof event?.seq === "number" && event.seq > highestSeq) {
          highestSeq = event.seq;
        }
      }
      const nextCursorSeq =
        nextCursor !== null
          ? parseLiveCursor(nextCursor)
          : parseLiveCursor(updatedSnapshot?.cursor);
      if (nextCursorSeq > highestSeq) {
        highestSeq = nextCursorSeq;
      }
      if (lastSeqRef.current === null || highestSeq > lastSeqRef.current) {
        lastSeqRef.current = highestSeq;
        cursorRef.current = String(highestSeq);
      }

      const trials = updatedSnapshot?.trials ?? EMPTY_TRIALS;
      const trialByScenarioKey = new Map();
      for (const trial of trials) {
        trialByScenarioKey.set(trial.scenario_key, trial);
      }

      const touchedTrials = new Map();
      const monitorTrialsToRefresh = new Set();
      let sawTerminal = false;

      for (const event of events) {
        if (!event || typeof event !== "object") continue;
        if (event.type === LIVE_VIEW_EVENT_TYPE.TERMINAL) {
          sawTerminal = true;
          continue;
        }
        const scenarioKey = extractScenarioKey(event);
        const matchingTrial = scenarioKey
          ? trialByScenarioKey.get(scenarioKey)
          : null;
        if (!matchingTrial) continue;

        if (
          event.type === LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN ||
          event.type === LIVE_VIEW_EVENT_TYPE.SCENARIO_GRADING
        ) {
          touchedTrials.set(matchingTrial.call_execution_id, matchingTrial);
        } else if (event.type === LIVE_VIEW_EVENT_TYPE.CALL_MONITOR) {
          monitorTrialsToRefresh.add(matchingTrial.call_execution_id);
        }
      }

      if (sawTerminal) {
        for (const trial of trials) {
          touchedTrials.set(trial.call_execution_id, trial);
        }
      }

      for (const [callExecutionId, trial] of touchedTrials.entries()) {
        const trialKey = liveTrialEvidenceKey(executionId, callExecutionId);
        if (queryClient.getQueryData(trialKey)) {
          queryClient.setQueryData(trialKey, (previousEvidence) =>
            applyLiveEventsToTrial(
              previousEvidence,
              events,
              trial.scenario_key,
            ),
          );
        }
      }

      // call_monitor events never carry listen_url over WS; refresh mounted
      // trial evidence via authenticated REST to pick up the ephemeral URL.
      for (const callExecutionId of monitorTrialsToRefresh) {
        const trialKey = liveTrialEvidenceKey(executionId, callExecutionId);
        if (queryClient.getQueryData(trialKey)) {
          queryClient.invalidateQueries({ queryKey: trialKey });
        }
      }

      if (sawTerminal) {
        queryClient.invalidateQueries({ queryKey: snapshotCacheKey });
        queryClient.invalidateQueries({
          queryKey: liveRunTrialsKeyPrefix(executionId),
        });
      }
    },
    [executionId, queryClient],
  );

  const requestCatchUp = useCallback(
    async ({
      force = false,
      refreshSnapshotOnEmpty = false,
      targetSeq = null,
    } = {}) => {
      if (!executionId || !activeStreamRef.current) return;

      if (catchUpInFlightRef.current) {
        catchUpQueuedRef.current.force =
          catchUpQueuedRef.current.force || force;
        catchUpQueuedRef.current.refreshSnapshotOnEmpty =
          catchUpQueuedRef.current.refreshSnapshotOnEmpty ||
          refreshSnapshotOnEmpty;
        if (
          typeof targetSeq === "number" &&
          (catchUpQueuedRef.current.targetSeq === null ||
            targetSeq > catchUpQueuedRef.current.targetSeq)
        ) {
          catchUpQueuedRef.current.targetSeq = targetSeq;
        }
        return;
      }

      catchUpInFlightRef.current = true;
      const controller = new AbortController();
      catchUpAbortRef.current = controller;

      try {
        const snapshotCacheKey = liveRunKey(executionId);
        const currentSnapshot = queryClient.getQueryData(snapshotCacheKey);

        if (!currentSnapshot) {
          if (
            queryClient.getQueryState(snapshotCacheKey)?.fetchStatus !==
            "fetching"
          ) {
            await queryClient.invalidateQueries({ queryKey: snapshotCacheKey });
          }
          return;
        }

        const afterCursor =
          cursorRef.current || currentSnapshot.cursor || undefined;

        const result = await fetchAllLiveRunEvents(executionId, {
          after: afterCursor,
          signal: controller.signal,
        });
        if (controller.signal.aborted || !activeStreamRef.current) return;

        if (result.events.length > 0) {
          applyEventsToCaches(result.events, result.cursor);
        } else if (refreshSnapshotOnEmpty) {
          queryClient.invalidateQueries({ queryKey: snapshotCacheKey });
          queryClient.invalidateQueries({
            queryKey: liveRunTrialsKeyPrefix(executionId),
          });
        }
      } catch (error) {
        if (!controller.signal.aborted && !isAbortError(error)) {
          logger.warn("Live run event catch-up failed", error);
        }
      } finally {
        if (catchUpAbortRef.current === controller) {
          catchUpAbortRef.current = null;
        }
        catchUpInFlightRef.current = false;

        const queued = catchUpQueuedRef.current;
        const needsFollowUp =
          activeStreamRef.current &&
          (queued.force ||
            (queued.targetSeq !== null &&
              queued.targetSeq > (lastSeqRef.current ?? 0)));
        catchUpQueuedRef.current = {
          force: false,
          refreshSnapshotOnEmpty: false,
          targetSeq: null,
        };
        if (needsFollowUp) {
          requestCatchUp({
            force: queued.force,
            refreshSnapshotOnEmpty: queued.refreshSnapshotOnEmpty,
            targetSeq: queued.targetSeq,
          });
        }
      }
    },
    [applyEventsToCaches, executionId, queryClient],
  );

  const handleSocketOpen = useCallback(
    ({ isReconnect, recoveredFromFailure }) => {
      requestCatchUp({
        force: true,
        refreshSnapshotOnEmpty: isReconnect || recoveredFromFailure,
      });
    },
    [requestCatchUp],
  );

  const handleSocketEvent = useCallback(
    (event, frame) => {
      const frameSeq =
        typeof frame?.seq === "number" && Number.isFinite(frame.seq)
          ? frame.seq
          : typeof event?.seq === "number" && Number.isFinite(event.seq)
            ? event.seq
            : null;

      if (frameSeq === null) {
        requestCatchUp({ force: true });
        return;
      }

      const lastSeq = lastSeqRef.current;
      if (lastSeq !== null && frameSeq <= lastSeq) {
        return;
      }

      if (lastSeq !== null && frameSeq > lastSeq + 1) {
        requestCatchUp({ targetSeq: frameSeq });
        return;
      }

      applyEventsToCaches([event], String(frameSeq));
    },
    [applyEventsToCaches, requestCatchUp],
  );

  const handleSocketResync = useCallback(() => {
    requestCatchUp({ force: true, refreshSnapshotOnEmpty: true });
  }, [requestCatchUp]);

  const socket = useLiveRunSocket(executionId, {
    enabled: shouldConnectSocket,
    onOpen: handleSocketOpen,
    onEvent: handleSocketEvent,
    onResync: handleSocketResync,
  });

  useEffect(() => {
    setIsPollingFallback(shouldConnectSocket && socket.isFallbackPolling);
  }, [shouldConnectSocket, socket.isFallbackPolling]);

  useEffect(() => {
    if (shouldConnectSocket) return undefined;
    if (catchUpAbortRef.current) {
      catchUpAbortRef.current.abort();
      catchUpAbortRef.current = null;
    }
    catchUpInFlightRef.current = false;
    catchUpQueuedRef.current = {
      force: false,
      refreshSnapshotOnEmpty: false,
      targetSeq: null,
    };
    return undefined;
  }, [shouldConnectSocket]);

  useEffect(
    () => () => {
      activeStreamRef.current = false;
      if (catchUpAbortRef.current) {
        catchUpAbortRef.current.abort();
        catchUpAbortRef.current = null;
      }
    },
    [executionId],
  );

  return {
    snapshot,
    run: snapshot?.run ?? null,
    trials: snapshot?.trials ?? EMPTY_TRIALS,
    cursor: snapshot?.cursor ?? null,
    serverNow: snapshot?.server_now ?? null,
    isTerminal,
    isLoading: snapshotQuery.isLoading,
    isFetching: snapshotQuery.isFetching,
    error: snapshotQuery.error ?? null,
    socketStatus: socket.status,
    isConnected: socket.isConnected,
    isPollingFallback: shouldConnectSocket && socket.isFallbackPolling,
    authErrorCode: socket.authErrorCode,
    refetch: snapshotQuery.refetch,
  };
}

/**
 * Fetches and caches per-trial live evidence (`GET .../live/trials/{callExecutionId}/`).
 * Live turns pushed via `useLiveRun` patch this cache entry in place until the
 * authoritative receipt lands (`final: true`).
 *
 * @param {?string} executionId
 * @param {?string} callExecutionId
 * @param {{ enabled?: boolean, pollFallback?: boolean }} [options]
 */
export function useLiveTrialEvidence(
  executionId,
  callExecutionId,
  { enabled = true, pollFallback = false } = {},
) {
  const queryClient = useQueryClient();

  const query = useQuery({
    queryKey: liveTrialEvidenceKey(executionId, callExecutionId),
    queryFn: async ({ signal }) => {
      const freshEvidence = await fetchLiveTrialEvidence(
        executionId,
        callExecutionId,
        { signal },
      );
      if (freshEvidence.final) {
        return freshEvidence;
      }
      const currentEvidence = queryClient.getQueryData(
        liveTrialEvidenceKey(executionId, callExecutionId),
      );
      if (
        currentEvidence &&
        !currentEvidence.final &&
        Array.isArray(currentEvidence.turns) &&
        currentEvidence.turns.length > 0
      ) {
        return mergeLiveTrialTurns(freshEvidence, currentEvidence.turns);
      }
      return freshEvidence;
    },
    enabled: Boolean(executionId) && Boolean(callExecutionId) && enabled,
    staleTime: 0,
    refetchInterval: pollFallback
      ? (activeQuery) =>
          activeQuery.state.data?.final ? false : LIVE_POLL_INTERVAL_MS
      : false,
    meta: { errorHandled: true },
  });

  const evidence = query.data ?? null;

  return {
    evidence,
    turns: evidence?.turns ?? EMPTY_TURNS,
    subgoals: evidence?.subgoals ?? EMPTY_LIST,
    evals: evidence?.evals ?? EMPTY_LIST,
    recording: evidence?.recording ?? null,
    listen: evidence?.listen ?? null,
    isFinal: Boolean(evidence?.final),
    isLoading: query.isLoading,
    isFetching: query.isFetching,
    error: query.error ?? null,
    refetch: query.refetch,
  };
}
