/* Which scenarios a suite version holds, and how often each was edited by then. */
import { versionOf } from "./environments";

export const membersOf = (env, suite) => {
  const version = versionOf(env, "suite", suite);
  if (!version) return [];
  return version.keys
    ? env.scenarios.filter((one) => version.keys.includes(one.key))
    : env.scenarios.slice(0, version.size);
};

/** A scenario's revision in a suite version: 1, plus one per edit up to it. */
export const revisionIn = (env, suite, key) =>
  1 +
  env.suiteVersions.filter((one) => one.n <= suite && one.edited.includes(key))
    .length;

/** What one version of the suite changed against another. */
export const suiteChanges = (env, from, to) => {
  const [low, high] = from < to ? [from, to] : [to, from];
  const before = new Set(membersOf(env, low).map((one) => one.key));
  const after = membersOf(env, high);
  return {
    added: after.filter((one) => !before.has(one.key)),
    edited: after.filter(
      (one) =>
        before.has(one.key) &&
        revisionIn(env, low, one.key) !== revisionIn(env, high, one.key),
    ),
  };
};
