// Matrix tab model (R2-SPEC §3.3.1, §3.3.2, §8.2). Pure: no React, no I/O.
//
// The R3 `shape=matrix` read returns cells, not statistics. Everything the
// Matrix shows is counted here over runStats.js, so a count on screen always
// equals the rows it filters to: column blocks (pass@1, pass^k, $ / row,
// p50 / row, ▲ ▼ vs the baseline), the Show sets, sorts, groups, the bottom
// rows, the Pareto points (with a seeded bootstrap CI) and its sentence.
import {
  disagreement,
  groupValueOf,
  pareto,
  passAt1,
  passHatK,
  rowPassRate,
} from "src/sections/common/Analysis/runStats";
import {
  fmtCost,
  fmtCount,
  fmtMs,
  fmtMultiple,
  fmtNumber,
  fmtPct,
  fmtPts,
  fmtScore,
  ptsBetween,
} from "src/sections/common/format/fmt";
import { evaluatorLabel } from "src/sections/common/format/evaluatorLabel";
import { choiceLabel } from "src/sections/common/Metrics/metricFormat";
import { withRecordedTarget } from "src/sections/common/RunSettings/targetLinks";
import { runSpokenName } from "src/sections/common/Runs/runLabel";
import { VOCAB } from "src/sections/common/vocab";
import { baselineRoleOf } from "./verdictScope";
import {
  pairTrials,
  ptsDelta,
  SUCCESS_NEEDS_PASS_FAIL,
} from "src/sections/common/Runs/runNumbers";
import { getRunStatus } from "src/sections/common/Runs/runStatus";

// ------------------------------------------------------------- formatting

/** `86.6%` (one decimal) or `—` (G0 fmt.js). */
export function pct1(rate) {
  return fmtPct(rate);
}

/** `93%` (whole percent) or `—`. */
export function pct0(rate) {
  return fmtPct(rate, { dp: 0 });
}

/**
 * `$0.004` · `$0.011` · `$0.21` (G0 fmt.js: two significant figures under
 * $1). IT-R5 G6 P3: under one cent a trailing zero is dropped (`$0.0040` →
 * `$0.004`), so the run header reads 2 significant digits, not a padded 4.
 */
export function fmtMoney(usd) {
  const text = fmtCost(usd);
  const n = Number(usd);
  if (!Number.isFinite(n) || n === 0 || Math.abs(n) >= 0.01) return text;
  return text.replace(/(\.\d*?[1-9])0+$/, "$1");
}

/** `412 ms` · `6.1 s` · `12 s` · `74 s` · `12 m 05 s` (G0 fmt.js). */
export function fmtDuration(ms) {
  return fmtMs(ms);
}

/** `48/90` with en-US thousands. */
const frac = (a, b) => `${fmtNumber(Number(a))}/${fmtNumber(Number(b))}`;

/** `53.3% (48/90)` or `—` when nothing was scored. */
export function rateText(r) {
  if (!r || !r.n) return "—";
  return `${pct1(r.rate)} (${frac(r.pass, r.n)})`;
}

// ------------------------------------------------------------------ trials

const isPass = (t) => t === 1 || t === true;
const isScored = (t) =>
  t === 1 || t === 0 || t === true || t === false || t === "error";
const ran = (cell, i) =>
  isScored(cell?.trials?.[i]) ||
  cell?.trace_summary?.[i]?.status === "completed";

/** Trial dot kind: pass · fail · error · infra · pending. */
export function trialKind(t) {
  if (isPass(t)) return "pass";
  if (t === "error") return "error";
  if (t === "infra") return "infra";
  if (t === 0 || t === false) return "fail";
  return "pending";
}

// R3 trace_summary statuses of a try (results_grid.trial_record).
const PENDING_STATUS = new Set(["queued", "running", "none"]);
const SKIPPED_STATUS = new Set(["stopped", "not_reached"]);

/**
 * Dot kind of try `i` of a cell. A try with an outcome is its trialKind. One
 * without is `pending` while it has not run (the R3 matrixPending rule),
 * `skipped` when it was stopped or never reached, and `done` when it ran but
 * its evals give no pass / fail (a score with no pass rule, or no eval).
 */
export function cellTrialKind(cell, i) {
  const t = cell?.trials?.[i];
  if (t !== null && t !== undefined) return trialKind(t);
  const status = cell?.trace_summary?.[i]?.status;
  if (PENDING_STATUS.has(status)) return "pending";
  if (status == null && cell?.trace_ids?.[i] == null) return "pending";
  if (SKIPPED_STATUS.has(status)) return "skipped";
  return "done";
}

/**
 * Tries of `runIds` over every row: `{done, total}`. A try is done once it
 * ran (with or without a pass / fail); a stopped or never-reached try is not
 * counted, so a finished run never reads as still to run.
 */
export function matrixTries(matrix, runIds) {
  let done = 0;
  let total = 0;
  (matrix?.rows ?? []).forEach((row) =>
    (runIds ?? []).forEach((id) => {
      const cell = row.cells?.[id];
      (cell?.trials ?? []).forEach((_, i) => {
        const kind = cellTrialKind(cell, i);
        if (kind === "skipped") return;
        total += 1;
        if (kind !== "pending") done += 1;
      });
    }),
  );
  return { done, total };
}

/**
 * The Matrix status line: `Running · 3 of 8 tries` while tries are still to
 * run, `Completed · 8 of 8 tries` once every run in view completed, else
 * null. `statuses` are the runs' statuses (R3 `columns[id].status`).
 * @returns {{running: boolean, text: string}|null}
 */
export function matrixStatusText({ running, done, total, statuses } = {}) {
  if (!total) return null;
  const tries = `${fmtNumber(done)} of ${fmtCount(total, "try", "tries")}`;
  if (running && done < total)
    return { running: true, text: `Running · ${tries}` };
  const list = statuses ?? [];
  const completed =
    list.length > 0 &&
    list.every((s) => String(s ?? "").toLowerCase() === "completed");
  return !running && completed
    ? { running: false, text: `Completed · ${tries}` }
    : null;
}

/** `{metric key: eval name}` from the matrix read's `summary.metrics`. */
export function metricNamesOf(matrix) {
  return Object.fromEntries(
    (matrix?.summary?.metrics ?? [])
      .filter((d) => d?.key && d?.name)
      .map((d) => [d.key, d.name]),
  );
}

/** `{metric key: metric def}` from the matrix read's `summary.metrics`. */
export function metricDefsOf(matrix) {
  return Object.fromEntries(
    (matrix?.summary?.metrics ?? [])
      .filter((d) => d?.key)
      .map((d) => [d.key, d]),
  );
}

const bareEvalId = (key) => String(key).replace(/^eval:/, "");
// An evaluator nothing names: its id is never shown.
const BARE_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-/i;

// Trial payloads can name a shared key, the evaluator name, or a run-local
// metric ID. Resolve them to the definition before falling back to words.
export function evaluatorDefinition(key, defs) {
  const id = bareEvalId(key);
  return (
    defs?.[key] ??
    defs?.[id] ??
    defs?.[`eval:${id}`] ??
    Object.values(defs ?? {}).find((d) =>
      [
        d?.id,
        d?.eval_id,
        d?.name,
        ...Object.values(d?.local_metric_ids ?? {}),
      ].some((alias) => alias != null && bareEvalId(alias) === id),
    )
  );
}

export function matrixEvaluatorName(key, names, defs) {
  const id = bareEvalId(key);
  return (
    evaluatorLabel(evaluatorDefinition(key, defs)) ||
    names?.[key] ||
    names?.[id] ||
    names?.[`eval:${id}`] ||
    evaluatorLabel(id)
  );
}

const scoreValueText = (v) =>
  Number.isInteger(v) ? fmtNumber(v) : fmtScore(v);

/**
 * The row's assessed scores of a cell (R3 matrix `scores`, the grid cell's
 * per-row mean): `[{key, name, value, text}]`. An eval without a known name
 * reads `Score`, never its id; a choice eval's score reads its label
 * (`Pass`) when its scored tries name one (`defs` = metricDefsOf).
 */
export function cellScoreList(cell, names = {}, defs = {}) {
  return Object.entries(cell?.scores ?? {})
    .map(([key, s]) => ({
      key,
      status: s?.status,
      tries: s?.n,
      value: typeof s?.value === "boolean" ? Number(s.value) : s?.value,
    }))
    .filter(
      ({ status, value }) =>
        status === "assessed" &&
        typeof value === "number" &&
        Number.isFinite(value),
    )
    .map(({ key, value, tries }) => ({
      key,
      name: names?.[key] ?? "Score",
      value,
      text: choiceLabel(defs?.[key], value, { tries }) ?? scoreValueText(value),
    }));
}

/**
 * The score text a score-only Matrix cell shows, or null: its first score,
 * exactly as MatrixCell renders it (`cellScoreList(...)[0].text`). Other
 * evals appear only in the cell's hover card, so they do not decide whether
 * the table shows the runs differing.
 */
export function cellShownScore(cell, names = {}, defs = {}) {
  return cellScoreList(cell, names, defs)[0]?.text ?? null;
}

/**
 * What a cell with no pass / fail says: its scores (`output-check 1`), or
 * `No pass/fail result` once a try ran; null when a try has a pass / fail or
 * none has run yet.
 */
export function unscoredResultText(cell, names = {}, defs = {}) {
  if (cellNumbers(cell).scored) return null;
  const scores = cellScoreList(cell, names, defs);
  if (scores.length)
    return scores.map((s) => `${s.name} ${s.text}`).join(" · ");
  const finished = (cell?.trials ?? []).some(
    (_, i) => cellTrialKind(cell, i) === "done",
  );
  return finished ? "No pass/fail result" : null;
}

/** `2 of 2 trials errored` / `1 of 1 trial errored`, or null with none. */
export function erroredText(cell) {
  const trials = cell?.trials ?? [];
  const errors = trials.filter((t) => t === "error").length;
  if (!errors) return null;
  return `${fmtNumber(errors)} of ${fmtNumber(trials.length)} ${trials.length === 1 ? "trial" : "trials"} errored`;
}

/** The pass rate a cell is tinted by: none when its run has nothing to count. */
export const cellTintRate = (cell, noPassFail) =>
  noPassFail ? null : cellNumbers(cell).rate;

const median = (xs) => {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b);
  const m = Math.floor(s.length / 2);
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
};
const mean = (xs) =>
  xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null;

/** Attempt-level numbers of one cell (attempts that ran). */
export function cellNumbers(cell) {
  const trials = cell?.trials ?? [];
  const cost = [];
  const wall = [];
  let pass = 0;
  let scored = 0;
  trials.forEach((t, i) => {
    if (isScored(t)) {
      scored += 1;
      if (isPass(t)) pass += 1;
    }
    if (!ran(cell, i)) return;
    const c = cell?.cost_usd?.[i];
    const w = cell?.wall_ms?.[i];
    if (Number.isFinite(c)) cost.push(c);
    if (Number.isFinite(w)) wall.push(w);
  });
  return {
    pass,
    scored,
    total: trials.length,
    rate: scored ? pass / scored : null,
    cost: mean(cost),
    costSum: cost.reduce((a, b) => a + b, 0),
    wall: mean(wall),
    allPass: scored > 0 && pass === scored && scored === trials.length,
    noPass: scored > 0 && pass === 0,
  };
}

/** The first failed eval of a cell (`order_found`), or null. */
export function firstFailedEval(cell) {
  const list = cell?.failed_evals ?? [];
  for (let i = 0; i < list.length; i += 1) {
    const evals = Array.isArray(list[i]) ? list[i] : list[i] ? [list[i]] : [];
    if (evals.length) return evals[0];
  }
  return null;
}

// ---------------------------------------------------------------- columns

/**
 * Column block of one run.
 * @param {object} matrix  R3 shape=matrix
 * @param {string} runId
 * @param {string|null} baselineId
 * @returns {{runId, k, passAt1, passHatK, passAt1Text, passHatKText,
 *   noPassFail, passAt1Tip, costPerRow, p50, costText, p50Text, better,
 *   worse, infra, errors, infraText, errorText, attempts}}
 */
export function columnStats(matrix, runId, baselineId) {
  const rows = matrix?.rows ?? [];
  const col = matrix?.columns?.[runId] ?? {};
  const cells = rows.map((r) => r.cells?.[runId]).filter(Boolean);
  const k = Math.max(
    1,
    Number(col.trials) ||
      Math.max(0, ...cells.map((c) => (c.trials ?? []).length)) ||
      1,
  );
  // A run with no evaluation that gives a Pass/fail result has nothing to
  // count: no pass@1 or pass^k figure (runRate's rule), and none of its rows
  // is better or worse.
  const noPassFail = col.pass_fail_evals === 0;
  const p1 = noPassFail ? { pass: 0, n: 0, rate: null } : passAt1(cells);
  const pk = k > 1 && !noPassFail ? passHatK(cells, k) : null;
  const baseCounts = matrix?.columns?.[baselineId]?.pass_fail_evals !== 0;
  const cost = [];
  const wall = [];
  let infra = 0;
  let errors = 0;
  cells.forEach((c) =>
    (c.trials ?? []).forEach((t, i) => {
      if (t === "infra") infra += 1;
      if (t === "error") errors += 1;
      if (!ran(c, i)) return;
      if (Number.isFinite(c.cost_usd?.[i])) cost.push(c.cost_usd[i]);
      if (Number.isFinite(c.wall_ms?.[i])) wall.push(c.wall_ms[i]);
    }),
  );
  let better = 0;
  let worse = 0;
  const betterRows = [];
  const worseRows = [];
  const triesOf = pairTrials(matrix, baselineId, runId);
  if (baselineId && baselineId !== runId && !noPassFail && baseCounts)
    rows.forEach((r) => {
      const a = r.cells?.[baselineId];
      const b = r.cells?.[runId];
      if (!a || !b) return;
      const tries = triesOf(a, b);
      const ra = rowPassRate(tries.base);
      const rb = rowPassRate(tries.cand);
      if (ra == null || rb == null) return;
      if (rb > ra) {
        better += 1;
        betterRows.push(r.row_id);
      } else if (rb < ra) {
        worse += 1;
        worseRows.push(r.row_id);
      }
    });
  const costPerRow = mean(cost);
  const p50 = median(wall);
  return {
    runId,
    k,
    label: col.label ?? null,
    name: col.name ?? null,
    passAt1: p1,
    passHatK: pk,
    passAt1Text: rateText(p1),
    passHatKText: pk ? rateText(pk) : "—",
    noPassFail,
    // What the header's `—` says on hover for a run with nothing to count.
    passAt1Tip: noPassFail ? SUCCESS_NEEDS_PASS_FAIL : null,
    costPerRow,
    p50,
    costText: fmtMoney(costPerRow),
    p50Text: fmtDuration(p50),
    better,
    worse,
    betterRows,
    worseRows,
    infra,
    errors,
    infraText: infra
      ? `${fmtNumber(infra)} didn't run (setup) · not counted`
      : null,
    // The errors count as fails only where a figure is shown and they are
    // in it; with no figure the note keeps the count alone.
    errorText: !errors
      ? null
      : p1.n > 0
        ? `${fmtNumber(errors)} ${errors === 1 ? "error · counted as a fail" : "errors · counted as fails"}`
        : `${fmtNumber(errors)} ${errors === 1 ? "error" : "errors"}`,
    attempts: cells.reduce((s, c) => s + (c.trials ?? []).length, 0),
  };
}

// ------------------------------------------------------------- show / sort

// R3 F3 chip names (vocab.js); `term` = the glossary entry of the tooltip.
export const SHOW_OPTIONS = Object.freeze([
  { value: "all", label: VOCAB.CHIP_ALL, tooltip: "Every task in view." },
  {
    // IT-R2 G2 P3: never a bare `Differ` next to the verdict's `8 better` (a
    // pass/fail task can get better without flipping); `Results differ`
    // covers both pass/fail verdicts and score-only tasks.
    value: "disagree",
    label: "Results differ",
    term: "pairDiffers",
    rail: "differ",
    tooltip:
      "Results differ: for pass/fail tasks, at least one run passes every try and at least one fails every try (not the same as better / worse, which also counts 1 of 3 to 3 of 3). For score-only tasks, the runs' shown scores differ.",
  },
  {
    value: "flaky",
    label: VOCAB.CHIP_FLAKY,
    term: "flaky",
    rail: "flaky",
    tooltip: "Flaky: passes some tries and fails others (in at least one run).",
  },
  {
    value: "nobody",
    label: VOCAB.CHIP_NO_RUN_RELIABLE,
    term: "reliable",
    tooltip:
      "No run reliable: every run is flaky or failing on these rows. Check the task and its checks before blaming the runs.",
  },
  {
    value: "everyone",
    label: VOCAB.CHIP_ALL_RELIABLE,
    term: "reliable",
    tooltip: "All reliable: every run passes every try of this task.",
  },
]);

export const SORT_OPTIONS = Object.freeze([
  { value: "disagreement", label: "Most disagreement" },
  { value: "row", label: "Row #" },
  { value: "baseline", label: "Baseline worst first" },
  { value: "flaky", label: "Most flaky" },
  { value: "expensive", label: "Most expensive" },
  { value: "gap", label: "Biggest gap vs baseline" },
]);

export const GROUP_OPTIONS = Object.freeze([
  { value: "none", label: "None" },
  { value: "category", label: "Category" },
  { value: "difficulty", label: "Difficulty" },
  { value: "split", label: "Split" },
  { value: "source", label: "Source" },
  { value: "failed_eval", label: "Failed eval" },
]);

/** `disagreement` (default) · `row` · … · `run:<id>`; unknown → default. */
export function normalizeSort(sort, runIds = []) {
  if (!sort) return "disagreement";
  if (SORT_OPTIONS.some((o) => o.value === sort)) return sort;
  const m = /^run:(.+)$/.exec(sort);
  if (m && runIds.includes(m[1])) return sort;
  return "disagreement";
}

/** The matrix restricted to `runIds` (cells of other runs dropped). */
export function restrictMatrix(matrix, runIds) {
  const keep = new Set(runIds ?? []);
  return {
    ...matrix,
    rows: (matrix?.rows ?? []).map((r) => ({
      ...r,
      cells: Object.fromEntries(
        Object.entries(r.cells ?? {}).filter(([id]) => keep.has(id)),
      ),
    })),
    columns: Object.fromEntries(
      Object.entries(matrix?.columns ?? {}).filter(([id]) => keep.has(id)),
    ),
  };
}

const rateOf = (row, runId) => {
  const c = row.cells?.[runId];
  return c ? rowPassRate(c.trials ?? []) : null;
};

function sortRows(rows, sort, { baselineId, sets, runIds }) {
  const byN = (a, b) => a.n - b.n;
  const list = [...rows];
  if (sort === "row") return list.sort(byN);
  if (sort === "disagreement") {
    const pos = new Map(sets.order.map((id, i) => [id, i]));
    return list.sort(
      (a, b) =>
        (pos.get(a.row_id) ?? 1e9) - (pos.get(b.row_id) ?? 1e9) || byN(a, b),
    );
  }
  const asc = (fn) =>
    list.sort((a, b) => {
      const x = fn(a);
      const y = fn(b);
      if (x == null && y == null) return byN(a, b);
      if (x == null) return 1;
      if (y == null) return -1;
      return x - y || byN(a, b);
    });
  const desc = (fn) => asc((r) => (fn(r) == null ? null : -fn(r)));
  if (sort === "baseline") return asc((r) => rateOf(r, baselineId));
  if (sort.startsWith("run:")) return asc((r) => rateOf(r, sort.slice(4)));
  if (sort === "flaky")
    return desc(
      (r) =>
        runIds.filter((id) => {
          const n = cellNumbers(r.cells?.[id]);
          return n.scored > 0 && n.pass > 0 && n.pass < n.scored;
        }).length,
    );
  if (sort === "expensive")
    return desc((r) => {
      const xs = runIds
        .map((id) => cellNumbers(r.cells?.[id]).cost)
        .filter(Number.isFinite);
      return xs.length ? mean(xs) : null;
    });
  if (sort === "gap")
    return desc((r) => {
      const base = rateOf(r, baselineId);
      if (base == null) return null;
      const gaps = runIds
        .filter((id) => id !== baselineId)
        .map((id) => rateOf(r, id))
        .filter((x) => x != null)
        .map((x) => Math.abs(x - base));
      return gaps.length ? Math.max(...gaps) : null;
    });
  return list.sort(byN);
}

// ------------------------------------------------------------------ groups

const NONE_LABEL = {
  category: "No category",
  difficulty: "No difficulty",
  split: "No split",
  source: "No source",
  failed_eval: "No failed eval",
};

/**
 * Group value of a matrix row (`failed_eval` = its most frequent failed eval).
 * `evalName` names a failed eval, so the runs' own ids of one eval count as one.
 */
export function rowGroupValue(row, group, runIds, evalName = (key) => key) {
  if (!group || group === "none") return null;
  if (group === "failed_eval") {
    const counts = new Map();
    runIds.forEach((id) =>
      (row.cells?.[id]?.failed_evals ?? []).forEach((evals) =>
        (Array.isArray(evals) ? evals.slice(0, 1) : [evals])
          .filter(Boolean)
          .map(evalName)
          .forEach((e) => counts.set(e, (counts.get(e) ?? 0) + 1)),
      ),
    );
    if (!counts.size) return NONE_LABEL.failed_eval;
    return [...counts.entries()].sort(
      (a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])),
    )[0][0];
  }
  const v = groupValueOf(row, group);
  return v === "—" ? NONE_LABEL[group] ?? "—" : v;
}

/**
 * Per-run pass@1 of a set of rows (`{rate, pass, n, lowSample}`). A run with
 * nothing to count (its column's `pass_fail_evals` is 0) has no figure here
 * either, as its header (columnStats): `noPassFail` and the `tip` its `—`
 * shows on hover.
 */
function groupRates(rows, runIds, columns) {
  return Object.fromEntries(
    runIds.map((id) => {
      if (columns?.[id]?.pass_fail_evals === 0)
        return [
          id,
          {
            pass: 0,
            n: 0,
            rate: null,
            lowSample: false,
            noPassFail: true,
            tip: SUCCESS_NEEDS_PASS_FAIL,
          },
        ];
      const r = passAt1(rows.map((row) => row.cells?.[id]).filter(Boolean));
      return [id, { ...r, lowSample: r.n < 10 }];
    }),
  );
}

/** Rows where some run passes every trial (HAL's saturation row). */
function anySolved(rows, runIds) {
  return rows.filter((r) =>
    runIds.some((id) => cellNumbers(r.cells?.[id]).allPass),
  ).length;
}

/**
 * Whether a score-only row's shown scores differ across the runs in view.
 * Rows with any counted pass/fail verdict keep the pass/fail rule instead.
 */
function rowScoresDiffer(row, runIds, uncounted, metricNames, metricDefs) {
  // Any scored try (pass, fail or error) is what the cell shows as `N/M`,
  // so such a row keeps the pass/fail rule.
  const hasPassFail = runIds.some(
    (id) => !uncounted.has(id) && cellNumbers(row.cells?.[id]).scored > 0,
  );
  if (hasPassFail) return false;
  const shown = new Set();
  runIds.forEach((id) => {
    const score = cellShownScore(row.cells?.[id], metricNames, metricDefs);
    if (score != null) shown.add(score);
  });
  return shown.size > 1;
}

// ----------------------------------------------------------- the model

/**
 * Everything the Matrix renders.
 * @param {object} matrix  R3 shape=matrix
 * @param {{runIds: string[], baselineId?: string|null, group?: string,
 *   sort?: string, show?: string, hidden?: string[]}} opts
 */
export function buildMatrixModel(matrix, opts = {}) {
  const hidden = new Set(opts.hidden ?? []);
  const runIds = (opts.runIds ?? []).filter(
    (id) => matrix?.columns?.[id] && !hidden.has(id),
  );
  const baselineId =
    opts.baselineId && runIds.includes(opts.baselineId)
      ? opts.baselineId
      : null;
  const m = restrictMatrix(matrix, runIds);
  const rows = (m.rows ?? []).map((r) => ({
    ...r,
    label: r.label ?? `Row ${r.n}`,
  }));
  const metricNames = metricNamesOf(matrix);
  const metricDefs = metricDefsOf(matrix);
  // A run with nothing to count takes part in no pass/fail Show set (its
  // cells are left out, as a cell with no pass / fail is); `all` keeps every
  // row, and score-only rows still compare their shown cell scores below.
  const uncounted = new Set(
    runIds.filter((id) => m.columns?.[id]?.pass_fail_evals === 0),
  );
  const baseSets = disagreement({
    rows: uncounted.size
      ? rows.map((r) => ({
          ...r,
          cells: Object.fromEntries(
            Object.entries(r.cells ?? {}).filter(([id]) => !uncounted.has(id)),
          ),
        }))
      : rows,
  });
  const passFailDisagree = new Set(baseSets.disagree);
  const scoreDisagree = new Set(
    rows
      .filter((r) =>
        rowScoresDiffer(r, runIds, uncounted, metricNames, metricDefs),
      )
      .map((r) => r.row_id),
  );
  const sets = scoreDisagree.size
    ? {
        ...baseSets,
        disagree: rows
          .filter(
            (r) => passFailDisagree.has(r.row_id) || scoreDisagree.has(r.row_id),
          )
          .map((r) => r.row_id),
      }
    : baseSets;
  const showCounts = {
    all: sets.all.length,
    disagree: sets.disagree.length,
    flaky: sets.flaky.length,
    nobody: sets.nobody.length,
    everyone: sets.everyone.length,
  };
  const show = SHOW_OPTIONS.some((o) => o.value === opts.show)
    ? opts.show
    : "all";
  const sort = normalizeSort(opts.sort, runIds);
  const group = opts.group && opts.group !== "none" ? opts.group : "none";
  const shownIds = new Set(sets[show] ?? sets.all);
  const extraFilter = opts.rowIds ? new Set(opts.rowIds) : null;
  const visible0 = sortRows(
    rows.filter(
      (r) =>
        shownIds.has(r.row_id) && (!extraFilter || extraFilter.has(r.row_id)),
    ),
    sort,
    { baselineId, sets, runIds },
  );
  // IT-R4 G6 P6: on `Results differ` the tasks where the page candidate
  // got worse than the baseline come first (then the default order), and
  // so do their groups.
  const candId =
    opts.candidateId &&
    opts.candidateId !== baselineId &&
    runIds.includes(opts.candidateId)
      ? opts.candidateId
      : null;
  const triesOf = pairTrials(matrix, baselineId, candId);
  const candWorse = (r) => {
    if (!candId || !baselineId) return false;
    const tries = triesOf(r.cells?.[baselineId], r.cells?.[candId]);
    const c = rowPassRate(tries.cand);
    const b = rowPassRate(tries.base);
    return c != null && b != null && c < b - 1e-9;
  };
  const ordered =
    show === "disagree" && candId && sort === "disagreement"
      ? [
          ...visible0.filter(candWorse),
          ...visible0.filter((r) => !candWorse(r)),
        ]
      : visible0;
  const visible = ordered.map((r) => {
    const solved = runIds.filter((id) => cellNumbers(r.cells?.[id]).allPass);
    const present = runIds.filter((id) => r.cells?.[id]);
    // A run with nothing to count is not in `of N`; its errored cells are
    // named beside it (`Solved by 1 of 1 · 1 errored`, `Solved by — · 2
    // errored`).
    const counted = present.filter((id) => !uncounted.has(id));
    const errored = present.filter(
      (id) => uncounted.has(id) && erroredText(r.cells[id]),
    ).length;
    const solvedText = !uncounted.size
      ? `Solved by ${solved.length} of ${present.length}`
      : `Solved by ${counted.length ? `${solved.length} of ${counted.length}` : "—"}${errored ? ` · ${errored} errored` : ""}`;
    return {
      ...r,
      solvedBy: solved.length,
      runsWithRow: present.length,
      solvedText,
    };
  });

  let groups = null;
  if (group !== "none") {
    const map = new Map();
    const evalName = (key) => {
      const name = matrixEvaluatorName(key, metricNames, metricDefs);
      return BARE_ID.test(name) ? "A check" : name;
    };
    const groupOf = (r) => rowGroupValue(r, group, runIds, evalName);
    // Group order: first appearance in row-number order (stable across sorts).
    [...rows]
      .sort((a, b) => a.n - b.n)
      .forEach((r) => {
        const key = groupOf(r);
        if (!map.has(key)) map.set(key, { key, all: [], rows: [] });
        map.get(key).all.push(r);
      });
    visible.forEach((r) => map.get(groupOf(r))?.rows.push(r));
    const worseIn = (g) => g.rows.filter(candWorse).length;
    groups = [...map.values()]
      .filter((g) => g.rows.length)
      .sort((a, b) =>
        show === "disagree" && candId ? worseIn(b) - worseIn(a) : 0,
      )
      .map((g) => ({
        key: g.key,
        rows: g.rows,
        count: g.rows.length,
        rates: groupRates(g.rows, runIds, m.columns),
        anySolved: anySolved(g.rows, runIds),
        header: [
          g.key,
          `${g.rows.length} ${g.rows.length === 1 ? "row" : "rows"}`,
          ...runIds.map((id) =>
            pct0(groupRates(g.rows, [id], m.columns)[id].rate),
          ),
        ].join(" · "),
      }));
  }

  const columns = runIds.map((id) => columnStats(m, id, baselineId));
  const byLabel = (ids) =>
    rows
      .filter((r) => ids.includes(r.row_id))
      .sort((a, b) => a.n - b.n)
      .map((r) => r.label);
  // Closest to solved first (more runs with at least one pass): T19, T10.
  const orderedLabels = (ids) => {
    const someRuns = (r) =>
      runIds.filter((id) => cellNumbers(r.cells?.[id]).pass > 0).length;
    return rows
      .filter((r) => ids.includes(r.row_id))
      .sort((a, b) => someRuns(b) - someRuns(a) || a.n - b.n)
      .map((r) => ({ id: r.row_id, label: r.label }));
  };

  return {
    runIds,
    baselineId,
    show,
    sort,
    group,
    rows: visible,
    allRows: rows,
    groups,
    sets,
    showCounts,
    columns,
    columnsById: Object.fromEntries(columns.map((c) => [c.runId, c])),
    trials: Math.max(1, ...columns.map((c) => c.k)),
    anySolved: anySolved(visible, runIds),
    nobody: orderedLabels(sets.nobody),
    everyone: byLabel(sets.everyone).map((label) => ({
      label,
      id: rows.find((r) => r.label === label)?.row_id,
    })),
    headerText: matrixHeaderText(rows.length, runIds.length, columns),
    // a cell with no pass / fail names its scores by eval.
    metricNames,
    // A choice eval's score reads its label in those cells.
    metricDefs,
  };
}

/** `30 rows · 5 runs · 3 trials each` (or `1–3 trials`). */
export function matrixHeaderText(rowCount, runCount, columns) {
  const ks = [...new Set((columns ?? []).map((c) => c.k))];
  const trials =
    ks.length <= 1
      ? `${ks[0] ?? 1} ${ks[0] === 1 ? "trial" : "trials"} each`
      : `${Math.min(...ks)}–${Math.max(...ks)} trials`;
  return `${fmtCount(rowCount, "row")} · ${fmtCount(runCount, "run")} · ${trials}`;
}

/** Background tint alpha for a pass rate (0 → red, 1 → green), or null. */
export function tintFor(rate) {
  if (!Number.isFinite(rate)) return null;
  return { tone: rate >= 0.5 ? "pass" : "fail", rate };
}

// ---------------------------------------------------------- auto pair

/**
 * The run a cell's trajectory is compared with (§3.3.5 default `vs`):
 * the baseline if it passed this row, else the cheapest run that passed all
 * trials, else the run's parent (previous iteration), else the baseline.
 */
export function autoPair(row, runId, { baselineId, runIds, parentOf } = {}) {
  const others = (runIds ?? []).filter((id) => id !== runId);
  if (!others.length) return null;
  const n = (id) => cellNumbers(row?.cells?.[id]);
  if (baselineId && baselineId !== runId && n(baselineId).allPass)
    return baselineId;
  const solved = others
    .filter((id) => n(id).allPass)
    .sort((a, b) => (n(a).cost ?? Infinity) - (n(b).cost ?? Infinity));
  if (solved.length) return solved[0];
  const parent = parentOf?.(runId);
  if (parent && others.includes(parent)) return parent;
  return baselineId && baselineId !== runId ? baselineId : others[0];
}

// ------------------------------------------------------------- bootstrap

/** mulberry32: a small seeded PRNG (deterministic CI bars). */
export function seededRandom(seed = 1) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const hashSeed = (s) =>
  String(s ?? "")
    .split("")
    .reduce((h, ch) => (Math.imul(h, 31) + ch.charCodeAt(0)) >>> 0, 7);

/**
 * 95% CI on pass@1 by a row-level bootstrap (resample rows with
 * replacement, pass@1 = passes / scored attempts), seeded by the run id.
 * @returns {{low: number, high: number}|null}
 */
export function bootstrapCi(cells, { resamples = 2000, seed = 1 } = {}) {
  const per = (cells ?? [])
    .map((c) => cellNumbers(c))
    .filter((x) => x.scored > 0);
  if (!per.length) return null;
  const rand = seededRandom(seed);
  const stats = new Array(resamples);
  for (let s = 0; s < resamples; s += 1) {
    let pass = 0;
    let n = 0;
    for (let i = 0; i < per.length; i += 1) {
      const pick = per[Math.floor(rand() * per.length)];
      pass += pick.pass;
      n += pick.scored;
    }
    stats[s] = n ? pass / n : 0;
  }
  stats.sort((a, b) => a - b);
  const at = (q) => stats[Math.min(resamples - 1, Math.floor(q * resamples))];
  return { low: at(0.025), high: at(0.975) };
}

// ----------------------------------------------------------------- pareto

/** `Claude Code` · `LangGraph support agent` · `Support Agent v3` · `v3.1`. */
export function agentShortName(run) {
  const r = withRecordedTarget(run);
  const c = r?.config ?? {};
  const t = r?.target ?? {};
  if (c.harness?.name) return c.harness.name;
  if (c.code) {
    // IT-R3 finalize + L7b absent-sweep: a code run is named by its run name
    // (`LangGraph support agent`, `CrewAI support crew`, as the column and the
    // Summary do), so a verdict reads `#2C LangGraph support agent …`, never
    // the kind (`your … agent`). Only an unnamed run falls back to the kind.
    if (r?.name) return runSpokenName(r);
    const fw = String(c.code.framework ?? "").split(" ")[0];
    return fw ? `your ${fw} agent` : "your code";
  }
  const agentName = c.agent?.name ?? t.graph_name;
  if (agentName)
    return [
      agentName,
      String(c.agent?.version ?? t.version_name ?? "").replace(
        /\s*\(.*\)$/,
        "",
      ),
    ]
      .filter(Boolean)
      .join(" ");
  const promptName = c.prompt?.name ?? t.prompt_name;
  if (promptName)
    return [promptName, c.prompt?.version ?? t.prompt_version_name]
      .filter(Boolean)
      .join(" ");
  return r?.name ?? r?.label ?? "this run";
}

/** The agent version name of an iteration (`v3.1`), else its short name. */
const versionName = (run) => {
  const v = run?.config?.agent?.version;
  return v ? String(v).replace(/\s*\(.*\)$/, "") : agentShortName(run);
};

const ratioText = (x) => fmtMultiple(x);

/**
 * Pareto points, frontier, CI bars and the sentence.
 * @param {object} matrix  R3 shape=matrix
 * @param {{runIds: string[], runsById?: object, x?: "cost"|"time",
 *   y?: "pass_at_1"|"pass_hat_k", seed?: number}} opts
 */
export function paretoModel(matrix, opts = {}) {
  const runIds = (opts.runIds ?? []).filter((id) => matrix?.columns?.[id]);
  const x = opts.x === "time" ? "time" : "cost";
  const y = opts.y === "pass_hat_k" ? "pass_hat_k" : "pass_at_1";
  const runsById = opts.runsById ?? {};
  const m = restrictMatrix(matrix, runIds);
  const pts = runIds.map((id) => {
    const col = columnStats(m, id, null);
    const cells = (m.rows ?? []).map((r) => r.cells?.[id]).filter(Boolean);
    const q = y === "pass_hat_k" ? col.passHatK ?? col.passAt1 : col.passAt1;
    return {
      id,
      label: col.label ?? runsById[id]?.label ?? id,
      cost:
        x === "cost" ? col.costPerRow : col.p50 != null ? col.p50 / 1000 : null,
      costPerRow: col.costPerRow,
      p50: col.p50,
      quality: q?.rate ?? null,
      // Rounded to the displayed one decimal: the sentence subtracts these.
      shown: Number.isFinite(q?.rate) ? Math.round(q.rate * 1000) / 10 : null,
      pass: q?.pass ?? 0,
      n: q?.n ?? 0,
      ci:
        y === "pass_at_1"
          ? bootstrapCi(cells, {
              seed: (opts.seed ?? 20261015) ^ hashSeed(id),
            })
          : null,
      col,
    };
  });
  const front = pareto(
    pts.map((p) => ({ id: p.id, cost: p.cost, quality: p.quality })),
  );
  const byId = Object.fromEntries(front.map((f) => [f.id, f]));
  const points = pts.map((p) => ({
    ...p,
    frontier: byId[p.id]?.frontier ?? false,
    dominatedBy: byId[p.id]?.dominated_by ?? null,
  }));
  const frontier = points
    .filter((p) => p.frontier && Number.isFinite(p.cost))
    .sort((a, b) => a.cost - b.cost);
  const labelOf = (id) => points.find((p) => p.id === id)?.label ?? "";
  const dominatedTooltip = (p) =>
    p.dominatedBy
      ? `Dominated by ${labelOf(p.dominatedBy)}: ${x === "cost" ? "cheaper" : "faster"} and better`
      : null;

  // Sentence: an iteration on the frontier speaks first; else the top two
  // frontier runs by quality.
  let sentence = null;
  const iter = frontier
    .filter((p) => {
      const run = runsById[p.id];
      return run?.iteration || run?.parent_run_id;
    })
    // IT-R5 G6 P2: the iteration with the most solved (as the Matrix header
    // prints it), then the newest — never a weaker sibling of the same
    // version.
    .sort(
      (a, b) =>
        (b.shown ?? -1) - (a.shown ?? -1) ||
        (runsById[b.id]?.iteration?.n ?? 0) -
          (runsById[a.id]?.iteration?.n ?? 0),
    )[0];
  const unit = x === "cost" ? "cost per task" : "time per task";
  if (iter) {
    // Nearest better run outside the iteration's own lineage, on the
    // frontier of the runs outside that lineage (`your LangGraph agent`).
    const lineage = (id) => {
      const r = runsById[id];
      return r?.iteration?.root_run_id ?? r?.parent_run_id ?? id;
    };
    const root = lineage(iter.id);
    const outside = points.filter(
      (p) => lineage(p.id) !== root && Number.isFinite(p.cost),
    );
    const outsideFront = new Set(
      pareto(
        outside.map((p) => ({ id: p.id, cost: p.cost, quality: p.quality })),
      )
        .filter((f) => f.frontier)
        .map((f) => f.id),
    );
    // IT-R5 G6 P2 (R8, rule 36): compared on the numbers the Matrix
    // header prints (one decimal), so 85.6% vs 85.6% reads `matches`.
    const better = outside
      .filter((p) => outsideFront.has(p.id) && p.shown >= iter.shown)
      .sort((a, b) => a.shown - b.shown || a.cost - b.cost)[0];
    if (better) {
      const share = Math.round((iter.cost / better.cost) * 100);
      const what = x === "cost" ? "cost" : "time";
      if (better.shown === iter.shown)
        sentence = `${versionName(runsById[iter.id])} matches ${agentShortName(runsById[better.id])} (${better.shown.toFixed(1)}% each) at ${share}% of its ${what}.`;
      else {
        // L7c g6 (chart:pareto-matrix): one rounding (runNumbers.ptsDelta
        // on the unrounded rates), the delta every verdict prints.
        const gap = fmtPts(ptsDelta(better.quality, iter.quality)).slice(1);
        sentence = `${versionName(runsById[iter.id])} sits on the frontier: ${gap} below ${agentShortName(runsById[better.id])} at ${share}% of its ${what}.`;
      }
    } else
      sentence = `${versionName(runsById[iter.id])} sits on the frontier with the best ${y === "pass_hat_k" ? "pass^k" : "pass@1"} here.`;
  } else if (frontier.length >= 2) {
    const byQ = [...frontier].sort((a, b) => b.quality - a.quality);
    const top = byQ[0];
    const next = byQ[1];
    const gap = fmtPts(ptsDelta(top.quality, next.quality)).slice(1);
    const ratio = next.cost > 0 ? top.cost / next.cost : null;
    sentence = `${agentShortName(runsById[top.id]) || top.label} passes ${gap} more trials than ${next.label} for ${ratioText(ratio)} the ${unit}.`;
  }
  return {
    x,
    y,
    points: points.map((p) => ({ ...p, tooltip: dominatedTooltip(p) })),
    frontier,
    sentence,
    differentKinds:
      new Set(runIds.map((id) => matrix?.columns?.[id]?.kind).filter(Boolean))
        .size > 1,
  };
}

// ------------------------------------------------------------ versions

/**
 * Different dataset versions among the runs: `{versions: ["v1","v2"],
 * text}` or null. `versionOf(runId)` returns a number or `v2`.
 */
export function versionsBanner(runIds, versionOf) {
  const vs = [
    ...new Set(
      (runIds ?? [])
        .map((id) => versionOf?.(id))
        .filter((v) => v != null && v !== ""),
    ),
  ]
    .map((v) => (String(v).startsWith("v") ? String(v) : `v${v}`))
    .sort((a, b) => Number(a.slice(1)) - Number(b.slice(1)));
  if (vs.length < 2) return null;
  const last = vs[vs.length - 1];
  const first = vs[0];
  return {
    versions: vs,
    text: `Runs used different versions (${vs.join(", ")}). Rows only in ${last} show as "not run" for ${first} runs.`,
  };
}

// ------------------------------------------------- R3 frontier + verdict

/** Best value = the cheapest frontier run within this many pts of the top. */
export const BEST_VALUE_PTS = 10;

/**
 * The compact frontier strip (Simple): `{best, value, text}` where `best` is
 * the frontier run that solves most and `value` the cheapest frontier run
 * within BEST_VALUE_PTS of it (null when that is `best` itself).
 * `Frontier: #2D most solved · #2C best value`.
 */
export function frontierSummary(pModel) {
  const front = (pModel?.frontier ?? []).filter((p) =>
    Number.isFinite(p.quality),
  );
  if (!front.length) return null;
  const best = [...front].sort(
    (a, b) => b.quality - a.quality || a.cost - b.cost,
  )[0];
  const value =
    [...front]
      .filter(
        (p) =>
          p.id !== best.id &&
          ptsBetween(best.quality, p.quality) <= BEST_VALUE_PTS &&
          p.cost < best.cost,
      )
      .sort((a, b) => a.cost - b.cost)[0] ?? null;
  const unit = pModel.x === "time" ? "fastest" : "best value";
  return {
    best,
    value,
    text: `Frontier: ${best.label} most solved${value ? ` · ${value.label} ${unit}` : ""}`,
  };
}

/**
 * Verdict inputs for every run in view vs the baseline, from the Matrix
 * column blocks (one definition of Success rate · Cost per task · Time per
 * task · tasks better / worse). Feed each `input` to G0 `verdictOf`.
 * @param {object} model  buildMatrixModel() result
 * @param {object} [runsById]
 * @returns {{runId, label, input, worse, worseRows, better}[]}
 */
export function verdictInputs(model, runsById = {}) {
  const base = model?.columnsById?.[model?.baselineId];
  if (!base) return [];
  const tasks = model.allRows?.length ?? model.rows?.length ?? 0;
  return model.columns
    .filter((c) => c.runId !== model.baselineId && c.passAt1?.n)
    .map((c) => {
      const run = runsById[c.runId];
      const label = run?.label ?? c.label ?? "";
      const name = run ? agentShortName(run) : c.name ?? undefined;
      return {
        runId: c.runId,
        label,
        // L7c merge (banner:verdict): an ended run has no try still to score.
        ended: Boolean(run && getRunStatus(run).terminal),
        worse: c.worse,
        worseRows: c.worseRows,
        better: c.better,
        input: {
          candidate: { label, name },
          baseline: {
            label: runsById[base.runId]?.label ?? base.label ?? "",
          },
          // IT-R2 G2 P5: `baseline` only for the dataset's pinned run.
          baselineRole: baselineRoleOf(run, runsById[base.runId]),
          metrics: {
            success: {
              cand: c.passAt1.rate,
              base: base.passAt1?.rate,
              n: tasks,
              tries: c.k,
              candN: c.passAt1.n,
              baseN: base.passAt1?.n,
            },
            costPerTask:
              Number.isFinite(c.costPerRow) && Number.isFinite(base.costPerRow)
                ? { cand: c.costPerRow, base: base.costPerRow }
                : undefined,
            timePerTask:
              Number.isFinite(c.p50) && Number.isFinite(base.p50)
                ? { cand: c.p50, base: base.p50 }
                : undefined,
          },
          worse: c.worse,
          better: c.better,
        },
      };
    });
}

/**
 * The R5 cause's first divergence as G0's `firstWrongStep` marker
 * (`first_divergence.step_n` is the failing lane's own step, the same number
 * markers() gives), for `firstWrongStepText`. Null without one.
 */
export function causeMarker(cause, laneLabel) {
  const fd = cause?.first_divergence;
  if (!fd) return null;
  const stepN = fd.step_n ?? fd.step_index;
  const stepName = fd.step_name ?? fd.node;
  if (stepN == null || !stepName) return null;
  return { laneLabel, stepN, stepName };
}
