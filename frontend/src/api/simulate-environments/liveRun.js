import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import { useLiveRunSocket } from "src/hooks/useLiveRunSocket";
import axios from "src/utils/axios";
import logger from "src/utils/logger";
import {
  FINAL_LIVE_TRIAL_STATES,
  LIVE_AGENT_STAGE_TYPE,
  LIVE_EVAL_STATUS,
  LIVE_EVENTS_DEFAULT_LIMIT,
  LIVE_EVENTS_MAX_PAGES,
  LIVE_LISTEN_UNAVAILABLE_REASON,
  LIVE_POLL_INTERVAL_MS,
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
  LIVE_VIEW_EVENT_TYPE,
  VOICE_NON_AGENT_TURN_ROLES,
  isTerminalLiveRunStatus,
} from "./liveRun.constants";

export {
  LIVE_AGENT_STAGE_TYPE,
  LIVE_EVAL_STATUS,
  LIVE_EVENTS_DEFAULT_LIMIT,
  LIVE_EVENTS_MAX_PAGES,
  LIVE_LISTEN_UNAVAILABLE_REASON,
  LIVE_POLL_INTERVAL_MS,
  LIVE_RUN_STATUS,
  LIVE_SOCKET_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
  LIVE_TURN_ROLE,
  LIVE_VIEW_EVENT_TYPE,
  LIVE_WS_FRAME_TYPE,
  TERMINAL_LIVE_RUN_STATUSES,
  VOICE_NON_AGENT_TURN_ROLES,
  isTerminalLiveRunStatus,
} from "./liveRun.constants";

const EMPTY_TRIALS = Object.freeze([]);
const EMPTY_TURNS = Object.freeze([]);
const EMPTY_LIST = Object.freeze([]);
const MAX_BUFFERED_WS_EVENTS = 500;

const trialRetryEpochByClient = new WeakMap();
const trialEvidenceEpochByClient = new WeakMap();
const trialSeenTurnIndicesByTrial = new WeakMap();

function trialRetryEpochKey(executionId, callExecutionId) {
  return `${executionId}:${callExecutionId}`;
}

function getTrialRetryEpoch(queryClient, executionId, callExecutionId) {
  return (
    trialRetryEpochByClient
      .get(queryClient)
      ?.get(trialRetryEpochKey(executionId, callExecutionId)) ?? 0
  );
}

function bumpTrialRetryEpoch(queryClient, executionId, callExecutionId) {
  let epochs = trialRetryEpochByClient.get(queryClient);
  if (!epochs) {
    epochs = new Map();
    trialRetryEpochByClient.set(queryClient, epochs);
  }
  const key = trialRetryEpochKey(executionId, callExecutionId);
  const nextEpoch = (epochs.get(key) ?? 0) + 1;
  epochs.set(key, nextEpoch);
  return nextEpoch;
}

function getTrialEvidenceEpoch(queryClient, executionId, callExecutionId) {
  return (
    trialEvidenceEpochByClient
      .get(queryClient)
      ?.get(trialRetryEpochKey(executionId, callExecutionId)) ?? 0
  );
}

function setTrialEvidenceEpoch(
  queryClient,
  executionId,
  callExecutionId,
  epoch,
) {
  let epochs = trialEvidenceEpochByClient.get(queryClient);
  if (!epochs) {
    epochs = new Map();
    trialEvidenceEpochByClient.set(queryClient, epochs);
  }
  epochs.set(trialRetryEpochKey(executionId, callExecutionId), epoch);
}

function isVoiceCallRun(run) {
  return run?.agent?.type_stage === LIVE_AGENT_STAGE_TYPE.CALL;
}

function shouldCountTurnForRun(run, role) {
  if (!isVoiceCallRun(run)) return true;
  const normalizedRole =
    typeof role === "string" ? role.trim().toLowerCase() : "";
  return !VOICE_NON_AGENT_TURN_ROLES.has(normalizedRole);
}

export function countTrialTurnsForRun(run, turns) {
  if (!Array.isArray(turns) || turns.length === 0) return 0;
  const distinctIndices = new Set();
  let fallbackCount = 0;
  for (const turn of turns) {
    if (!turn || !shouldCountTurnForRun(run, turn.role)) continue;
    if (
      typeof turn.turn === "number" &&
      Number.isInteger(turn.turn) &&
      turn.turn >= 0
    ) {
      distinctIndices.add(turn.turn);
    } else {
      fallbackCount += 1;
    }
  }
  return distinctIndices.size + fallbackCount;
}

function getTrialSeenTurnIndices(trial, externalSeenTurns = null) {
  const existing = trialSeenTurnIndicesByTrial.get(trial);
  if (existing) return existing;
  const initialCount =
    typeof trial?.turn_count === "number" &&
    Number.isFinite(trial.turn_count) &&
    trial.turn_count > 0
      ? Math.floor(trial.turn_count)
      : 0;
  if (
    externalSeenTurns instanceof Set &&
    externalSeenTurns.size === initialCount
  ) {
    return externalSeenTurns;
  }
  const seeded = new Set();
  for (let index = 0; index < initialCount; index += 1) {
    seeded.add(index);
  }
  return seeded;
}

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

function isTimestampBefore(candidate, reference) {
  if (
    typeof candidate !== "string" ||
    candidate.length === 0 ||
    typeof reference !== "string" ||
    reference.length === 0
  ) {
    return false;
  }
  const candidateMs = Date.parse(candidate);
  const referenceMs = Date.parse(reference);
  if (Number.isNaN(candidateMs) || Number.isNaN(referenceMs)) {
    return candidate < reference;
  }
  return candidateMs < referenceMs;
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

function normalizeOrderedEvents(events, minSeqExclusive = null) {
  const seenSeqs = new Set();
  const filtered = [];

  for (const event of events) {
    if (!event || typeof event !== "object") continue;
    const hasNumericSeq =
      typeof event.seq === "number" && Number.isFinite(event.seq);
    if (hasNumericSeq) {
      if (typeof minSeqExclusive === "number" && event.seq <= minSeqExclusive) {
        continue;
      }
      if (seenSeqs.has(event.seq)) continue;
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

function hasTurnContentDivergence(freshTurns, cachedTurns) {
  if (!Array.isArray(freshTurns) || !Array.isArray(cachedTurns)) {
    return false;
  }
  const cachedByKey = new Map();
  for (const turn of cachedTurns) {
    cachedByKey.set(turnKeyFor(turn.scenario_key, turn.turn), turn);
  }
  for (const freshTurn of freshTurns) {
    const cachedTurn = cachedByKey.get(
      turnKeyFor(freshTurn.scenario_key, freshTurn.turn),
    );
    if (!cachedTurn) continue;
    if (
      freshTurn.role !== cachedTurn.role ||
      freshTurn.text !== cachedTurn.text ||
      (freshTurn.start_ms != null &&
        cachedTurn.start_ms != null &&
        freshTurn.start_ms !== cachedTurn.start_ms)
    ) {
      return true;
    }
  }
  return false;
}

function shouldReplaceCachedTrialTurns({
  freshEvidence,
  currentEvidence,
  snapshotTrial,
  snapshotRun,
  pollFallback,
}) {
  if (pollFallback) return true;
  if (
    freshEvidence?.started_at &&
    currentEvidence?.started_at &&
    freshEvidence.started_at !== currentEvidence.started_at
  ) {
    return true;
  }
  if (
    freshEvidence?.attempt != null &&
    currentEvidence?.attempt != null &&
    freshEvidence.attempt !== currentEvidence.attempt
  ) {
    return true;
  }
  if (
    snapshotTrial?.started_at &&
    currentEvidence?.started_at &&
    snapshotTrial.started_at !== currentEvidence.started_at
  ) {
    return true;
  }
  if (
    typeof snapshotTrial?.turn_count === "number" &&
    Array.isArray(currentEvidence?.turns) &&
    snapshotTrial.turn_count <
      countTrialTurnsForRun(snapshotRun, currentEvidence.turns)
  ) {
    return true;
  }
  if (hasTurnContentDivergence(freshEvidence?.turns, currentEvidence?.turns)) {
    return true;
  }
  return false;
}

function isSamePause(left, right) {
  if (left === right) return true;
  if (!left || !right) return false;
  return (
    left.provider === right.provider &&
    left.status_code === right.status_code &&
    left.retry_after_s === right.retry_after_s &&
    left.since === right.since
  );
}

function isSameListenLive(left, right) {
  if (left === right) return true;
  if (!left || !right) return false;
  return left.available === right.available && left.reason === right.reason;
}

/**
 * Pure reducer that applies ordered live events onto a LiveRunSnapshotApi
 * without mutating the input. Preserves opaque server cursors verbatim (only
 * updating `cursor` when an authoritative server cursor is passed via
 * `options.cursor`), deduplicates by `seq` and `(scenario_key, turn)`, keeps
 * finalized trial receipts immutable, maintains run count invariants, and
 * leaves terminal `run.status` confirmation to authoritative server snapshots.
 *
 * @param {?Object} snapshot
 * @param {Array<Object>} events
 * @param {{ lastAppliedSeq?: ?number, cursor?: ?string }} [options]
 * @returns {?Object}
 */
export function applyLiveEventsToSnapshot(
  snapshot,
  events,
  { lastAppliedSeq = null, cursor = null, seenTurnsByScenario = null } = {},
) {
  if (!snapshot) return snapshot;

  const nextCursor =
    typeof cursor === "string" && cursor.length > 0 ? cursor : snapshot.cursor;
  const cursorChanged = nextCursor !== snapshot.cursor;

  if (!Array.isArray(events) || events.length === 0) {
    return cursorChanged ? { ...snapshot, cursor: nextCursor } : snapshot;
  }

  const orderedEvents = normalizeOrderedEvents(events, lastAppliedSeq);
  if (orderedEvents.length === 0) {
    return cursorChanged ? { ...snapshot, cursor: nextCursor } : snapshot;
  }

  let nextRun = snapshot.run;
  let runChanged = false;
  const nextTrials = snapshot.trials.map((trial) => trial);
  const trialIndexByKey = new Map();
  nextTrials.forEach((trial, index) => {
    trialIndexByKey.set(trial.scenario_key, index);
  });

  let trialsChanged = false;

  const patchRun = (patch) => {
    if (!runChanged) {
      nextRun = { ...nextRun };
      runChanged = true;
    }
    Object.assign(nextRun, patch);
  };

  const updateTrial = (scenarioKey, updater) => {
    if (!scenarioKey) return;
    const trialIndex = trialIndexByKey.get(scenarioKey);
    if (trialIndex === undefined) return;
    const currentTrial = nextTrials[trialIndex];
    if (isTrialFinalized(currentTrial)) return;
    let nextSeenTurns = null;
    const setNextSeenTurns = (seenTurns) => {
      nextSeenTurns = seenTurns;
    };
    const updatedTrial = updater(currentTrial, setNextSeenTurns);
    if (updatedTrial !== currentTrial) {
      const trackedSeenTurns =
        nextSeenTurns ?? trialSeenTurnIndicesByTrial.get(currentTrial);
      if (trackedSeenTurns) {
        trialSeenTurnIndicesByTrial.set(updatedTrial, trackedSeenTurns);
      }
      nextTrials[trialIndex] = updatedTrial;
      trialsChanged = true;
    }
  };

  const promoteQueuedRunToRunning = () => {
    if (nextRun.status === LIVE_RUN_STATUS.QUEUED) {
      patchRun({ status: LIVE_RUN_STATUS.RUNNING });
    }
  };

  for (const event of orderedEvents) {
    if (typeof event.at === "string" && event.at.length > 0) {
      const updatedLastEventAt = maxIsoTimestamp(
        nextRun.last_event_at,
        event.at,
      );
      if (updatedLastEventAt !== nextRun.last_event_at) {
        patchRun({ last_event_at: updatedLastEventAt });
      }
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

      case LIVE_VIEW_EVENT_TYPE.SCENARIO_STARTED: {
        promoteQueuedRunToRunning();
        const startedAttempt = payload?.scenario_attempt;
        const hasValidStartedAttempt =
          typeof startedAttempt === "number" &&
          Number.isInteger(startedAttempt) &&
          startedAttempt >= 1;
        updateTrial(scenarioKey, (trial) => {
          const currentAttempt =
            typeof trial.attempt_number === "number" &&
            Number.isInteger(trial.attempt_number) &&
            trial.attempt_number >= 1
              ? trial.attempt_number
              : 1;
          const nextAttemptNumber = hasValidStartedAttempt
            ? Math.max(currentAttempt, startedAttempt)
            : trial.attempt_number;
          const nextState =
            trial.state === LIVE_TRIAL_STATE.QUEUED
              ? LIVE_TRIAL_STATE.RUNNING
              : trial.state;
          const nextStartedAt =
            nextState === LIVE_TRIAL_STATE.RUNNING
              ? trial.started_at ?? event.at ?? null
              : trial.started_at;
          if (
            nextState === trial.state &&
            nextStartedAt === trial.started_at &&
            nextAttemptNumber === trial.attempt_number
          ) {
            return trial;
          }
          return {
            ...trial,
            state: nextState,
            started_at: nextStartedAt,
            ...(nextAttemptNumber !== undefined
              ? { attempt_number: nextAttemptNumber }
              : {}),
          };
        });
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED: {
        promoteQueuedRunToRunning();
        const explicitAttempt = [
          payload?.attempt_number,
          payload?.scenario_attempt,
          payload?.attempt,
        ].find(
          (candidate) =>
            typeof candidate === "number" &&
            Number.isInteger(candidate) &&
            candidate >= 1,
        );
        updateTrial(scenarioKey, (trial, setNextSeenTurns) => {
          const currentAttempt =
            typeof trial.attempt_number === "number" &&
            Number.isInteger(trial.attempt_number) &&
            trial.attempt_number >= 1
              ? trial.attempt_number
              : 1;
          const nextAttemptNumber =
            explicitAttempt != null
              ? Math.max(currentAttempt, explicitAttempt)
              : currentAttempt + 1;
          const nextStartedAt = trial.started_at ?? event.at ?? null;
          setNextSeenTurns(new Set());
          if (
            trial.state === LIVE_TRIAL_STATE.RUNNING &&
            trial.started_at === nextStartedAt &&
            trial.turn_count === 0 &&
            trial.attempt_number === nextAttemptNumber
          ) {
            return trial;
          }
          return {
            ...trial,
            state: LIVE_TRIAL_STATE.RUNNING,
            started_at: nextStartedAt,
            turn_count: 0,
            attempt_number: nextAttemptNumber,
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
        const countsTowardTurnCount =
          hasValidTurn && shouldCountTurnForRun(nextRun, payload?.role);
        updateTrial(scenarioKey, (trial, setNextSeenTurns) => {
          const nextState =
            trial.state === LIVE_TRIAL_STATE.QUEUED
              ? LIVE_TRIAL_STATE.RUNNING
              : trial.state;
          const nextStartedAt =
            nextState === LIVE_TRIAL_STATE.RUNNING
              ? trial.started_at ?? event.at ?? null
              : trial.started_at;
          let nextTurnCount = trial.turn_count;
          if (countsTowardTurnCount) {
            const currentSeenTurns = getTrialSeenTurnIndices(
              trial,
              seenTurnsByScenario?.get(scenarioKey) ?? null,
            );
            if (!currentSeenTurns.has(turnIndex)) {
              const nextSeenTurns = new Set(currentSeenTurns);
              nextSeenTurns.add(turnIndex);
              setNextSeenTurns(nextSeenTurns);
              nextTurnCount = nextSeenTurns.size;
            }
          }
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
          const nextPause = {
            provider: payload.provider,
            status_code: payload.status_code,
            retry_after_s: payload.retry_after_s,
            since: event.at ?? nextRun.last_event_at ?? snapshot.server_now,
          };
          if (!isSamePause(nextRun.pause, nextPause)) {
            patchRun({ pause: nextPause });
          }
        }
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.PROVIDER_RESUMED: {
        if (
          nextRun.pause &&
          (!payload?.provider || nextRun.pause.provider === payload.provider)
        ) {
          patchRun({ pause: null });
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
          const nextListenLive = {
            available: true,
            reason: null,
          };
          if (!isSameListenLive(nextRun.listen_live, nextListenLive)) {
            patchRun({ listen_live: nextListenLive });
          }
        }
        break;
      }

      case LIVE_VIEW_EVENT_TYPE.TERMINAL: {
        // Guest terminal events are advisory; the platform finalizer owns
        // terminal run.status and ended_at (after skipped receipts/manifest).
        if (nextRun.pause !== null) {
          patchRun({ pause: null });
        }
        const endedListenLive = {
          available: false,
          reason: LIVE_LISTEN_UNAVAILABLE_REASON.CALL_ENDED,
        };
        if (!isSameListenLive(nextRun.listen_live, endedListenLive)) {
          patchRun({ listen_live: endedListenLive });
        }
        break;
      }

      default:
        break;
    }
  }

  if (trialsChanged && nextTrials.length > 0) {
    const recomputed = computeLiveRunCounts(nextTrials);
    patchRun({
      counts: recomputed.counts,
      critical: recomputed.critical,
    });
  }

  if (!cursorChanged && !runChanged && !trialsChanged) {
    return snapshot;
  }

  return {
    ...snapshot,
    cursor: nextCursor,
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

  const orderedEvents = normalizeOrderedEvents(events, null);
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
    } else if (event.type === LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED) {
      const retryScenarioKey = eventScenarioKey ?? targetScenarioKey;
      for (const [key, turn] of turnsByKey.entries()) {
        if (!retryScenarioKey || turn.scenario_key === retryScenarioKey) {
          turnsByKey.delete(key);
          turnsChanged = true;
        }
      }
      const hasCachedListenState = Boolean(
        nextListen &&
          (nextListen.available ||
            nextListen.url ||
            nextListen.livekit_url ||
            nextListen.livekit_token ||
            nextListen.expires_at ||
            nextListen.reason !== LIVE_LISTEN_UNAVAILABLE_REASON.NOT_CONNECTED),
      );
      if (hasCachedListenState) {
        nextListen = {
          available: false,
          mode: null,
          provider: null,
          url: null,
          livekit_url: null,
          livekit_token: null,
          expires_at: null,
          reason: LIVE_LISTEN_UNAVAILABLE_REASON.NOT_CONNECTED,
        };
        listenChanged = true;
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
 * @param {{ after?: string, limit?: number, scenarioKey?: string, signal?: AbortSignal }} [options]
 */
export async function fetchLiveRunEvents(
  executionId,
  { after, limit = LIVE_EVENTS_DEFAULT_LIMIT, scenarioKey, signal } = {},
) {
  const params = { limit };
  if (typeof after === "string" && after.length > 0) {
    params.after = after;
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
 * Drains up to `maxPages` of `/live/events/?after=<cursor>` while `has_more`
 * is true, guarding against abort and non-advancing cursors.
 * @param {string} executionId
 * @param {{ after?: string, limit?: number, scenarioKey?: string, maxPages?: number, signal?: AbortSignal }} [options]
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
  let cursor = typeof after === "string" ? after : "";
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
    const nextCursor = typeof page.cursor === "string" ? page.cursor : cursor;
    const cursorAdvanced = nextCursor !== cursor;
    hasMore = Boolean(page.has_more) && cursorAdvanced;
    cursor = nextCursor;
    pagesFetched += 1;
    if (!hasMore) {
      break;
    }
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

function hasPendingTrialEvals(evidence) {
  if (!evidence || !Array.isArray(evidence.evals)) {
    return false;
  }
  return evidence.evals.some(
    (evalItem) =>
      evalItem &&
      typeof evalItem === "object" &&
      evalItem.status === LIVE_EVAL_STATUS.PENDING,
  );
}

function invalidateUnsettledTrials(queryClient, executionId, snapshot = null) {
  const activeCallIds = new Set(
    (snapshot?.trials ?? EMPTY_TRIALS)
      .filter((trial) => !isTrialFinalized(trial))
      .map((trial) => trial.call_execution_id),
  );
  queryClient.invalidateQueries({
    queryKey: liveRunTrialsKeyPrefix(executionId),
    predicate: (query) => {
      if (query.state.data?.final !== true) return true;
      if (hasPendingTrialEvals(query.state.data)) return true;
      const callExecutionId = query.queryKey[2];
      return activeCallIds.has(callExecutionId);
    },
  });
}

function isAbortError(error) {
  return (
    error?.name === "AbortError" ||
    error?.name === "CanceledError" ||
    error?.code === "ERR_CANCELED"
  );
}

const TIMESTAMP_SENSITIVE_REPLAY_TYPES = new Set([
  LIVE_VIEW_EVENT_TYPE.PROVIDER_PAUSED,
  LIVE_VIEW_EVENT_TYPE.PROVIDER_RESUMED,
  LIVE_VIEW_EVENT_TYPE.CALL_MONITOR,
]);

function filterReplayableEvents(events, freshSnapshot, sameCursor) {
  if (sameCursor) return events;
  const snapshotLastEventAt = freshSnapshot.run?.last_event_at;
  return events.filter((event) => {
    if (!TIMESTAMP_SENSITIVE_REPLAY_TYPES.has(event.type)) {
      return true;
    }
    return !isTimestampBefore(event.at, snapshotLastEventAt);
  });
}

/**
 * Live data layer for a simulation run: loads the initial snapshot via
 * react-query, streams incremental updates over WebSocket, catches up via
 * `/live/events/?after=<cursor>` on connect/reconnect/gap/resync preserving
 * opaque server cursors verbatim, buffers WebSocket frames during catch-up,
 * replays intervening live events over resolving snapshots without violating
 * receipt finality, falls back to 3 s snapshot polling when WS is unavailable,
 * and ends streaming only once a server snapshot confirms terminal `run.status`.
 *
 * @param {?string} executionId
 * @param {{ enabled?: boolean }} [options]
 */
export function useLiveRun(executionId, { enabled = true } = {}) {
  const queryClient = useQueryClient();
  const [isPollingFallback, setIsPollingFallback] = useState(false);
  const [awaitingFinalization, setAwaitingFinalization] = useState(false);

  const previousExecutionIdRef = useRef(executionId);
  const lastSeqRef = useRef(null);
  const cursorRef = useRef("");
  const snapshotRequestIdRef = useRef(0);
  const latestAppliedSnapshotRequestIdRef = useRef(0);
  const inFlightSnapshotsRef = useRef(new Map());
  const unconfirmedWsEventsRef = useRef([]);
  const bufferedSocketEventsRef = useRef([]);
  const seenTurnsByScenarioRef = useRef(new Map());
  const baselineEstablishedRef = useRef(false);
  const wasTerminalRef = useRef(false);
  const activeStreamRef = useRef(false);
  const catchUpInFlightRef = useRef(false);
  const catchUpAbortRef = useRef(null);
  const catchUpQueuedRef = useRef({
    force: false,
    refreshAuthoritative: false,
    targetSeq: null,
  });

  if (previousExecutionIdRef.current !== executionId) {
    previousExecutionIdRef.current = executionId;
    lastSeqRef.current = null;
    cursorRef.current = "";
    snapshotRequestIdRef.current = 0;
    latestAppliedSnapshotRequestIdRef.current = 0;
    inFlightSnapshotsRef.current.clear();
    unconfirmedWsEventsRef.current = [];
    bufferedSocketEventsRef.current = [];
    seenTurnsByScenarioRef.current.clear();
    baselineEstablishedRef.current = false;
    wasTerminalRef.current = false;
    if (catchUpAbortRef.current) {
      catchUpAbortRef.current.abort();
      catchUpAbortRef.current = null;
    }
    catchUpInFlightRef.current = false;
    catchUpQueuedRef.current = {
      force: false,
      refreshAuthoritative: false,
      targetSeq: null,
    };
  }

  const beginSnapshotRequest = useCallback(() => {
    const requestId = snapshotRequestIdRef.current + 1;
    snapshotRequestIdRef.current = requestId;
    inFlightSnapshotsRef.current.set(requestId, {
      startCursor: cursorRef.current,
      latestCursor: null,
      events: [],
    });
    return requestId;
  }, []);

  const reconcileResolvedSnapshot = useCallback(
    (requestId, freshSnapshot) => {
      const tracking = inFlightSnapshotsRef.current.get(requestId) ?? {
        startCursor: cursorRef.current,
        latestCursor: null,
        events: [],
      };
      inFlightSnapshotsRef.current.delete(requestId);

      const snapshotCacheKey = liveRunKey(executionId);
      const currentSnapshot = queryClient.getQueryData(snapshotCacheKey);
      if (
        currentSnapshot &&
        requestId < latestAppliedSnapshotRequestIdRef.current
      ) {
        return { snapshot: currentSnapshot, accepted: false };
      }

      latestAppliedSnapshotRequestIdRef.current = requestId;
      for (const pendingId of inFlightSnapshotsRef.current.keys()) {
        if (pendingId < requestId) {
          inFlightSnapshotsRef.current.delete(pendingId);
        }
      }

      const freshCursor =
        typeof freshSnapshot.cursor === "string" ? freshSnapshot.cursor : "";
      const sameCursorAsStart =
        Boolean(tracking.startCursor) && freshCursor === tracking.startCursor;

      if (isTerminalLiveRunStatus(freshSnapshot.run?.status)) {
        unconfirmedWsEventsRef.current = [];
        if (freshCursor) {
          cursorRef.current = freshCursor;
        }
        return { snapshot: freshSnapshot, accepted: true };
      }

      const resolvedCursor =
        sameCursorAsStart && tracking.latestCursor
          ? tracking.latestCursor
          : freshCursor || cursorRef.current;

      // Retain WS events applied before this snapshot started ONLY when the
      // resolved snapshot still reflects that same cursor, plus any events
      // that arrived while this snapshot request was in flight.
      const eventsToReplay = [];
      if (sameCursorAsStart && unconfirmedWsEventsRef.current.length > 0) {
        eventsToReplay.push(...unconfirmedWsEventsRef.current);
      } else if (!sameCursorAsStart) {
        unconfirmedWsEventsRef.current = [];
      }
      if (tracking.events.length > 0) {
        eventsToReplay.push(...tracking.events);
      }

      const replayable = filterReplayableEvents(
        eventsToReplay,
        freshSnapshot,
        sameCursorAsStart,
      );

      const reconciledSnapshot =
        replayable.length > 0 || resolvedCursor !== freshSnapshot.cursor
          ? applyLiveEventsToSnapshot(freshSnapshot, replayable, {
              lastAppliedSeq: null,
              cursor: resolvedCursor || null,
              seenTurnsByScenario: seenTurnsByScenarioRef.current,
            })
          : freshSnapshot;

      for (const trial of reconciledSnapshot.trials ?? EMPTY_TRIALS) {
        const tracked = trialSeenTurnIndicesByTrial.get(trial);
        if (tracked) {
          seenTurnsByScenarioRef.current.set(trial.scenario_key, tracked);
        } else {
          const existingTracked = seenTurnsByScenarioRef.current.get(
            trial.scenario_key,
          );
          if (existingTracked && existingTracked.size !== trial.turn_count) {
            seenTurnsByScenarioRef.current.delete(trial.scenario_key);
          }
        }
      }

      if (typeof reconciledSnapshot.cursor === "string") {
        cursorRef.current = reconciledSnapshot.cursor;
      }

      if (currentSnapshot && Array.isArray(currentSnapshot.trials)) {
        const previousTrialsById = new Map(
          currentSnapshot.trials.map((trial) => [
            trial.call_execution_id,
            trial,
          ]),
        );
        for (const nextTrial of reconciledSnapshot.trials ?? EMPTY_TRIALS) {
          const previousTrial = previousTrialsById.get(
            nextTrial.call_execution_id,
          );
          if (!previousTrial || isTrialFinalized(nextTrial)) continue;
          const startedAtChanged =
            Boolean(previousTrial.started_at) &&
            Boolean(nextTrial.started_at) &&
            previousTrial.started_at !== nextTrial.started_at;
          if (startedAtChanged) {
            seenTurnsByScenarioRef.current.delete(nextTrial.scenario_key);
            bumpTrialRetryEpoch(
              queryClient,
              executionId,
              nextTrial.call_execution_id,
            );
            const trialKey = liveTrialEvidenceKey(
              executionId,
              nextTrial.call_execution_id,
            );
            if (
              queryClient.getQueryState(trialKey)?.fetchStatus === "fetching"
            ) {
              queryClient.cancelQueries({ queryKey: trialKey });
            }
            queryClient.invalidateQueries({ queryKey: trialKey });
          }
        }
      }

      return { snapshot: reconciledSnapshot, accepted: true };
    },
    [executionId, queryClient],
  );

  const snapshotQuery = useQuery({
    queryKey: liveRunKey(executionId),
    queryFn: async ({ signal }) => {
      const requestId = beginSnapshotRequest();
      try {
        const freshSnapshot = await fetchLiveRunSnapshot(executionId, {
          signal,
        });
        const { snapshot: reconciled } = reconcileResolvedSnapshot(
          requestId,
          freshSnapshot,
        );
        return reconciled;
      } finally {
        inFlightSnapshotsRef.current.delete(requestId);
      }
    },
    enabled: Boolean(executionId) && enabled,
    staleTime: 0,
    refetchOnMount: true,
    refetchInterval:
      isPollingFallback || awaitingFinalization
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
    Boolean(executionId) &&
    enabled &&
    Boolean(snapshot?.run?.status) &&
    !isTerminal;

  if (
    snapshot &&
    typeof snapshot.cursor === "string" &&
    snapshot.cursor.length > 0 &&
    cursorRef.current.length === 0
  ) {
    cursorRef.current = snapshot.cursor;
  }

  const refreshAuthoritativeSnapshot = useCallback(
    async (signal) => {
      if (!executionId) return null;
      const requestId = beginSnapshotRequest();
      try {
        const freshSnapshot = await fetchLiveRunSnapshot(executionId, {
          signal,
        });
        if (signal?.aborted) return null;
        const { snapshot: reconciled, accepted } = reconcileResolvedSnapshot(
          requestId,
          freshSnapshot,
        );
        if (accepted) {
          queryClient.setQueryData(liveRunKey(executionId), reconciled);
          invalidateUnsettledTrials(queryClient, executionId, reconciled);
        }
        return reconciled;
      } finally {
        inFlightSnapshotsRef.current.delete(requestId);
      }
    },
    [beginSnapshotRequest, executionId, queryClient, reconcileResolvedSnapshot],
  );

  const applyEventsToCaches = useCallback(
    (events, authoritativeCursor = null) => {
      if (!executionId) return { sawTerminal: false };

      const hasEvents = Array.isArray(events) && events.length > 0;
      const hasCursor =
        typeof authoritativeCursor === "string" &&
        authoritativeCursor.length > 0;
      if (!hasEvents && !hasCursor) {
        return { sawTerminal: false };
      }

      const snapshotCacheKey = liveRunKey(executionId);
      const currentSnapshot = queryClient.getQueryData(snapshotCacheKey);
      const previousLastSeq = lastSeqRef.current;
      const unseenEvents = hasEvents
        ? normalizeOrderedEvents(events, previousLastSeq)
        : [];
      let updatedSnapshot = currentSnapshot;

      if (currentSnapshot) {
        updatedSnapshot = applyLiveEventsToSnapshot(
          currentSnapshot,
          unseenEvents,
          {
            lastAppliedSeq: previousLastSeq,
            cursor: hasCursor ? authoritativeCursor : null,
            seenTurnsByScenario: seenTurnsByScenarioRef.current,
          },
        );
        if (updatedSnapshot !== currentSnapshot) {
          for (const trial of updatedSnapshot.trials ?? EMPTY_TRIALS) {
            const tracked = trialSeenTurnIndicesByTrial.get(trial);
            if (tracked) {
              seenTurnsByScenarioRef.current.set(trial.scenario_key, tracked);
            }
          }
          queryClient.setQueryData(snapshotCacheKey, updatedSnapshot);
        }
      }

      if (hasCursor) {
        cursorRef.current = authoritativeCursor;
        // Authoritative REST cursor now covers everything up through this page.
        unconfirmedWsEventsRef.current = [];
        for (const pending of inFlightSnapshotsRef.current.values()) {
          pending.latestCursor = authoritativeCursor;
        }
      }

      if (unseenEvents.length > 0) {
        let highestSeq = lastSeqRef.current;
        for (const event of unseenEvents) {
          if (
            typeof event?.seq === "number" &&
            Number.isFinite(event.seq) &&
            (highestSeq === null || event.seq > highestSeq)
          ) {
            highestSeq = event.seq;
          }
        }
        if (highestSeq !== null) {
          lastSeqRef.current = highestSeq;
        }

        for (const pending of inFlightSnapshotsRef.current.values()) {
          pending.events.push(...unseenEvents);
          if (pending.events.length > MAX_BUFFERED_WS_EVENTS) {
            pending.events = pending.events.slice(-MAX_BUFFERED_WS_EVENTS);
          }
        }

        if (!hasCursor) {
          unconfirmedWsEventsRef.current.push(...unseenEvents);
          if (unconfirmedWsEventsRef.current.length > MAX_BUFFERED_WS_EVENTS) {
            unconfirmedWsEventsRef.current =
              unconfirmedWsEventsRef.current.slice(-MAX_BUFFERED_WS_EVENTS);
          }
        }
      }

      if (unseenEvents.length === 0) {
        return { sawTerminal: false };
      }

      const trials = updatedSnapshot?.trials ?? EMPTY_TRIALS;
      const trialByScenarioKey = new Map();
      for (const trial of trials) {
        trialByScenarioKey.set(trial.scenario_key, trial);
      }

      const touchedTrials = new Map();
      const retriedTrials = new Set();
      const monitorTrialsToRefresh = new Set();
      let sawTerminal = false;

      for (const event of unseenEvents) {
        if (event.type === LIVE_VIEW_EVENT_TYPE.TERMINAL) {
          sawTerminal = true;
          continue;
        }
        const scenarioKey = extractScenarioKey(event);
        const matchingTrial = scenarioKey
          ? trialByScenarioKey.get(scenarioKey)
          : null;
        if (!matchingTrial) continue;

        if (event.type === LIVE_VIEW_EVENT_TYPE.SCENARIO_RETRIED) {
          touchedTrials.set(matchingTrial.call_execution_id, matchingTrial);
          retriedTrials.add(matchingTrial.call_execution_id);
          monitorTrialsToRefresh.delete(matchingTrial.call_execution_id);
        } else if (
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

      const retriedTrialsNeedingRefetch = new Set();
      for (const callExecutionId of retriedTrials) {
        bumpTrialRetryEpoch(queryClient, executionId, callExecutionId);
        const trialKey = liveTrialEvidenceKey(executionId, callExecutionId);
        const queryState = queryClient.getQueryState(trialKey);
        const hadCachedData = Boolean(queryClient.getQueryData(trialKey));
        if (queryState?.fetchStatus === "fetching") {
          queryClient.cancelQueries({ queryKey: trialKey });
          if (!hadCachedData) {
            retriedTrialsNeedingRefetch.add(callExecutionId);
          }
        }
      }

      for (const [callExecutionId, trial] of touchedTrials.entries()) {
        const trialKey = liveTrialEvidenceKey(executionId, callExecutionId);
        if (queryClient.getQueryData(trialKey)) {
          const currentEpoch = getTrialRetryEpoch(
            queryClient,
            executionId,
            callExecutionId,
          );
          const cachedEpoch = getTrialEvidenceEpoch(
            queryClient,
            executionId,
            callExecutionId,
          );
          queryClient.setQueryData(trialKey, (previousEvidence) => {
            const baseEvidence =
              previousEvidence &&
              !previousEvidence.final &&
              cachedEpoch < currentEpoch &&
              !retriedTrials.has(callExecutionId)
                ? { ...previousEvidence, turns: [] }
                : previousEvidence;
            return applyLiveEventsToTrial(
              baseEvidence,
              unseenEvents,
              trial.scenario_key,
            );
          });
          setTrialEvidenceEpoch(
            queryClient,
            executionId,
            callExecutionId,
            currentEpoch,
          );
        }
      }

      for (const callExecutionId of retriedTrialsNeedingRefetch) {
        const trialKey = liveTrialEvidenceKey(executionId, callExecutionId);
        queryClient.invalidateQueries({ queryKey: trialKey });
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
        setAwaitingFinalization(true);
      }

      return { sawTerminal };
    },
    [executionId, queryClient],
  );

  const drainBufferedSocketEvents = useCallback(
    ({ skipGapsThroughSeq = null } = {}) => {
      const pending = bufferedSocketEventsRef.current;
      if (pending.length === 0) {
        return { sawTerminal: false, gapTargetSeq: null, forceResync: false };
      }
      bufferedSocketEventsRef.current = [];

      const sorted = pending
        .map((entry, index) => ({ ...entry, index }))
        .sort((left, right) => {
          const leftSeq = left.frameSeq ?? Number.MAX_SAFE_INTEGER;
          const rightSeq = right.frameSeq ?? Number.MAX_SAFE_INTEGER;
          if (leftSeq !== rightSeq) return leftSeq - rightSeq;
          return left.index - right.index;
        });

      let sawTerminal = false;
      let gapTargetSeq = null;
      let forceResync = false;

      for (let index = 0; index < sorted.length; index += 1) {
        const entry = sorted[index];
        if (entry.frameSeq === null) {
          forceResync = true;
          break;
        }

        const lastSeq = lastSeqRef.current;
        if (lastSeq !== null && entry.frameSeq <= lastSeq) {
          continue;
        }

        if (lastSeq !== null && entry.frameSeq > lastSeq + 1) {
          if (
            typeof skipGapsThroughSeq === "number" &&
            entry.frameSeq <= skipGapsThroughSeq
          ) {
            logger.warn(
              "Live run event sequence gap persisted after catch-up",
              {
                expectedSeq: lastSeq + 1,
                appliedSeq: entry.frameSeq,
              },
            );
          } else {
            const remaining = sorted.slice(index);
            bufferedSocketEventsRef.current = remaining.map(
              ({ event, frameSeq }) => ({ event, frameSeq }),
            );
            gapTargetSeq = remaining.reduce(
              (maxSeq, item) =>
                item.frameSeq !== null && item.frameSeq > maxSeq
                  ? item.frameSeq
                  : maxSeq,
              entry.frameSeq,
            );
            break;
          }
        }

        const result = applyEventsToCaches([entry.event], null);
        if (result.sawTerminal) {
          sawTerminal = true;
        }
      }

      return { sawTerminal, gapTargetSeq, forceResync };
    },
    [applyEventsToCaches],
  );

  const requestCatchUp = useCallback(
    async ({
      force = false,
      refreshAuthoritative = false,
      targetSeq = null,
    } = {}) => {
      if (
        !executionId ||
        !activeStreamRef.current ||
        previousExecutionIdRef.current !== executionId
      ) {
        return;
      }

      if (catchUpInFlightRef.current) {
        catchUpQueuedRef.current.force =
          catchUpQueuedRef.current.force || force;
        catchUpQueuedRef.current.refreshAuthoritative =
          catchUpQueuedRef.current.refreshAuthoritative || refreshAuthoritative;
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

        if (refreshAuthoritative) {
          try {
            const refreshed = await refreshAuthoritativeSnapshot(
              controller.signal,
            );
            if (controller.signal.aborted || !activeStreamRef.current) return;
            if (refreshed && isTerminalLiveRunStatus(refreshed.run?.status)) {
              bufferedSocketEventsRef.current = [];
              setAwaitingFinalization(false);
              return;
            }
          } catch (error) {
            if (controller.signal.aborted || isAbortError(error)) return;
            logger.warn(
              "Live run authoritative snapshot refresh failed",
              error,
            );
          }
        }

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

        let afterCursor = cursorRef.current || currentSnapshot.cursor || "";
        let hasMore = true;
        let sawTerminalDuringDrain = false;

        while (hasMore) {
          if (controller.signal.aborted || !activeStreamRef.current) return;
          const batch = await fetchAllLiveRunEvents(executionId, {
            after: afterCursor || undefined,
            signal: controller.signal,
          });
          if (controller.signal.aborted || !activeStreamRef.current) return;

          const nextCursor = batch.cursor || afterCursor;
          const cursorAdvanced =
            Boolean(nextCursor) && nextCursor !== afterCursor;

          if (batch.events.length > 0 || cursorAdvanced) {
            const { sawTerminal } = applyEventsToCaches(
              batch.events,
              nextCursor || null,
            );
            sawTerminalDuringDrain = sawTerminalDuringDrain || sawTerminal;
          }

          afterCursor = nextCursor;
          hasMore = Boolean(batch.hasMore) && cursorAdvanced;
        }

        baselineEstablishedRef.current = true;

        // Merge any WebSocket frames buffered while catch-up was in flight
        // once REST catch-up has established an ordered baseline. If this drain
        // already targeted a gap (targetSeq) and reached has_more: false without
        // filling it, advance past the permanent seq hole instead of looping.
        const drainedBuffer = drainBufferedSocketEvents({
          skipGapsThroughSeq: typeof targetSeq === "number" ? targetSeq : null,
        });
        if (drainedBuffer.sawTerminal) {
          sawTerminalDuringDrain = true;
        }
        if (drainedBuffer.forceResync) {
          catchUpQueuedRef.current.force = true;
        }
        if (
          drainedBuffer.gapTargetSeq !== null &&
          (catchUpQueuedRef.current.targetSeq === null ||
            drainedBuffer.gapTargetSeq > catchUpQueuedRef.current.targetSeq)
        ) {
          catchUpQueuedRef.current.targetSeq = drainedBuffer.gapTargetSeq;
        }

        if (
          sawTerminalDuringDrain &&
          !controller.signal.aborted &&
          activeStreamRef.current
        ) {
          try {
            const finalSnapshot = await refreshAuthoritativeSnapshot(
              controller.signal,
            );
            if (
              finalSnapshot &&
              isTerminalLiveRunStatus(finalSnapshot.run?.status)
            ) {
              setAwaitingFinalization(false);
            }
          } catch (error) {
            if (!controller.signal.aborted && !isAbortError(error)) {
              logger.warn(
                "Live run post-terminal snapshot refresh failed",
                error,
              );
            }
          }
        }
      } catch (error) {
        if (!controller.signal.aborted && !isAbortError(error)) {
          logger.warn("Live run event catch-up failed", error);
          if (activeStreamRef.current && baselineEstablishedRef.current) {
            // Apply contiguous WS frames buffered during the failed catch-up; gaps stay buffered.
            const drainedBuffer = drainBufferedSocketEvents();
            if (drainedBuffer.forceResync) {
              catchUpQueuedRef.current.force = true;
            }
          }
        }
      } finally {
        const isStaleCatchUp =
          controller.signal.aborted ||
          previousExecutionIdRef.current !== executionId;
        if (catchUpAbortRef.current === controller) {
          catchUpAbortRef.current = null;
        }
        if (isStaleCatchUp) {
          if (
            previousExecutionIdRef.current === executionId &&
            catchUpAbortRef.current === null
          ) {
            catchUpInFlightRef.current = false;
          }
        } else {
          catchUpInFlightRef.current = false;

          const queued = catchUpQueuedRef.current;
          const needsFollowUp =
            activeStreamRef.current &&
            (queued.force ||
              queued.refreshAuthoritative ||
              (queued.targetSeq !== null &&
                (lastSeqRef.current === null ||
                  queued.targetSeq > lastSeqRef.current)));
          catchUpQueuedRef.current = {
            force: false,
            refreshAuthoritative: false,
            targetSeq: null,
          };
          if (needsFollowUp) {
            requestCatchUp({
              force: queued.force,
              refreshAuthoritative: queued.refreshAuthoritative,
              targetSeq: queued.targetSeq,
            });
          }
        }
      }
    },
    [
      applyEventsToCaches,
      drainBufferedSocketEvents,
      executionId,
      queryClient,
      refreshAuthoritativeSnapshot,
    ],
  );

  const handleSocketOpen = useCallback(
    ({ isReconnect, recoveredFromFailure }) => {
      baselineEstablishedRef.current = false;
      requestCatchUp({
        force: true,
        refreshAuthoritative: isReconnect || recoveredFromFailure,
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

      if (catchUpInFlightRef.current || !baselineEstablishedRef.current) {
        bufferedSocketEventsRef.current.push({ event, frameSeq });
        if (bufferedSocketEventsRef.current.length > MAX_BUFFERED_WS_EVENTS) {
          bufferedSocketEventsRef.current =
            bufferedSocketEventsRef.current.slice(-MAX_BUFFERED_WS_EVENTS);
        }
        if (!catchUpInFlightRef.current) {
          requestCatchUp({ force: true });
        }
        return;
      }

      if (frameSeq === null) {
        requestCatchUp({ force: true });
        return;
      }

      const lastSeq = lastSeqRef.current;
      if (lastSeq !== null && frameSeq <= lastSeq) {
        return;
      }

      if (lastSeq !== null && frameSeq > lastSeq + 1) {
        bufferedSocketEventsRef.current.push({ event, frameSeq });
        requestCatchUp({ targetSeq: frameSeq });
        return;
      }

      const { sawTerminal } = applyEventsToCaches([event], null);
      if (sawTerminal) {
        // Guest terminal is advisory; refresh authoritative snapshot without
        // prematurely closing the socket before the platform finalizer confirms.
        requestCatchUp({ force: true, refreshAuthoritative: true });
      }
    },
    [applyEventsToCaches, requestCatchUp],
  );

  const handleSocketResync = useCallback(() => {
    requestCatchUp({ force: true, refreshAuthoritative: true });
  }, [requestCatchUp]);

  useEffect(() => {
    activeStreamRef.current = shouldConnectSocket;
    return () => {
      activeStreamRef.current = false;
    };
  }, [executionId, shouldConnectSocket]);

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
    if (isTerminal) {
      setAwaitingFinalization(false);
      if (!wasTerminalRef.current && executionId) {
        invalidateUnsettledTrials(
          queryClient,
          executionId,
          queryClient.getQueryData(liveRunKey(executionId)),
        );
      }
      wasTerminalRef.current = true;
    } else {
      wasTerminalRef.current = false;
    }
  }, [executionId, isTerminal, queryClient]);

  useEffect(() => {
    if (!enabled || !executionId) {
      setAwaitingFinalization(false);
    }
  }, [enabled, executionId]);

  useEffect(() => {
    if (shouldConnectSocket) return undefined;
    if (catchUpAbortRef.current) {
      catchUpAbortRef.current.abort();
      catchUpAbortRef.current = null;
    }
    catchUpInFlightRef.current = false;
    baselineEstablishedRef.current = false;
    bufferedSocketEventsRef.current = [];
    catchUpQueuedRef.current = {
      force: false,
      refreshAuthoritative: false,
      targetSeq: null,
    };
    return undefined;
  }, [shouldConnectSocket]);

  useEffect(
    () => () => {
      inFlightSnapshotsRef.current.clear();
      unconfirmedWsEventsRef.current = [];
      bufferedSocketEventsRef.current = [];
      seenTurnsByScenarioRef.current.clear();
      baselineEstablishedRef.current = false;
      catchUpInFlightRef.current = false;
      catchUpQueuedRef.current = {
        force: false,
        refreshAuthoritative: false,
        targetSeq: null,
      };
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
  const pollFallbackRef = useRef(pollFallback);
  pollFallbackRef.current = pollFallback;

  const query = useQuery({
    queryKey: liveTrialEvidenceKey(executionId, callExecutionId),
    queryFn: async ({ signal }) => {
      const startEpoch = getTrialRetryEpoch(
        queryClient,
        executionId,
        callExecutionId,
      );
      const freshEvidence = await fetchLiveTrialEvidence(
        executionId,
        callExecutionId,
        { signal },
      );
      // A cancelled fetch must not read again with its aborted signal, or record
      // an attempt for evidence that never reaches the cache. Whatever cancelled
      // it starts a new fetch when one is needed.
      signal.throwIfAborted();
      const currentEpoch = getTrialRetryEpoch(
        queryClient,
        executionId,
        callExecutionId,
      );
      const currentEvidence = queryClient.getQueryData(
        liveTrialEvidenceKey(executionId, callExecutionId),
      );
      if (currentEpoch !== startEpoch) {
        if (
          currentEvidence &&
          getTrialEvidenceEpoch(queryClient, executionId, callExecutionId) ===
            currentEpoch
        ) {
          return currentEvidence;
        }
        const retriedEvidence = await fetchLiveTrialEvidence(
          executionId,
          callExecutionId,
          { signal },
        );
        signal.throwIfAborted();
        setTrialEvidenceEpoch(
          queryClient,
          executionId,
          callExecutionId,
          currentEpoch,
        );
        return retriedEvidence;
      }
      if (freshEvidence.final) {
        setTrialEvidenceEpoch(
          queryClient,
          executionId,
          callExecutionId,
          startEpoch,
        );
        return freshEvidence;
      }
      const currentSnapshot = queryClient.getQueryData(liveRunKey(executionId));
      const snapshotTrial =
        currentSnapshot?.trials?.find(
          (trial) => trial.call_execution_id === callExecutionId,
        ) ?? null;
      const isSameRetryEpoch =
        getTrialEvidenceEpoch(queryClient, executionId, callExecutionId) ===
        startEpoch;
      if (
        isSameRetryEpoch &&
        currentEvidence &&
        !currentEvidence.final &&
        Array.isArray(currentEvidence.turns) &&
        currentEvidence.turns.length > 0 &&
        !shouldReplaceCachedTrialTurns({
          freshEvidence,
          currentEvidence,
          snapshotTrial,
          snapshotRun: currentSnapshot?.run ?? null,
          pollFallback: pollFallbackRef.current,
        })
      ) {
        const mergedEvidence = mergeLiveTrialTurns(
          freshEvidence,
          currentEvidence.turns,
        );
        setTrialEvidenceEpoch(
          queryClient,
          executionId,
          callExecutionId,
          startEpoch,
        );
        return mergedEvidence;
      }
      setTrialEvidenceEpoch(
        queryClient,
        executionId,
        callExecutionId,
        startEpoch,
      );
      return freshEvidence;
    },
    enabled: Boolean(executionId) && Boolean(callExecutionId) && enabled,
    staleTime: 0,
    refetchInterval: (activeQuery) => {
      const data = activeQuery.state.data;
      if (data?.final) {
        return hasPendingTrialEvals(data) ? LIVE_POLL_INTERVAL_MS : false;
      }
      return pollFallback ? LIVE_POLL_INTERVAL_MS : false;
    },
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
    isRetrying: query.isError && query.isFetching,
    error: query.error ?? null,
    refetch: query.refetch,
  };
}
