/* Helpers for training runs' Compare. The shell (controls, saved views,
   verdict pill) is simulation Compare's; what fills it is training's. */
import { SAME_WITHIN_PTS, variantOfScenarioId } from "../../_mock/rlRuns";
import { newViewId } from "../../_mock/compareView";
import { pctText } from "./rlFormat";

/* The Display panel's lists for training rows. */
export const RL_COMPARE_COLUMNS = [
  { id: "delta", label: "Change vs baseline" },
  { id: "attempts", label: "Attempts scored" },
];
export const RL_COMPARE_SORTS = [
  { id: "movement", label: "Regressions first" },
  { id: "improvement", label: "Improvements first" },
  { id: "order", label: "Scenario order" },
];
export const RL_COMPARE_CHARTS = [
  { id: "showChart", label: "Pass rate over time" },
];

export const rlDefaultView = () => ({
  rowHeight: "medium",
  showChart: true,
  columns: { delta: true, attempts: false },
  sort: "movement",
});

/* Saved views and the default shape, kept in this browser. */
const VIEWS_KEY = "fagi.rlCompare.views";
const DEFAULT_KEY = "fagi.rlCompare.default";
const read = (key, fallback) => {
  try {
    const raw = window.localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
};
const write = (key, value) => {
  try {
    if (value == null) window.localStorage.removeItem(key);
    else window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* storage blocked: lasts this visit only */
  }
};
export const readRlViews = () => read(VIEWS_KEY, []);
export const writeRlViews = (views) => write(VIEWS_KEY, views);
export const readRlDefaultView = () => ({
  ...rlDefaultView(),
  ...(read(DEFAULT_KEY, null) || {}),
});
export const writeRlDefaultView = (view) => write(DEFAULT_KEY, view);
export const newRlViewId = newViewId;

/** Improved / Regressed / No meaningful change, from the overall pass-rate
    change and the same ±SAME_WITHIN_PTS band compareRuns() reads scenarios by. */
export const rlVerdictOf = (cmp) => {
  const d = cmp.delta;
  if (d == null)
    return { id: "none", label: "No verdict", note: "Nothing scored yet." };
  if (d >= SAME_WITHIN_PTS)
    return {
      id: "improved",
      label: "Improved",
      note: `Pass rate up ${SAME_WITHIN_PTS} pts or more.`,
    };
  if (d <= -SAME_WITHIN_PTS)
    return {
      id: "regressed",
      label: "Regressed",
      note: `Pass rate down ${SAME_WITHIN_PTS} pts or more.`,
    };
  return {
    id: "same",
    label: "No meaningful change",
    note: `Pass rate within ±${SAME_WITHIN_PTS} pts.`,
  };
};

/* A scenario's rank under "Regressions first" / "Improvements first". */
const RANK = {
  movement: { worse: 0, better: 1 },
  improvement: { better: 0, worse: 1 },
};
const rankOf = (sort, kind) => RANK[sort]?.[kind] ?? 2;

/**
 * The rows shown: search, then the ▲/▼ pick from a run's header, then order.
 * Each row's `kinds` says, per run, whether it did better or worse than the
 * baseline (±SAME_WITHIN_PTS); the sort reads the latest run's.
 */
export const rlCompareRowsOf = (rows, { query, only, sort, lastId }) => {
  const q = (query || "").trim().toLowerCase();
  const found = rows
    .filter(
      (r) =>
        !q ||
        `${r.title} ${variantOfScenarioId(r.id) || ""}`
          .toLowerCase()
          .includes(q),
    )
    .filter((r) => !only || r.kinds[only.runId] === only.kind);
  if (sort === "order") return found;
  /* Ties keep compareRuns()' order: the latest run's change, worst first. */
  return [...found].sort(
    (a, b) => rankOf(sort, a.kinds[lastId]) - rankOf(sort, b.kinds[lastId]),
  );
};

/** Better / worse against the baseline, from a change in points. */
export const kindOf = (delta) =>
  delta == null
    ? null
    : delta >= SAME_WITHIN_PTS
      ? "better"
      : delta <= -SAME_WITHIN_PTS
        ? "worse"
        : null;

/** What Export comparison downloads. */
export const rlComparePayload = ({ runs, cmp, verdict, rows }) => ({
  baseline: runs[0]?.id,
  verdict: {
    label: verdict.label,
    delta: cmp.delta,
    better: cmp.better,
    worse: cmp.worse,
    same: cmp.same,
  },
  runs: runs.map((r) => ({
    id: r.id,
    name: r.name,
    way: r.way,
    startedAt: r.startedAt,
    passRate: pctText(r.passRate),
    passed: r.passed,
    scored: r.scored,
  })),
  scenarios: rows.map((row) => ({
    id: row.id,
    scenario: row.title,
    variant: row.variant || null,
    runs: row.cells.map((c) => ({
      run: c.run.id,
      passed: c.s?.passed ?? null,
      scored: c.s?.scored ?? null,
      passRate: pctText(c.rate),
      changePts: c.delta,
    })),
  })),
});
