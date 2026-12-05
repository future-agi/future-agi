/*
  Earlier locks keep their scores: unlocking stops a lock's runs, but the runs
  and their test scores stay readable. Each earlier lock is rebuilt as it stood
  the moment it was unlocked.
*/
import { rlRunsOf, testResultsOf } from "./rlRuns";

/** [{ version, at, unlockedAt, runs, tests }], newest lock first. */
export const earlierLockRunsOf = (env, envState) =>
  (envState?.rlLockHistory || []).map((l) => {
    const until = Date.parse(l.unlockedAt) || Date.now();
    const state = {
      ...envState,
      lockedRelease: {
        version: l.version,
        at: l.at,
        splits: l.splits,
        rewardVersion: "reward r1",
      },
      rlCancelledAt: l.unlockedAt,
    };
    const runs = rlRunsOf(env, state, until);
    return {
      version: l.version,
      at: l.at,
      unlockedAt: l.unlockedAt,
      runs,
      tests: testResultsOf(env, state, runs, until),
    };
  });
