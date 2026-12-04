import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";

import {
  FINAL_LIVE_TRIAL_STATES,
  LIVE_TRIAL_STATE,
} from "src/api/simulate-environments/liveRun.constants";

import {
  LIVE_SCENARIO_COPY,
  LIVE_TRIAL_QUERY_PARAM,
} from "./liveScenarioList.constants";

function getFinishedTimestampMs(trial) {
  const timestamp = trial?.ended_at || trial?.started_at;
  if (!timestamp) {
    return -1;
  }
  const parsed = Date.parse(timestamp);
  return Number.isNaN(parsed) ? -1 : parsed;
}

/**
 * Picks the active running trial, sticking to `preferredTrialId` while it
 * remains running so concurrent trials do not flicker in the stage.
 *
 * @param {Array<Object>} trials
 * @param {string | null} [preferredTrialId]
 * @returns {Object | null}
 */
export function findRunningTrial(trials, preferredTrialId = null) {
  if (!Array.isArray(trials) || trials.length === 0) {
    return null;
  }
  let firstRunningTrial = null;
  for (const trial of trials) {
    if (trial.state !== LIVE_TRIAL_STATE.RUNNING) {
      continue;
    }
    if (preferredTrialId && trial.call_execution_id === preferredTrialId) {
      return trial;
    }
    if (!firstRunningTrial) {
      firstRunningTrial = trial;
    }
  }
  return firstRunningTrial;
}

/**
 * Resolves the trial that auto-follow should display when no `?trial=` pin is
 * set: running trial first, then grading, then the previously followed active
 * trial, then the latest finished trial, and finally the first queued trial.
 *
 * @param {Array<Object>} trials
 * @param {string | null} [preferredTrialId]
 * @returns {Object | null}
 */
export function findAutoFollowTrial(trials, preferredTrialId = null) {
  if (!Array.isArray(trials) || trials.length === 0) {
    return null;
  }

  const runningTrial = findRunningTrial(trials, preferredTrialId);
  if (runningTrial) {
    return runningTrial;
  }

  let firstGradingTrial = null;
  for (const trial of trials) {
    if (trial.state !== LIVE_TRIAL_STATE.GRADING) {
      continue;
    }
    if (preferredTrialId && trial.call_execution_id === preferredTrialId) {
      return trial;
    }
    if (!firstGradingTrial) {
      firstGradingTrial = trial;
    }
  }
  if (firstGradingTrial) {
    return firstGradingTrial;
  }

  if (preferredTrialId) {
    const previousTrial = trials.find(
      (trial) => trial.call_execution_id === preferredTrialId,
    );
    if (previousTrial && previousTrial.state !== LIVE_TRIAL_STATE.QUEUED) {
      return previousTrial;
    }
  }

  let latestFinishedTrial = null;
  let latestFinishedTimestamp = -1;
  for (const trial of trials) {
    if (!FINAL_LIVE_TRIAL_STATES.has(trial.state)) {
      continue;
    }
    const timestamp = getFinishedTimestampMs(trial);
    if (!latestFinishedTrial || timestamp >= latestFinishedTimestamp) {
      latestFinishedTrial = trial;
      latestFinishedTimestamp = timestamp;
    }
  }
  if (latestFinishedTrial) {
    return latestFinishedTrial;
  }

  return trials[0] ?? null;
}

/**
 * Manages live scenario trial selection backed by URL query `?trial=<id>`.
 * When unpinned, follows the currently running (or grading/latest active)
 * trial. Clicking any trial pins it in the URL; when viewing a non-running
 * trial while another trial is running, exposes `canReturnToRunning` and
 * `returnToRunning` to clear the pin and snap back to auto-following.
 * If `?trial=` points to a trial that does not exist after trials load, sets
 * `trialNotFoundNotice` and drops the invalid parameter via replace.
 *
 * @param {{ trials?: Array<Object>, loading?: boolean, syncUrl?: boolean }} [options]
 */
export default function useLiveTrialSelection({
  trials = [],
  loading = false,
  syncUrl = true,
} = {}) {
  const [searchParams, setSearchParams] = useSearchParams();
  const [trialNotFoundNotice, setTrialNotFoundNotice] = useState(null);
  const lastFollowedIdRef = useRef(null);

  const pinnedTrialId = syncUrl
    ? searchParams.get(LIVE_TRIAL_QUERY_PARAM) || null
    : null;

  const pinnedTrial = useMemo(() => {
    if (!pinnedTrialId || !Array.isArray(trials) || trials.length === 0) {
      return null;
    }
    return (
      trials.find((trial) => trial.call_execution_id === pinnedTrialId) ?? null
    );
  }, [pinnedTrialId, trials]);

  useEffect(() => {
    if (
      !syncUrl ||
      loading ||
      !Array.isArray(trials) ||
      trials.length === 0 ||
      !pinnedTrialId ||
      pinnedTrial
    ) {
      return;
    }
    setTrialNotFoundNotice(LIVE_SCENARIO_COPY.trialNotFoundNotice);
    setSearchParams(
      (previousParams) => {
        if (!previousParams.has(LIVE_TRIAL_QUERY_PARAM)) {
          return previousParams;
        }
        const nextParams = new URLSearchParams(previousParams);
        nextParams.delete(LIVE_TRIAL_QUERY_PARAM);
        return nextParams;
      },
      { replace: true },
    );
  }, [loading, pinnedTrial, pinnedTrialId, setSearchParams, syncUrl, trials]);

  const runningTrial = useMemo(
    () => findRunningTrial(trials, lastFollowedIdRef.current),
    [trials],
  );

  const autoFollowTrial = useMemo(
    () => findAutoFollowTrial(trials, lastFollowedIdRef.current),
    [trials],
  );

  useEffect(() => {
    if (
      !pinnedTrial &&
      autoFollowTrial &&
      autoFollowTrial.state !== LIVE_TRIAL_STATE.QUEUED
    ) {
      lastFollowedIdRef.current = autoFollowTrial.call_execution_id;
    }
  }, [autoFollowTrial, pinnedTrial]);

  const isPinned = Boolean(pinnedTrial);
  const selectedTrial = pinnedTrial ?? autoFollowTrial;
  const selectedTrialId = selectedTrial?.call_execution_id ?? null;

  const isFollowing = Boolean(
    !isPinned &&
      selectedTrial &&
      (selectedTrial.state === LIVE_TRIAL_STATE.RUNNING ||
        selectedTrial.state === LIVE_TRIAL_STATE.GRADING),
  );

  const canReturnToRunning = Boolean(
    isPinned &&
      runningTrial &&
      selectedTrial &&
      selectedTrial.state !== LIVE_TRIAL_STATE.RUNNING &&
      selectedTrial.call_execution_id !== runningTrial.call_execution_id,
  );

  const dismissTrialNotFoundNotice = useCallback(() => {
    setTrialNotFoundNotice(null);
  }, []);

  const selectTrial = useCallback(
    (callExecutionId) => {
      setTrialNotFoundNotice(null);
      if (!syncUrl) {
        return;
      }
      setSearchParams(
        (previousParams) => {
          const nextParams = new URLSearchParams(previousParams);
          if (callExecutionId) {
            nextParams.set(LIVE_TRIAL_QUERY_PARAM, callExecutionId);
          } else {
            nextParams.delete(LIVE_TRIAL_QUERY_PARAM);
          }
          return nextParams;
        },
        { replace: true },
      );
    },
    [setSearchParams, syncUrl],
  );

  const returnToRunning = useCallback(() => {
    setTrialNotFoundNotice(null);
    if (!syncUrl) {
      return;
    }
    setSearchParams(
      (previousParams) => {
        const nextParams = new URLSearchParams(previousParams);
        nextParams.delete(LIVE_TRIAL_QUERY_PARAM);
        return nextParams;
      },
      { replace: true },
    );
  }, [setSearchParams, syncUrl]);

  return {
    selectedTrial,
    selectedTrialId,
    pinnedTrialId,
    isPinned,
    isFollowing,
    runningTrial,
    autoFollowTrial,
    canReturnToRunning,
    trialNotFoundNotice,
    dismissTrialNotFoundNotice,
    selectTrial,
    returnToRunning,
  };
}
