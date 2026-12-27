import { format } from "date-fns";
import { paths } from "src/routes/paths";
import {
  NUM_SX,
  RL_RUN_PARAM,
  RL_SETUP_PARAM,
  RL_RUNS_COPY,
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
};

// The design's shares, so folding a group never moves a column. Run and Trains on give way
// (maxWidth 0) down to a floor, then the table scrolls in its frame, as Training runs does.
const GIVES_WAY = { maxWidth: 0 };
export const RL_TRAINING_COLUMNS = [
  {
    label: RL_RUNS_COPY.columns.run,
    sx: { ...GIVES_WAY, width: "25%", minWidth: 180 },
  },
  { label: "Trains on", sx: { ...GIVES_WAY, width: "18%", minWidth: 160 } },
  { label: RL_RUNS_COPY.columns.started, sx: { width: "9%" } },
  { label: RL_RUNS_COPY.columns.attempts, sx: { ...NUM_SX, width: "10%" } },
  {
    label: RL_RUNS_COPY.columns.training,
    tip: RL_RUNS_COPY.columns.trainingTip,
    sx: { ...NUM_SX, width: "13%" },
  },
  {
    label: RL_RUNS_COPY.columns.heldOut,
    tip: RL_RUNS_COPY.columns.heldOutTip,
    sx: { width: "16%" },
  },
  // Its floor holds the Running badge, so the column keeps its width when runs fold away.
  { label: RL_RUNS_COPY.columns.status, sx: { width: "9%", minWidth: 100 } },
];

// Rows per page: workspace/runs/ counts a run, or an environment with none, as one row.
export const RL_TRAINING_PAGE_SIZE = 10;

export const trainingRunsPath = (envId) =>
  paths.dashboard.simulate.environments.workspaceTab(envId, "rl-training");

// An environment with no runs may not have the Training runs tab yet, so it opens setup.
export const groupPath = (envId, hasRuns) =>
  hasRuns
    ? trainingRunsPath(envId)
    : `${paths.dashboard.simulate.environments.workspaceTab(envId, "overview")}&${RL_SETUP_PARAM}=1`;

export const runPath = (envId, runId) =>
  `${trainingRunsPath(envId)}&${RL_RUN_PARAM}=${encodeURIComponent(runId)}`;

// An environment's active lock, or the lock a run trained on.
export const lockText = (lock) =>
  lock
    ? RL_TRAINING_COPY.locked(lock.label, lock.lockedAt)
    : RL_TRAINING_COPY.notLocked;
