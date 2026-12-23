/*
  Simulate › RL training: the list's search, filters, sort and groups, kept
  out of the .jsx so Fast Refresh keeps working.
*/
import { RL_WAYS } from "../../_mock/rlRuns";
import { RL_COMPARE_MAX, RL_RUNS_COPY } from "./rlCopy";

const DAY = 24 * 3600 * 1000;

/* Started, as the date filter reads it. */
export const STARTED_CHOICES = ["Today", "Last 7 days", "Last 30 days", "Older"];
export const startedBucketOf = (iso, now = Date.now()) => {
  const t = Date.parse(iso);
  const today = new Date(now);
  today.setHours(0, 0, 0, 0);
  if (t >= today.getTime()) return "Today";
  if (now - t <= 7 * DAY) return "Last 7 days";
  if (now - t <= 30 * DAY) return "Last 30 days";
  return "Older";
};
/* "Last 7 days" holds today's runs too, and "Last 30 days" both. */
const inStarted = (bucket, iso, now) => {
  const b = startedBucketOf(iso, now);
  if (bucket === "Today") return b === "Today";
  if (bucket === "Last 7 days") return b === "Today" || b === "Last 7 days";
  if (bucket === "Last 30 days") return b !== "Older";
  return b === "Older";
};

export const STATUS_CHOICES = ["Running", "Done", "Cancelled"];
export const TRAINS_CHOICES = Object.values(RL_WAYS);

export const EMPTY_FILTERS = {
  env: "all",
  status: "all",
  trains: "all",
  started: "all",
};

/** Rows that match the search and every filter. */
export const filterRuns = (rows, query, filters, now = Date.now()) => {
  const q = query.trim().toLowerCase();
  return rows.filter(
    (r) =>
      (!q ||
        `${r.run.name} ${r.env.name} ${RL_WAYS[r.run.way] || ""} ${r.run.status}`
          .toLowerCase()
          .includes(q)) &&
      (filters.env === "all" || r.env.id === filters.env) &&
      (filters.status === "all" || r.run.status === filters.status) &&
      (filters.trains === "all" || RL_WAYS[r.run.way] === filters.trains) &&
      (filters.started === "all" ||
        inStarted(filters.started, r.run.startedAt, now)),
  );
};

export const isFiltering = (query, filters) =>
  !!query.trim() || Object.values(filters).some((v) => v !== "all");

/* What a column sorts on; a run with no score sorts last either way. */
const SORT_VALUE = {
  name: (r) => r.run.name.toLowerCase(),
  started: (r) => Date.parse(r.run.startedAt),
  attempts: (r) => r.run.attemptCount,
  training: (r) => r.run.passRate,
  heldOut: (r) => r.test?.result?.rate ?? null,
  status: (r) => r.run.status,
};
export const sortRuns = (rows, sort) => {
  const get = SORT_VALUE[sort.by] || SORT_VALUE.started;
  const dir = sort.desc ? -1 : 1;
  return rows.slice().sort((a, b) => {
    const x = get(a);
    const y = get(b);
    if (x == null && y == null) return 0;
    if (x == null) return 1;
    if (y == null) return -1;
    return x < y ? -dir : x > y ? dir : 0;
  });
};

/**
 * Sorted rows under their environment, the way Epochs groups epochs: a
 * group comes where its first row would. [{ env, rows }].
 */
export const groupRuns = (rows) => {
  const groups = new Map();
  rows.forEach((r) => {
    if (!groups.has(r.env.id)) groups.set(r.env.id, { env: r.env, rows: [] });
    groups.get(r.env.id).rows.push(r);
  });
  return [...groups.values()];
};

/** A running run's progress, 0–100. */
export const progressOf = (run) =>
  run.plannedAttempts
    ? Math.min(99, Math.round((run.attemptCount / run.plannedAttempts) * 100))
    : null;

/**
 * Which picked runs can be compared: two of one environment and one way in
 * (models with models, agents with agents). Null when they can; else why not.
 */
export const compareReasonOf = (picked) => {
  if (picked.length < 2) return RL_RUNS_COPY.pick;
  if (picked.length > RL_COMPARE_MAX) return RL_RUNS_COPY.compareMax;
  const [a] = picked;
  if (picked.some((r) => r.env.id !== a.env.id))
    return "Pick runs of one environment";
  if (picked.some((r) => r.run.way !== a.run.way)) return RL_RUNS_COPY.otherKind;
  return null;
};
