/*
  One row per RL environment for the RL training page under Simulate: what is
  locked, whether a key exists, how training is going, and the next step.
*/
import { activeKeyOf } from "./release";
import {
  rlRunCountOf,
  rlRunningCountOf,
  rlRunsOf,
  testResultsOf,
  triesOf,
} from "./rlRuns";

/** The score of the best run on the test split (0–1), or null. */
export const bestTestOf = (env, envState, now = Date.now()) => {
  if (!envState?.lockedRelease) return null;
  const runs = rlRunsOf(env, envState, now);
  const rates = testResultsOf(env, envState, runs, now)
    .filter((t) => t.result)
    .map((t) => t.result.rate);
  return rates.length ? Math.max(...rates) : null;
};

/** What to do next on this environment, in two or three words. */
export const nextRlStepOf = (env, envState, now = Date.now()) => {
  if (!envState?.lockedRelease)
    return triesOf(envState).length ? "Lock" : "Try a task";
  const key = activeKeyOf(envState);
  if (!key || key.revokedAt) return "Create key";
  if (!rlRunCountOf(envState, now)) return "Run the command";
  const runs = rlRunsOf(env, envState, now);
  const waiting = testResultsOf(env, envState, runs, now).some(
    (t) => t.verdict === "pending",
  );
  return waiting ? "Score on test" : "Review runs";
};

/** The row: { lock, version, hasKey, runs, running, best, next }. */
export const rlOverviewRowOf = (env, envState, now = Date.now()) => {
  const locked = envState?.lockedRelease || null;
  const key = activeKeyOf(envState);
  return {
    lockedAt: locked?.at || null,
    lockedVersion: locked?.version || null,
    hasKey: !!key && !key.revokedAt,
    runs: rlRunCountOf(envState, now),
    running: rlRunningCountOf(envState, now),
    best: bestTestOf(env, envState, now),
    next: nextRlStepOf(env, envState, now),
  };
};
