export const rlTrainingKeys = {
  all: ["rl-training"],
  access: (envId) => ["simulate", "rl-access", envId],
  support: (envId) => ["rl-training", "support", envId],
  // Without a page: the prefix every page of one environment's runs shares.
  runs: (envId, page, lock, pageSize) =>
    page === undefined
      ? ["rl-training", "runs", envId]
      : ["rl-training", "runs", envId, { page, lock, pageSize }],
  run: (envId, runRef) => ["rl-training", "run", envId, runRef],
  // part: scenarios | pass-rules | attempts | logs, each read for one run.
  runPart: (envId, runRef, part, params) => [
    "rl-training",
    "run",
    envId,
    runRef,
    part,
    params,
  ],
  attempt: (envId, ref) => ["rl-training", "attempt", envId, ref],
  attemptLog: (envId, ref) => ["rl-training", "attempt", envId, ref, "log"],
  compare: (envId, refs) => ["rl-training", "compare", envId, refs.join(",")],
  locks: (envId) => ["rl-training", "locks", envId],
  workspaceRuns: (page, pageSize) => [
    "rl-training",
    "workspace-runs",
    { page, pageSize },
  ],
  // The environment's Training tab, which has its own endpoints.
  // read: runs | run-detail | held-out | compare | attempts.
  tab: (envId) => ["rl-training", "tab", envId],
  tabRead: (envId, read, params = {}) => [
    "rl-training",
    "tab",
    envId,
    read,
    params,
  ],
};

// A lock or unlock changes what every RL read of the environment says.
export const invalidateRlTraining = (queryClient, envId) => {
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.access(envId) });
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.runs(envId) });
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.locks(envId) });
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.support(envId) });
  queryClient.invalidateQueries({ queryKey: rlTrainingKeys.tab(envId) });
};
