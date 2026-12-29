/** @typedef {string | null | undefined} Id */

export const rlTrainingKeys = {
  all: ["rl-training"],
  anyAccess: ["simulate", "rl-access"],
  access: (/** @type {Id} */ envId) => ["simulate", "rl-access", envId],
  readyAccess: (/** @type {Id} */ suiteReleaseId) => [
    "simulate",
    "rl-access-ready",
    suiteReleaseId,
  ],
  support: (/** @type {Id} */ envId) => ["rl-training", "support", envId],
  // Without a page: the prefix every page of one environment's runs shares.
  /**
   * @param {Id} envId
   * @param {number} [page]
   * @param {Id} [lock]
   * @param {number} [pageSize]
   */
  runs: (envId, page, lock, pageSize) =>
    page === undefined
      ? ["rl-training", "runs", envId]
      : ["rl-training", "runs", envId, { page, lock, pageSize }],
  run: (/** @type {Id} */ envId, /** @type {Id} */ runRef) => [
    "rl-training",
    "run",
    envId,
    runRef,
  ],
  // part: scenarios | pass-rules | attempts | logs, each read for one run.
  /**
   * @param {Id} envId
   * @param {Id} runRef
   * @param {string} part
   * @param {object} params
   */
  runPart: (envId, runRef, part, params) => [
    "rl-training",
    "run",
    envId,
    runRef,
    part,
    params,
  ],
  attempt: (/** @type {Id} */ envId, /** @type {Id} */ ref) => [
    "rl-training",
    "attempt",
    envId,
    ref,
  ],
  attemptLog: (/** @type {Id} */ envId, /** @type {Id} */ ref) => [
    "rl-training",
    "attempt",
    envId,
    ref,
    "log",
  ],
  /**
   * @param {Id} envId
   * @param {string[]} refs
   * @param {Id} [lock]
   */
  compare: (envId, refs, lock) => [
    "rl-training",
    "compare",
    envId,
    refs.join(","),
    lock ?? null,
  ],
  locks: (/** @type {Id} */ envId) => ["rl-training", "locks", envId],
  workspaceRuns: (/** @type {object} */ params) => [
    "rl-training",
    "workspace-runs",
    params,
  ],
  // The environment's Training tab, which has its own endpoints.
  // read: runs | run-detail | held-out | compare | attempts.
  tab: (/** @type {Id} */ envId) => ["rl-training", "tab", envId],
  /**
   * @param {Id} envId
   * @param {string} read
   * @param {object} [params]
   */
  tabRead: (envId, read, params = {}) => [
    "rl-training",
    "tab",
    envId,
    read,
    params,
  ],
};

/**
 * A lock or unlock changes what every RL read of the environment says.
 * @param {import("@tanstack/react-query").QueryClient} queryClient
 * @param {Id} envId
 */
export const invalidateRlTraining = (queryClient, envId) => {
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.access(envId) });
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.runs(envId) });
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.locks(envId) });
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.support(envId) });
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.tab(envId) });
};
