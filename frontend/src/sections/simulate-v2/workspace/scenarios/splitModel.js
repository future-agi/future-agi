import { isRlEnv, splitOf } from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";

/* The Split column's model: one read of the env's split, shared by the
   column, the filter, the summary and the selection bar. Null for voice and
   multi environments — RL is chat and browser only, so nothing new shows. */

export const SPLIT_CHOICES = ["Train", "Test"];
export const SPLIT_LABEL = { train: "Train", test: "Test" };

const whenOf = (at) =>
  at
    ? new Date(at).toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
      })
    : "";

export function splitModelOf(env, envState) {
  if (!isRlEnv(env) || !envState) return null;
  const s = splitOf(envState);
  const lr = envState.lockedRelease;
  /* Scenarios added after the lock sit outside it: "Not in v2". */
  const notIn = s.locked
    ? `Not in ${envLabelOf(env, envState, lr?.version) || lr?.version || "the lock"}`
    : null;
  return {
    of: s.of,
    notIn,
    choices: notIn ? [...SPLIT_CHOICES, notIn] : SPLIT_CHOICES,
    locked: s.locked,
    train: s.train.length,
    test: s.test.length,
    moved: s.moved,
    lockTip: s.locked
      ? `Locked ${whenOf(lr?.at)}${lr?.version ? ` · ${envLabelOf(env, envState, lr.version) || lr.version}` : ""}`.trim()
      : null,
  };
}

/* "Train 44 · Test 11 · 3 moved" */
export const splitSummary = (m) =>
  `Train ${m.train} · Test ${m.test}${m.moved > 0 ? ` · ${m.moved} moved` : ""}`;

/* Filter values ("Train" / "Test") against a row. */
export const matchesSplit = (m, row, values) =>
  !m ||
  !values?.length ||
  values.some((v) =>
    m.of(row.id) ? SPLIT_LABEL[m.of(row.id)] === v : !!m.notIn && v === m.notIn,
  );

/* Which moves the selection allows: only rows not already there move. */
export function moveOptionsOf(m, ids) {
  if (!m) return null;
  const sides = ids.map((id) => m.of(id)).filter(Boolean);
  return {
    toTest: sides.some((s) => s === "train"),
    toTrain: sides.some((s) => s === "test"),
  };
}
