/*
  RL endpoint sample data. Without it every seeded environment opens its
  RL endpoint tab before the lock, so training runs, replays, compare and the
  test-split exam only show after someone locks an environment and makes a
  key by hand. Here each seeded chat or browser environment (the kinds with
  an RL endpoint tab) with scenarios in both splits is locked a few days back with a trainer key, so its RL endpoint tab has the
  seeded training runs. One environment, the one with the fewest scenarios,
  stays unlocked to show the before-lock flow.

  Runs once per store (flag `rlSeed`); an environment someone already locked,
  unlocked or made a key for is left as it is.
*/
import { canLockSplit, isRlEnv, lockPatch } from "./release";

const DAY = 24 * 3600 * 1000;

const liveScenarios = (es) =>
  (es?.scenarios || []).filter((s) => !s.archived).length;

export const withRlSeed = (state, now = Date.now()) => {
  if (!state?.byEnv || state.rlSeed) return state;
  try {
    const envs = (state.myEnvironments || []).filter((e) => {
      const es = state.byEnv[e.id];
      return (
        es &&
        isRlEnv(e) &&
        !es.lockedRelease &&
        !(es.rlLockHistory || []).length &&
        !(es.rlKeys || []).length &&
        canLockSplit(es)
      );
    });
    /* The before-lock flow keeps one example. */
    const keepOpen = envs.length > 1
      ? [...envs].sort(
          (a, b) =>
            liveScenarios(state.byEnv[a.id]) - liveScenarios(state.byEnv[b.id]),
        )[0].id
      : null;
    const byEnv = { ...state.byEnv };
    envs
      .filter((e) => e.id !== keepOpen)
      .forEach((env, i) => {
        const es = byEnv[env.id];
        /* The first locked 40 minutes ago, so its newest training run is
           still Running; the rest 1–6 days ago. The key a few minutes after. */
        const lockedAt = i === 0 ? now - 40 * 60 * 1000 : now - (1 + ((i - 1) % 6)) * DAY;
        const keyAt = lockedAt + 10 * 60 * 1000;
        const tail = env.id.replace(/[^a-z0-9]/gi, "").slice(-4).padStart(4, "0");
        byEnv[env.id] = {
          ...es,
          ...lockPatch(env, es, lockedAt),
          rlKeys: [
            {
              id: `rlk-seed-${env.id}`,
              masked: `fi_rl_••••••••${tail}`,
              split: "train",
              createdAt: new Date(keyAt).toISOString(),
            },
          ],
        };
      });
    return { ...state, byEnv, rlSeed: true };
  } catch (err) {
    // eslint-disable-next-line no-console
    console.warn("[store] RL endpoint sample skipped", err);
    return state;
  }
};
