// W5-5 (AG-07; W5-SCOPE §7 C2): leaderboards across datasets. A definition
// is {id, name, dataset_ids[], run_filter, columns: [{key, label}], sort:
// {column, dir}}; its rows are every finished run on those datasets whose
// runs scope matches `run_filter` (the one expression language, runs
// catalogue), computed at read time, so a new matching run appears without
// editing the board. Pure: the mock world and the page share these rules.
import { getRunStatus } from "src/sections/common/Runs/runStatus";
import { assignCompetitionRanks } from "./boardStats";
import {
  bestDir,
  declaredUnit,
  directionOf,
  formatMetricValue,
  metricTitle,
  metricUnitOf,
} from "./metricDisplay";

/** Statuses whose numbers no longer move (a run that finished its rows). */
const FINISHED = new Set(["Completed", "PartialCompleted"]);

export const isFinishedRun = (run) => FINISHED.has(getRunStatus(run).key);

/**
 * Metric kinds a leaderboard column can show (R1 `metric_defs[].kind`):
 * evals, and the system numbers every run has (latency, cost, tokens).
 */
const COLUMN_KINDS = new Set(["eval", "system"]);

/**
 * Column options for a board over several datasets: the union of their R1
 * `metric_defs` (evals and latency / cost / tokens), first-seen order, each
 * with the number of chosen datasets that carry it.
 * @param {Array<Array<object>>} defsByDataset one `metric_defs` per dataset
 */
export function columnOptions(defsByDataset) {
  const byKey = new Map();
  (defsByDataset ?? []).forEach((defs) =>
    (defs ?? []).forEach((d) => {
      if (!d?.key || !COLUMN_KINDS.has(d.kind)) return;
      const cur = byKey.get(d.key);
      if (cur) cur.datasets += 1;
      else byKey.set(d.key, { ...d, label: d.name ?? d.key, datasets: 1 });
    }),
  );
  return [...byKey.values()];
}

/**
 * Evals of one name say where they ran (`ran_in`, shown by metricTitle): every
 * experiment keeps evaluators of its own, so a board can be offered several of
 * one name. The experiment's name tells them apart, then the dataset's where
 * the runs come from several (each has experiment names and run numbers of its
 * own), then the run number. The server names a saved board's columns by the
 * same rule (leaderboards.py, tell_apart).
 * @param {object[]} defs column options, each with the ids of its `runs`
 * @param {object[]} runs the runs of the chosen datasets (R1 rows), each with
 *   its dataset's name as `dataset`
 */
export function tellApart(defs, runs) {
  const byId = new Map(runs.map((r) => [r.run_id, r]));
  const several = new Set(runs.map((r) => r.dataset)).size > 1;
  const fields = ["experiment_name", ...(several ? ["dataset"] : []), "label"];
  return fields.reduce((list, field) => {
    const titles = list.map((d) =>
      d.kind === "eval" ? metricTitle(d).toLowerCase() : null,
    );
    return list.map((d, i) => {
      const title = titles[i];
      if (!title || titles.indexOf(title) === titles.lastIndexOf(title))
        return d;
      const names = (d.runs ?? []).map((id) => byId.get(id)?.[field]);
      const [first, ...rest] = new Set(names.filter(Boolean));
      if (!first) return d;
      const part = rest.length ? `${first} and ${rest.length} more` : first;
      return { ...d, ran_in: d.ran_in ? `${d.ran_in}, ${part}` : part };
    });
  }, defs);
}

/** The direction a column ranks in: best first. */
export const bestFirstDir = (def) =>
  def?.higher_is_better === false ? "asc" : "desc";

/**
 * One line on how a metric ranks, from its declared direction: "Lower is
 * better — ranks fastest first".
 */
export function directionSentence(def) {
  const dir = directionOf(def);
  if (dir === "down") {
    const unit = declaredUnit(def);
    const first =
      unit === "ms" ? "fastest" : unit === "usd" ? "cheapest" : "lowest";
    return `Lower is better — ranks ${first} first`;
  }
  if (dir === "up") return "Higher is better — ranks highest first";
  return "No direction declared — ranks highest first";
}

/** What a metric's numbers are, for the picker: "in ms", "in USD", "a rate". */
export function metricUnitNote(def) {
  if (def?.output_type === "pass_fail") return "pass rate, %";
  const unit = declaredUnit(def);
  if (unit === "ms") return "in ms";
  if (unit === "usd") return "in USD";
  if (unit === "tokens") return "in tokens";
  return "";
}

/**
 * A sort that is valid for these columns (the first column by default). The
 * direction is never chosen: it is always the metric's own best-first one.
 */
export function normalizeSort(sort, columns, defsByKey = {}) {
  const keys = (columns ?? []).map((c) => c.key);
  const column = keys.includes(sort?.column) ? sort.column : keys[0] ?? null;
  return { column, dir: bestDir(defsByKey[column]) };
}

const isNum = (v) => typeof v === "number" && Number.isFinite(v);

/**
 * Rank rows by the sort column using standard competition ranking (1, 1, 3):
 * tied values share the same rank (`1 + count strictly better`), matching the
 * run drawer. Rows without a value there are left out of the ranking (counted,
 * never hidden silently). Ties keep deterministic dataset/label display order.
 * @returns {{rows: object[], noValue: object[]}}
 */
export function rankRows(rows, sort) {
  const col = sort?.column;
  const withValue = [];
  const noValue = [];
  (rows ?? []).forEach((r) =>
    (isNum(r.values?.[col]) ? withValue : noValue).push(r),
  );
  const sign = sort?.dir === "asc" ? 1 : -1;
  withValue.sort(
    (a, b) =>
      sign * (a.values[col] - b.values[col]) ||
      String(a.dataset ?? "").localeCompare(String(b.dataset ?? "")) ||
      String(a.label ?? "").localeCompare(String(b.label ?? ""), undefined, {
        numeric: true,
      }),
  );
  return {
    rows: assignCompetitionRanks(withValue, sort),
    noValue,
  };
}

/**
 * A display-only ordering of ranked rows by one column. It never touches
 * `rank` (that is the board's ranking metric and direction, set by the
 * definition): rows without a value in the column go last, ties keep the
 * board's rank order.
 */
export function orderRowsByView(rows, view) {
  const col = view?.column;
  if (!col) return rows ?? [];
  const sign = view.dir === "asc" ? 1 : -1;
  return [...(rows ?? [])].sort((a, b) => {
    const av = a.values?.[col];
    const bv = b.values?.[col];
    if (!isNum(av) || !isNum(bv)) return isNum(av) ? -1 : isNum(bv) ? 1 : 0;
    return sign * (av - bv);
  });
}

/** "Highest first" / "Lowest first" for a display sort direction. */
export const sortDirWords = (dir) =>
  dir === "asc" ? "Lowest first" : "Highest first";

/**
 * An order in words, for a sentence: "highest first" / "lowest first", or
 * "fastest first" / "slowest first" for a time metric.
 */
export function orderWords(def, dir) {
  const time = ["ms", "s"].includes(metricUnitOf(def));
  if (dir === "asc") return time ? "fastest first" : "lowest first";
  return time ? "slowest first" : "highest first";
}

const hiddenDatasetsText = (count) =>
  count === 1 ? "1 dataset you can't open" : `${count} datasets you can't open`;

/** A dataset chip in the editor, with its remembered name when known. */
export const hiddenDatasetToken = (name) =>
  name ? `Can't open ${name}` : "Dataset you can't open";

/**
 * The board read counts unavailable sources without a reason, name or ID.
 * Names are the ones this viewer saw on this board before, and are only used
 * when they account for all the sources this action would remove.
 */
export function unavailableSourcesCopy(count, names) {
  const name = count > 0 && names?.length === count ? names.join(", ") : null;
  return {
    label: name ? hiddenDatasetToken(name) : hiddenDatasetsText(count),
    reason:
      count === 1
        ? "Future AGI can't tell whether it was deleted, moved, or isn't shared with you. Its runs aren't ranked."
        : "Future AGI can't tell whether these datasets were deleted, moved, or aren't shared with you. Their runs aren't ranked.",
    removeLabel: name ? `Remove ${name} from this leaderboard` : undefined,
  };
}

/** The toast after the sources a reader cannot open are removed. */
export const removedSourcesText = (count) =>
  `Removed ${hiddenDatasetsText(count)}`;

/** The URL search keys that keep a board's display sort across a reload. */
export const VIEW_SORT_PARAM = "sort";
export const VIEW_DIR_PARAM = "dir";

/**
 * The display sort a board's URL asks for (`{column, dir}`), or null when it
 * names no column the board has. The direction falls back to best-first.
 */
export function viewFromParams(columns, params) {
  const col = (columns ?? []).find(
    (c) => c.key === params?.get(VIEW_SORT_PARAM),
  );
  if (!col) return null;
  const dir = params.get(VIEW_DIR_PARAM);
  return {
    column: col.key,
    dir: ["asc", "desc"].includes(dir) ? dir : bestDir(col),
  };
}

/** True when a display sort orders the rows differently from the ranking. */
export const isCustomView = (view, ranking) =>
  Boolean(view?.column) &&
  !(view.column === ranking?.column && view.dir === ranking?.dir);

/**
 * Problems with a definition body, field by field (empty when valid).
 * `known` = {datasetIds: Set, columnKeys: Set} from the world or the page.
 */
export function definitionErrors(body, known = {}) {
  const errors = {};
  const name = String(body?.name ?? "").trim();
  if (!name) errors.name = "Give the leaderboard a name.";
  const ids = Array.isArray(body?.dataset_ids) ? body.dataset_ids : [];
  if (!ids.length) errors.dataset_ids = "Pick at least one dataset.";
  else if (known.datasetIds) {
    const missing = ids.filter((id) => !known.datasetIds.has(id));
    if (missing.length)
      errors.dataset_ids = `Unknown dataset: ${missing.join(", ")}`;
  }
  const cols = Array.isArray(body?.columns) ? body.columns : [];
  if (!cols.length) errors.columns = "Pick at least one eval to rank by.";
  else if (known.columnKeys) {
    const missing = cols
      .map((c) => c?.key)
      .filter((k) => !known.columnKeys.has(k));
    if (missing.length)
      errors.columns = `These datasets have no ${missing.join(", ")}.`;
  }
  if (
    body?.sort?.column &&
    cols.length &&
    !cols.some((c) => c?.key === body.sort.column)
  )
    errors.sort = "Sort by one of the columns.";
  return errors;
}

/**
 * L7c g1 (wlb:editor): the `Runs where` placeholder: a rule over a tag this
 * workspace has (`tags contains "baseline"`), else one every run can read.
 */
export function rulePlaceholder(tags) {
  const name = (tags ?? [])
    .map((t) => t?.name)
    .find((n) => n && /^[\w .-]+$/.test(n));
  return name ? `tags contains ${JSON.stringify(name)}` : "cost_usd < 1";
}

/** The page link (boards live in this browser in the prototype). */
export const leaderboardHref = (id) => `/dashboard/develop/leaderboards/${id}`;

/** "12 runs · 2 datasets" for a list row. */
export function boardCountsText({ rows, datasets }) {
  const r = `${rows} run${rows === 1 ? "" : "s"}`;
  const d = `${datasets} dataset${datasets === 1 ? "" : "s"}`;
  return `${r} · ${d}`;
}

/**
 * "1 matching run with no Tone value, listed unranked · 2 not finished yet,
 * left out · 1 failed, left out · 1 stopped, left out" (null when nothing is
 * set aside). An older server counts failed and stopped runs in
 * `not_finished` and sends neither of their own counts.
 */
export function leftOutText(leftOut, sortLabel) {
  const parts = [];
  const nv = leftOut?.no_value ?? 0;
  const nf = leftOut?.not_finished ?? 0;
  const failed = leftOut?.failed ?? 0;
  const stopped = leftOut?.stopped ?? 0;
  if (nv)
    parts.push(
      `${nv} matching run${nv === 1 ? "" : "s"} with no ${sortLabel ?? "value"} value, listed unranked`,
    );
  if (nf) parts.push(`${nf} not finished yet, left out`);
  if (failed) parts.push(`${failed} failed, left out`);
  if (stopped) parts.push(`${stopped} stopped, left out`);
  return parts.length ? parts.join(" · ") : null;
}

/** Phone: below 640px. */
export const PHONE_QUERY = "(max-width:639.95px)";

/**
 * Extra right padding that keeps text clear of the floating
 * assistant button on phones: it is 40px wide, 12px from the screen edge, and
 * floats over the cards at any scroll position.
 */
export const PHONE_FAB_CLEAR = "36px";

/** The line a leader reads as, or null while there is none. */
export function leaderLine(read, sortKey) {
  const row = read?.leader;
  if (!row) return null;
  const key = sortKey ?? read.definition?.sort?.column;
  const def = (read.columns ?? []).find((c) => c.key === key);
  const value = row.values?.[key];
  const score =
    def && value != null
      ? `${formatMetricValue(def, value)} ${metricTitle(def)}`
      : null;
  return [row.name ?? row.label, score].filter(Boolean).join(" · ");
}

/**
 * Starting points on the empty list. They open the editor with a name and a
 * sensible rule; no dataset and no eval are chosen (those are the user's).
 */
export const LEADERBOARD_TEMPLATES = [
  {
    id: "compare-models",
    title: "Compare models on one dataset",
    description:
      "Rank every finished run on a dataset, whichever model it used.",
    initial: {
      name: "Model comparison",
      dataset_ids: [],
      run_filter: "",
      columns: [],
      sort: null,
    },
  },
  {
    id: "track-prompts",
    title: "Track prompt versions",
    description: "Rank only prompt runs, to see which version leads.",
    initial: {
      name: "Prompt versions",
      dataset_ids: [],
      run_filter: 'kind = "prompt"',
      columns: [],
      sort: null,
    },
  },
];
