// The ⋮ menu of a results column group (PRODUCT-SPEC §3.10.7):
// Aggregate ▸ · Sort by biggest regression / improvement · Show/Hide reasons
// · Direction (read-only) · Eval details · Re-run this eval · then the Excel
// header items (one view: Freeze · Move left · Move right · Hide column ·
// Columns… · Reset columns). Pure: menu item objects for ResultGroupHeader.
import { reducerLabel } from "src/sections/common/Analysis/trialReducers";
// HO R1 (A-H4): custom column groups and `+ Add column…`.
import {
  addColumnItem,
  customGroupMenuItems,
} from "src/sections/common/CustomColumns/resultsCustomColumns";
import { openCustomColumnDoor } from "src/sections/common/CustomColumns/customColumnDoor";
import {
  customColumnsAvailable,
  customColumnsOffered,
} from "src/sections/common/CustomColumns/useCustomColumns";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import {
  resultsAggOffered,
  resultsSortOffered,
} from "src/api/develop/results-shows";

/**
 * G's header-menu items (`headerMenuItems`) in this menu's shape: dividers
 * become the next item's `divider`, reasons the disabled rows' second line.
 */
export function fromHeaderItems(items) {
  const out = [];
  let divider = false;
  (items ?? []).forEach((i) => {
    if (i.divider) {
      divider = true;
      return;
    }
    out.push({
      label: i.label,
      icon: i.icon,
      disabled: Boolean(i.disabled),
      secondary: i.disabled ? i.reason : undefined,
      selected: Boolean(i.checked),
      onClick: () => i.run?.(),
      divider,
    });
    divider = false;
  });
  if (out[0]) out[0] = { ...out[0], divider: true };
  return out;
}

const AGG_ITEMS = [
  { value: "avg", label: "Average" },
  { value: "median", label: "Median" },
  // The lowest and highest row value of the run. Offered on score columns
  // only: on a pass/fail or yes/no column they are always 0% or 100%.
  { value: "lowest", label: "Minimum", rangeOnly: true },
  { value: "highest", label: "Maximum", rangeOnly: true },
  // W1-4: the share of answered rows the judge said N/A on (an eval whose
  // judge can answer N/A on a run in view: R3 `answers_na`).
  { value: "na_rate", label: "N/A rate", naOnly: true },
];

/**
 * Whether a column's values spread over a range, so its Minimum and Maximum
 * say something: not a pass/fail, yes/no or pairwise column (0 or 1 a row).
 */
export function rangeAggOffered(def) {
  return !["pass_fail", "thumbs", "pairwise"].includes(def?.output_type);
}

/**
 * W1-8: the trial reducers of an eval whose runs have k > 1 tries per row:
 * Most common · Best · pass@k · pass^k · At least n of k (n = 1 … k−1;
 * at least k is pass^k). Empty for one try per row or a human column.
 */
export function trialAggItems(group, def) {
  const k = Number(def?.trials_k) || 1;
  if (group?.kind !== "eval" || k < 2) return [];
  // Review M6: on a score eval Most common reads each try's verdict at the
  // pass mark (a share of rows), so the menu says so.
  const score =
    def?.output_type && !["pass_fail", "thumbs"].includes(def.output_type);
  return [
    {
      value: "mode",
      label: score
        ? `${reducerLabel("mode", k)} verdict`
        : reducerLabel("mode", k),
    },
    { value: "max", label: reducerLabel("max", k) },
    { value: "pass_at_k", label: reducerLabel("pass_at_k", k) },
    { value: "pass_hat_k", label: reducerLabel("pass_hat_k", k) },
    ...Array.from({ length: k - 2 }, (_, i) => ({
      value: `at_least:${i + 2}`,
      label: reducerLabel({ kind: "at_least", n: i + 2 }, k),
    })),
  ];
}

/**
 * @param {{key: string, kind: string, def?: object}} group
 * @param {object} o  { agg, setAgg, firstCandidate, multiRun, showReasons,
 *   toggleReasons, hide, sortBy, openEvalDetails, rerunEval, readOnly, mode,
 *   layoutItems? } — `layoutItems` (fromHeaderItems) replace `Hide column`
 */
export function buildGroupMenu(group, o) {
  const items = [];
  const def = group.def;
  const metricLike = group.kind === "eval" || group.kind === "human";
  const columnDoor = {
    ...o,
    openColumn:
      o.openColumn ?? (customColumnsAvailable() ? openCustomColumnDoor : null),
    offered: customColumnsOffered(),
  };
  if (group.kind === "custom") {
    items.push(...customGroupMenuItems(group, columnDoor));
    items.push(...addColumnItem(columnDoor));
    if (o.layoutItems?.length) items.push(...o.layoutItems);
    return items;
  }

  if (metricLike) {
    items.push({ heading: true, label: "Aggregate" });
    // W1-8: a run that set its own reducer is read by it (the default).
    const own = Object.values(def?.run_reducers ?? {});
    if (own.length)
      items.push({
        label: `As each run sets it (${[...new Set(own.map((r) => reducerLabel(r, def?.trials_k)))].join(", ")})`,
        selected: o.agg === "run",
        onClick: () => o.setAgg("run"),
      });
    // An aggregate this build's results read does not answer stays in the
    // menu, turned off with the shared line, and choosing it sets nothing.
    const offered = (a) =>
      resultsAggOffered(a.value)
        ? {}
        : { disabled: true, secondary: NOT_IN_RELEASE };
    const pick = (a) =>
      resultsAggOffered(a.value) ? () => o.setAgg(a.value) : () => {};
    AGG_ITEMS.filter(
      (a) =>
        (!a.naOnly || (group.kind === "eval" && def?.answers_na)) &&
        (!a.rangeOnly || rangeAggOffered(def)),
    ).forEach((a) =>
      items.push({
        label: a.label,
        selected:
          o.agg === a.value ||
          (a.value === "avg" && o.agg === "run" && !own.length),
        disabled:
          a.value === "pass" &&
          def?.output_type !== "pass_fail" &&
          def?.pass_threshold == null,
        onClick: pick(a),
        ...offered(a),
      }),
    );
    // W1-8: how each row's tries become one value, offered when a run in
    // view has more than one try per row (R3 `trials_k`).
    trialAggItems(group, def).forEach((a) =>
      items.push({
        label: a.label,
        selected: o.agg === a.value,
        onClick: pick(a),
        ...offered(a),
      }),
    );
  }

  if (group.kind !== "preference" && group.kind !== "output") {
    const run = o.firstCandidate;
    // A sort this build's results read does not answer stays in the menu,
    // turned off with the shared line, and choosing it sorts nothing.
    const sortItem = (sort) =>
      resultsSortOffered(sort)
        ? { onClick: () => o.sortBy(sort) }
        : { onClick: () => {}, disabled: true, secondary: NOT_IN_RELEASE };
    items.push({
      label: "Sort by biggest regression",
      icon: "solar:graph-down-linear",
      disabled: !o.multiRun || !run,
      divider: metricLike,
      ...sortItem(`delta:${group.key}:${run}:asc`),
    });
    items.push({
      label: "Sort by biggest improvement",
      icon: "solar:graph-up-linear",
      disabled: !o.multiRun || !run,
      ...sortItem(`delta:${group.key}:${run}:desc`),
    });
  }

  if (group.kind === "eval") {
    items.push({
      label: o.showReasons ? "Hide reasons" : "Show reasons",
      icon: o.showReasons
        ? "solar:document-text-linear"
        : "solar:document-linear",
      onClick: o.toggleReasons,
      divider: true,
    });
  }

  if (def && def.higher_is_better != null) {
    items.push({
      label: def.higher_is_better ? "Higher is better" : "Lower is better",
      secondary: "Direction is set on the eval",
      icon: def.higher_is_better
        ? "solar:arrow-up-linear"
        : "solar:arrow-down-linear",
      disabled: true,
      divider: group.kind !== "eval",
    });
  }

  if (group.kind === "eval" && o.openEvalDetails) {
    items.push({
      label: "Eval details",
      icon: "solar:info-circle-linear",
      onClick: () => o.openEvalDetails(group),
    });
  }
  if (group.kind === "eval" && o.rerunEval && !o.readOnly) {
    items.push({
      label: "Re-score this eval…",
      icon: "solar:restart-linear",
      onClick: () => o.rerunEval(group),
    });
  }

  items.push(...addColumnItem(columnDoor));
  if (o.layoutItems?.length) items.push(...o.layoutItems);
  else
    items.push({
      label: "Hide column",
      icon: "solar:eye-closed-linear",
      onClick: o.hide,
      divider: true,
    });
  return items;
}
