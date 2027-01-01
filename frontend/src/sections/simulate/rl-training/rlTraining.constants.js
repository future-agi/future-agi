import { format } from "date-fns";
import { paths } from "src/routes/paths";
import {
  API_TRAINS,
  NUM_SX,
  RL_COMPARE_LOCK_PARAM,
  RL_COMPARE_MAX,
  RL_COMPARE_PARAM,
  RL_RUN_PARAM,
  RL_SETUP_PARAM,
  RL_RUNS_COPY,
  plural,
} from "src/sections/simulate/environments/workspace/rl/rl.constants";

// Simulate › RL training.
export const RL_TRAINING_COPY = {
  setupFor: (name) => `Set up RL training for ${name}`,
  title: "RL training",
  subtitle: "Every training run across your environments.",
  loadError: "Couldn't load training runs",
  retry: "Try again",
  empty: "No chat environments yet",
  emptyBody: "RL training runs on chat environments. Build one in Environment.",
  toggle: (open, name) => `${open ? "Collapse" : "Expand"} ${name}`,
  notLocked: "Not locked",
  readyBadge: "Ready",
  readyEnvironment: "Ready environment",
  locked: (label, at) =>
    at ? `${label} · locked ${format(new Date(at), "MMM d")}` : label,
  noRuns: (lock) => `No runs yet · ${lock}`,
  build: "Build environment",
  setup: "Set up training",
  setupOn: (name) => `Set up training on ${name}`,
  actionsFor: (name) => `Actions for ${name}`,
  open: "Open",
  pick: {
    untagged:
      "These attempts have no run name, so they can't be compared or deleted",
    otherEnvironment: "Pick runs of one environment",
    notActiveLock: "Only runs on the active lock can be compared",
    otherLock: "Pick runs trained on the same lock",
    noAttempts: "A run with no attempts yet can't be compared",
    allSelected: `To compare, clear this and pick 2 to ${RL_COMPARE_MAX} runs`,
  },
  runCount: (count) => plural(count, "run"),
  selectPage: "Select all runs on this page",
  selectAll: (count) => `Select all ${count.toLocaleString()}`,
  selectAllTip:
    "Every run on this list you can delete, on all pages. Running and hosted runs stay out, and so do runs whose held-out test is running.",
  compareWith: (name) => `Compare with ${name}`,
  noEarlierRun: "No earlier run of this kind to compare with",
  noMatch: "No runs match these filters",
  clearFilters: "Clear filters",
  clear: (shown, total) =>
    `Clear · ${shown.toLocaleString()} of ${total.toLocaleString()}`,
  searchPlaceholder: "Search by run or environment",
  selectedEnvironment: "Selected environment",
  delete: {
    action: "Delete",
    some: (count) => `Delete ${count.toLocaleString()}`,
    title: (name) => `Delete ${name}?`,
    body: "It leaves this page and its environment's Training runs. Its attempts and the credits they used are kept.",
    bodyMany:
      "They leave this page and their environments' Training runs. Their attempts and the credits they used are kept.",
    staying: (count) =>
      count === 1
        ? "The other selected run can't be deleted, so it stays."
        : `The other ${count.toLocaleString()} selected runs can't be deleted, so they stay.`,
    offPageRun: "It isn't on this page.",
    offPage: (count) =>
      count === 1
        ? "1 of them isn't on this page."
        : `${count.toLocaleString()} of them aren't on this page.`,
    done: (name) => `${name} deleted`,
    noneDone: "No runs were deleted",
    failed: (name) => `Couldn't delete ${name}`,
    noneRunning: "Your trainer is still sending these runs",
    noneAllowed: "None of these runs can be deleted",
    running: "Your trainer is still sending this run",
    testing: "This run's held-out test is still running",
    hosted: "Runs hosted with us can't be deleted",
    untagged: "Untagged attempts can't be deleted",
    viewer: "You don't have permission to delete runs.",
  },
};

// The design's shares, so folding a group never moves a column. Run and Trains on give way
// (maxWidth 0) down to a floor, then the table scrolls in its frame, as Training runs does.
const GIVES_WAY = { maxWidth: 0 };
export const RL_TRAINING_COLUMNS = [
  {
    label: RL_RUNS_COPY.columns.run,
    sortKey: "name",
    sx: { ...GIVES_WAY, minWidth: 180 },
  },
  { label: "Trains on", sx: { ...GIVES_WAY, width: "16%", minWidth: 160 } },
  {
    label: RL_RUNS_COPY.columns.started,
    sortKey: "started_at",
    sx: { width: "8%" },
  },
  {
    label: RL_RUNS_COPY.columns.attempts,
    sortKey: "attempts",
    sx: { ...NUM_SX, width: "9%" },
  },
  {
    label: RL_RUNS_COPY.columns.training,
    sortKey: "training_pass_rate",
    tip: RL_RUNS_COPY.columns.trainingTip,
    sx: { ...NUM_SX, width: "12%" },
  },
  {
    label: RL_RUNS_COPY.columns.heldOut,
    sortKey: "held_out",
    tip: RL_RUNS_COPY.columns.heldOutTip,
    sx: { width: "15%" },
  },
  // Its floor holds the Running badge, so the column keeps its width when runs fold away.
  {
    label: RL_RUNS_COPY.columns.status,
    sortKey: "status",
    sx: { width: "8%", minWidth: 100 },
  },
];

const NEWEST_FIRST = "-started_at";
const RUN_SORTS = RL_TRAINING_COLUMNS.filter((one) => one.sortKey).flatMap(
  ({ sortKey }) => [sortKey, `-${sortKey}`],
);
export const sortFromQuery = (params) => {
  const sort = params.get("sort");
  return RUN_SORTS.includes(sort) ? sort : NEWEST_FIRST;
};
export const orderingOf = (sort) => (sort === NEWEST_FIRST ? undefined : sort);
export const sortDirectionOf = (sort, sortKey) => {
  if (sort === sortKey) return "asc";
  return sort === `-${sortKey}` ? "desc" : false;
};
export const nextSort = (sort, sortKey) => {
  const direction = sortDirectionOf(sort, sortKey);
  const ascending = direction ? direction === "desc" : sortKey === "name";
  return ascending ? sortKey : `-${sortKey}`;
};

export const RL_FILTER_OPTIONS = {
  status: [
    { value: "running", label: "Running" },
    { value: "finished", label: "Done" },
    { value: "cancelled", label: "Cancelled" },
  ],
  trains: [API_TRAINS.agentHostedWithUs, API_TRAINS.ownTrainerLoop].map(
    (value) => ({ value, label: RL_RUNS_COPY.kinds[value] }),
  ),
  started: [
    { value: "today", label: "Today" },
    { value: "last7", label: "Last 7 days" },
    { value: "last30", label: "Last 30 days" },
    { value: "older", label: "Older" },
  ],
};
export const RL_SEARCH_MAX = 255;
export const EMPTY_RL_FILTERS = {
  search: "",
  environment: "",
  status: "",
  trains: "",
  started: "",
};
export const isFiltering = (filters) => Object.values(filters).some(Boolean);

export const filtersFromQuery = (params) =>
  Object.fromEntries(
    Object.keys(EMPTY_RL_FILTERS).map((name) => {
      const value = params.get(name) ?? "";
      const options = RL_FILTER_OPTIONS[name];
      const known = !options || options.some((one) => one.value === value);
      return [name, known ? value : ""];
    }),
  );

// Rows per page: workspace/runs/ counts a run, or an environment with none, as one row.
export const RL_TRAINING_PAGE_SIZE = 25;

export const trainingRunsPath = (envId) =>
  paths.dashboard.simulate.environments.workspaceTab(envId, "rl-training");

// An environment with no runs may not have the Training runs tab yet, so it opens setup.
export const groupPath = (envId, hasRuns) =>
  hasRuns
    ? trainingRunsPath(envId)
    : `${paths.dashboard.simulate.environments.workspaceTab(envId, "overview")}&${RL_SETUP_PARAM}=1`;

export const readyPath = (suiteId, query = {}) =>
  `${paths.dashboard.simulate.rlTraining}?${new URLSearchParams({ ready: suiteId, ...query })}`;

const trainingRunsPathOf = (group, query) =>
  group.isReady
    ? readyPath(group.suiteReleaseId, query)
    : `${trainingRunsPath(group.environmentId)}&${new URLSearchParams(query)}`;

export const runPath = (group, runId) =>
  trainingRunsPathOf(group, { [RL_RUN_PARAM]: runId });

export const comparePath = (group, runIds, lockId) =>
  trainingRunsPathOf(group, {
    [RL_COMPARE_PARAM]: runIds.join(","),
    ...(lockId && { [RL_COMPARE_LOCK_PARAM]: lockId }),
  });

export const navigationOf = (group) =>
  group.isReady
    ? { state: { environmentName: group.environmentName } }
    : undefined;

// An environment's active lock, or the lock a run trained on.
export const lockText = (lock) =>
  lock
    ? RL_TRAINING_COPY.locked(lock.label, lock.lockedAt)
    : RL_TRAINING_COPY.notLocked;
