/* Training on the store environment: its lock and three runs under it.
   Scenario results rise by round, so every training page adds up. */
import { DAY, HOUR, MINUTE, ago, chance, newId, nowIso, uid } from "../../ids";
import { store, versionOf } from "./environments";

const TEST_EVERY = 4;
export const isTestKey = (scenario) => scenario.number % TEST_EVERY === 0;

const lockOf = ({ id, label, env, suite, at }) => ({
  id,
  label,
  env,
  suite,
  at,
  unlockedAt: null,
  by: "Priya Shah",
});
export const LOCKS = {
  [store.id]: [
    lockOf({
      id: uid("store:lock:1"),
      label: "2026.12.1",
      env: 4,
      suite: 6,
      at: ago(2.5 * DAY),
    }),
  ],
};
export const activeLock = (env) =>
  (LOCKS[env.id] ?? []).find((one) => !one.unlockedAt) ?? null;

export const lock = (env) => {
  LOCKS[env.id] ??= [];
  LOCKS[env.id].unshift(
    lockOf({
      id: newId("lock"),
      label: `2026.12.${LOCKS[env.id].length + 1}`,
      env: versionOf(env, "environment").n,
      suite: versionOf(env, "suite").n,
      at: nowIso(),
    }),
  );
};
export const unlock = (env) => {
  const now = activeLock(env);
  if (now) now.unlockedAt = nowIso();
};

const PER_ROUND = 8;
const attemptsOf = (run) => {
  const pool = store.scenarios.filter((one) => !isTestKey(one));
  return Array.from({ length: run.rounds * PER_ROUND }, (_, i) => {
    const round = Math.floor(i / PER_ROUND) + 1;
    const scenario = pool[(i * 7 + run.n) % pool.length];
    const seed = `${run.id}:${i}`;
    const lost = chance(`${seed}:lost`) > 0.96;
    const passed =
      scenario.hard + (chance(seed) - 0.5) * 0.4 <=
      run.from + (run.to - run.from) * (round / run.rounds);
    const opened =
      Date.parse(run.startedAt) + i * run.gap + (round - 1) * 4 * MINUTE;
    return {
      ref: `at_${uid(seed)}`,
      number: i + 1,
      round,
      checkpoint: `${run.name}-${String(round * 100).padStart(4, "0")}`,
      scenario,
      result: lost ? "not_scored" : passed ? "passed" : "failed",
      openedAt: new Date(opened).toISOString(),
      finishedAt: new Date(opened + 70000).toISOString(),
      steps: 4 + Math.floor(chance(`${seed}:s`) * 7),
      run,
    };
  });
};

const training = (n, spec) => {
  const run = { n, id: uid(`store:training:${n}`), gap: 3 * MINUTE, ...spec };
  run.ref = `tr_${run.id}`;
  run.lockId = LOCKS[store.id][0].id;
  run.attempts = attemptsOf(run);
  return run;
};

export const TRAINING = {
  [store.id]: [
    training(3, {
      name: "refunds-agent-a",
      trains: "model",
      state: "running",
      rounds: 3,
      from: 0.35,
      to: 0.62,
      startedAt: ago(2 * HOUR),
      endedAt: null,
      heldOut: null,
    }),
    training(2, {
      name: "refunds-model-b",
      trains: "agent",
      state: "finished",
      rounds: 6,
      from: 0.5,
      to: 0.92,
      startedAt: ago(26 * HOUR),
      endedAt: ago(22 * HOUR),
      heldOut: { passed: 24, graded: 30 },
    }),
    training(1, {
      name: "refunds-model-a",
      trains: "agent",
      state: "finished",
      rounds: 6,
      from: 0.45,
      to: 0.7,
      startedAt: ago(48 * HOUR),
      endedAt: ago(44 * HOUR),
      heldOut: { passed: 18, graded: 30 },
    }),
  ],
};
export const trainingOf = (env) => TRAINING[env.id] ?? [];
