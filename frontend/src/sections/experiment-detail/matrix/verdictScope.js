// 8b, 8d: one source for the numbers in every comparison line.
// The Matrix verdicts, the results headline and the Iterations chain all
// take delta, better, worse and carried from runNumbers.compareRuns over the
// same default scope, and print its scopeText. Pure.
import {
  compareRuns,
  notRunBy,
  rowRangesText,
  unscoredText,
} from "src/sections/common/Runs/runNumbers";
import { successVerdict } from "src/sections/common/Runs/oneVerdict";
import {
  matrixPairedSuccess,
  withPairedCompare,
} from "src/sections/common/ux/verdictModel";
import { agentVersionOf } from "src/sections/common/Runs/provenanceModel";
import { fmtCount, fmtDeltaMs, fmtPts } from "src/sections/common/format/fmt";
import { pageShipLine } from "./pageShip";
import { withSummaryConfidence, withWorseScope } from "../compareSummary";

/** More worse rows than this (or a drop past LEVEL_DROP_PTS) = warning. */
export const LEVEL_WORSE_MAX = 3;
export const LEVEL_DROP_PTS = -10;

/** The success metric's word in a verdict: `Task success` on a task suite. */
export const successName = (noun) =>
  noun === "task" ? "Task success" : "success";

/**
 * verdictInputs items with their numbers from compareRuns (scope `all`).
 * integration C3 (review 2, M1-residual): when the R3 read was made with this
 * baseline it serves each run's paired verdict (`success_vs_baseline`, the
 * Summary's estimator); the compare then carries it (withPairedCompare), so
 * the Data tab and the Matrix header decide with the Summary's interval.
 * @param {object[]} items  matrixModel.verdictInputs(...)
 * @param {{matrix: object, baselineId: string, noun?: string, pairSummary?: object}} opts
 */
export function scopeVerdictInputs(
  items,
  { matrix, baselineId, noun = "task", pairSummary },
) {
  if (!matrix || !baselineId) return items ?? [];
  return (items ?? []).map((v) => {
    const summary =
      pairSummary?.candidateId === v.runId &&
      pairSummary?.baselineId === baselineId
        ? pairSummary
        : null;
    const compare =
      summary?.compare ??
      withPairedCompare(
        compareRuns({
          matrix,
          baselineId,
          candidateId: v.runId,
          noun,
          candidateEnded: Boolean(v.ended),
        }),
        matrixPairedSuccess(matrix, baselineId, v.runId),
      );
    const worse = summary?.countScope.counts.regressed ?? compare.worse;
    const better = summary?.countScope.counts.improved ?? compare.better;
    return {
      ...v,
      summary,
      compare,
      worse,
      better,
      worseRows: summary?.countScope.rows.worse ?? compare.worseIds,
      input: {
        ...v.input,
        worse,
        better,
        metrics: {
          ...v.input.metrics,
          success: {
            ...v.input.metrics?.success,
            name: v.input.metrics?.success?.name ?? successName(noun),
            noun: v.input.metrics?.success?.noun ?? noun,
            // Confidence counts the tasks both runs ran (the scope's n).
            n: compare.rows.filter((r) => r.change !== "not_run").length,
            cand: compare.candidate.rate,
            base: compare.baseline.rate,
            deltaPts: compare.deltaPts,
            significant: compare.significant,
            ...pairedFieldsOf(compare),
          },
        },
      },
    };
  });
}

/** `{ci95Pts, nPaired}` of a compare that carries a served paired verdict. */
const pairedFieldsOf = (compare) =>
  Number.isFinite(compare?.ci95Pts)
    ? { ci95Pts: compare.ci95Pts, nPaired: compare.nPaired ?? null }
    : {};

/**
 * IT-R1 G2 P1: the verdict of a compareRuns result, for screens that have the
 * compare but no Matrix item (the Experiments headline, the results header).
 * Same sentence as the Matrix: `#2G Support Agent v3.1 beats baseline #2B:
 * +18.8 pts Task success across 30 tasks · improved 8 · worse 2 · same
 * cost · same time. Confidence: …`.
 * @param {object} compare  runNumbers.compareRuns(...)
 * @param {{candidate: {label, name?}, baseline: {label, name?},
 *   noun?: string, tries?: number, costPerTask?: {cand, base},
 *   timePerTask?: {cand, base}}} o
 */
export function verdictOfCompare(compare, o = {}) {
  if (!compare) return null;
  const noun = o.noun ?? "task";
  return scopedVerdict({
    compare,
    input: {
      candidate: o.candidate ?? compare.candidate.label,
      baseline: o.baseline ?? compare.baseline.label,
      worse: compare.worse,
      better: compare.better,
      metrics: {
        success: {
          name: successName(noun),
          noun,
          cand: compare.candidate.rate,
          base: compare.baseline.rate,
          deltaPts: compare.deltaPts,
          significant: compare.significant,
          ...pairedFieldsOf(compare),
          n: compare.rows.filter((r) => r.change !== "not_run").length,
          tries: o.tries,
          candN: compare.candidate.n,
          baseN: compare.baseline.n,
        },
        costPerTask: o.costPerTask,
        timePerTask: o.timePerTask,
      },
    },
  });
}

/**
 * IT-R2 G2 P5: the word for the run a verdict reads against. `baseline`
 * only for the dataset's pinned run; the older version of the same agent is
 * the `previous version`; anything else gets no word (null). A run object
 * without `is_dataset_baseline` keeps `baseline` (nothing to go on).
 */
export function baselineRoleOf(cand, base) {
  if (!base || base.is_dataset_baseline === undefined) return "baseline";
  if (base.is_dataset_baseline) return "baseline";
  const a = cand ? agentVersionOf(cand) : null;
  const b = agentVersionOf(base);
  if (a && b && a.agentKey === b.agentKey && a.version !== b.version)
    return "previous version";
  return null;
}

/** `Partial · 3 of 39 tries scored · verdict when done`. */
export const partialText = (partial) =>
  `Partial · ${partial.scored} of ${fmtCount(partial.total, "try")} scored · verdict when done`;

/** `253 ms faster` when the times differ by 5% or more, else null. */
function movedTimeWords(t) {
  const ok = (x) => typeof x === "number" && Number.isFinite(x);
  if (!t || !ok(t.cand) || !ok(t.base) || !(t.base > 0)) return null;
  const d = t.cand - t.base;
  if (Math.abs(d) / t.base < 0.05) return null;
  return fmtDeltaMs(d, { style: "words" });
}

/**
 * The VerdictLine verdict of a scoped item: the scope after the delta
 * (`… baseline #2B: +20.0 pts Task success across 30 tasks · 24 carried
 * over from #2B · improved 6 · worse 0 …`), `Partial · …` while tries are
 * unscored, and, when a level verdict hides damage (more than 3 tasks worse
 * or a drop past 10 pts), the warning tone with `but N tasks got worse` /
 * `but success dropped …` in the scope.
 */
export function scopedVerdict(v, { labelTime = false } = {}) {
  const compare = v.compare;
  // The counts always come from the compare (one number source).
  // L2 G2 R4: one verdict (oneVerdict.successVerdict) — the compare's own
  // significance (diffRange95 on the tasks both ran) and its one delta.
  const verdict = successVerdict(
    compare
      ? {
          ...v.input,
          better: v.summary?.countScope.counts.improved ?? compare.better,
          worse: v.summary?.countScope.counts.regressed ?? compare.worse,
          metrics: {
            ...v.input?.metrics,
            success: {
              ...v.input?.metrics?.success,
              deltaPts: compare.deltaPts,
              significant: compare.significant,
              ...pairedFieldsOf(compare),
            },
          },
        }
      : v.input,
  );
  if (!compare) return verdict;
  // The two run parts (a `Too close to call:` lead puts text first).
  const [cand, base] = verdict.parts.filter((p) => p.t === "run");
  if (compare.partial) {
    const text = partialText(compare.partial);
    const role = v.input?.baselineRole;
    const parts = [
      cand,
      {
        t: "text",
        text:
          role === undefined || role === "baseline" ? " vs baseline " : " vs ",
      },
      base,
      { t: "text", text: ` ${compare.scopeText}: ${text}` },
    ];
    return withSummaryConfidence(
      {
        ...verdict,
        tone: "tie",
        verb: "partial",
        partial: compare.partial,
        chips: [{ key: "partial", label: text, tone: "neutral" }],
        parts,
        sentence: parts.map((p) => p.text).join(""),
        scopeText: compare.scopeText,
      },
      v.summary,
    );
  }
  // No evaluation has a Pass/fail result of any row in both runs: nothing is
  // compared, so neither a tie (`Too close to call`) nor `worse 0` is said.
  if (
    !v.summary &&
    compare.rows?.length &&
    compare.rows.every((r) => r.change === "not_run")
  ) {
    const parts = [
      cand,
      { t: "text", text: " and " },
      base,
      {
        t: "text",
        text: ` can't be compared: no ${v.input?.metrics?.success?.noun ?? "row"} has a Pass/fail result in both runs.`,
      },
    ];
    return {
      ...verdict,
      tone: "tie",
      verb: "none",
      chips: [],
      ...(Array.isArray(verdict.counts) ? { counts: [] } : {}),
      parts,
      sentence: parts.map((p) => p.text).join(""),
      scopeText: compare.scopeText,
    };
  }
  const worse = compare.worse ?? 0;
  const levelButWorse =
    verdict.tone === "tie" &&
    (worse > LEVEL_WORSE_MAX ||
      (Number.isFinite(verdict.deltaPts) && verdict.deltaPts < LEVEL_DROP_PTS));
  const scope = !levelButWorse
    ? ` ${compare.scopeText}`
    : worse > LEVEL_WORSE_MAX
      ? ` ${compare.scopeText}, but ${fmtCount(worse, "task")} got worse`
      : ` ${compare.scopeText}, but success dropped ${fmtPts(verdict.deltaPts)}`;
  // Step 24: a time 5% or more away from the baseline's is never `same
  // time` in the verdict (the Summary prints that move as a percent).
  const time = verdict.chips.find((chip) => chip.key === "time");
  const moved =
    time?.label === "same time" &&
    movedTimeWords(v.input?.metrics?.timePerTask);
  const timeWords = moved || time?.label;
  const timeLabel =
    labelTime && timeWords
      ? timeWords === "same time"
        ? "same median time (p50)"
        : `median time (p50) ${timeWords}`
      : timeWords;
  const retime = (text) =>
    time && time.label !== timeLabel
      ? text.replace(` · ${time.label}.`, ` · ${timeLabel}.`)
      : text;
  const parts = verdict.parts.map((p) =>
    p.role === "scope" ? { ...p, text: scope } : { ...p, text: retime(p.text) },
  );
  const result = {
    ...verdict,
    chips: verdict.chips.map((chip) =>
      chip === time ? { ...chip, label: timeLabel } : chip,
    ),
    tone: levelButWorse ? "mixed" : verdict.tone,
    levelButWorse,
    parts,
    sentence: parts.map((p) => p.text).join(""),
    scopeText: compare.scopeText,
  };
  return v.summary
    ? withSummaryConfidence(
        withWorseScope(result, v.summary.countScope.label),
        v.summary,
      )
    : result;
}

/**
 * The plain next step after the verdicts, from the same scoped items:
 * `Don't ship #2G v3.1 yet: it fails 6 tasks that #2B passes. Start with T1.`
 * (the worst candidate with worse rows), else `#2D Claude Code is ahead and
 * no task got worse.`; null without a candidate.
 * @param {object[]} items  scopeVerdictInputs(...)
 * @param {{rowLabelOf: (rowId) => string, baseLabel: string, noun?: string}} opts
 */
export function nextStepOf(items, { rowLabelOf, baseLabel, noun = "task" }) {
  const list = (items ?? []).filter((v) => v.compare && !v.compare.partial);
  if (!list.length) return null;
  const name = (v) =>
    [v.label, v.input?.candidate?.name].filter(Boolean).join(" ");
  const worst = [...list]
    .filter((v) => v.compare.worse > 0)
    .sort((a, b) => b.compare.worse - a.compare.worse)[0];
  if (worst) {
    const first = worst.compare.worseIds[0];
    const start = first ? ` Start with ${rowLabelOf(first)}.` : "";
    return `Don't ship ${name(worst)} yet: it fails ${fmtCount(worst.compare.worse, noun)} that ${baseLabel} passes.${start}`;
  }
  const best = [...list].sort(
    (a, b) => (b.compare.deltaPts ?? 0) - (a.compare.deltaPts ?? 0),
  )[0];
  if ((best.compare.deltaPts ?? 0) > 0)
    return `${name(best)} is ahead (${fmtPts(best.compare.deltaPts)}) and no ${noun} got worse.`;
  return `No run is ahead of ${baseLabel} yet: try a fix on the failing ${noun}s.`;
}

/** `T25–T30`, or `6 tasks` when the rows do not fit three ranges. */
function rangesOrCount(ns, { datasetKind, noun }) {
  const text = rowRangesText(ns, datasetKind);
  return text.split(", ").length <= 3 ? text : fmtCount(ns.length, noun);
}

/**
 * IT-R3 G6 P1 (rule 21): the coverage clause that leads a verdict when the
 * two runs did not run the same rows: `#1D ran 24 of 30 tasks (dataset v1);
 * T25–T30 unknown`; rows that ran and wait for a score read `Not fully
 * scored yet: 3 of 4 rows for #2`. Null when both have every row in scope.
 * @param {object} compare  runNumbers.compareRuns(...)
 * @param {{candidate?: string, baseline?: string, noun?: string,
 *   datasetKind?: string, candVersion?: number, baseVersion?: number}} o
 */
export function coverageText(compare, o = {}) {
  const total = compare?.rows?.length ?? 0;
  if (!total) return null;
  const noun = o.noun ?? "task";
  const clause = (label, ns, version) =>
    `${label} ran ${total - ns.length} of ${fmtCount(total, noun)}${
      version ? ` (dataset v${version})` : ""
    }; ${rangesOrCount(ns, { datasetKind: o.datasetKind, noun })} unknown`;
  const c = notRunBy(compare, "candidate");
  const b = notRunBy(compare, "baseline");
  const parts = [];
  if (c.length)
    parts.push(
      clause(
        o.candidate ?? compare.candidate?.label ?? "The candidate",
        c,
        o.candVersion,
      ),
    );
  if (b.length)
    parts.push(
      clause(
        o.baseline ?? compare.baseline?.label ?? "The baseline",
        b,
        o.baseVersion,
      ),
    );
  const waiting = unscoredText(compare, { ...o, noun });
  if (waiting) parts.push(waiting);
  return parts.length ? parts.join(". ") : null;
}

/**
 * The items for the ship line, with the page candidate among them when it is
 * left out of the verdicts because none of its rows is fully scored yet: the
 * line then says that. Unchanged when the candidate has an item, or when it
 * has no row waiting for a score.
 * @param {object[]} items  scopeVerdictInputs(...)
 * @param {{matrix: object, baselineId: string, candId?: string|null,
 *   noun?: string, ended?: boolean}} o  `ended` = the run has no try to play
 */
export function withUnscoredCandidate(
  items,
  { matrix, baselineId, candId, noun = "task", ended = false },
) {
  const list = items ?? [];
  if (!matrix || !baselineId || !candId || list.some((v) => v.runId === candId))
    return list;
  const compare = compareRuns({
    matrix,
    baselineId,
    candidateId: candId,
    noun,
    candidateEnded: ended,
  });
  return unscoredText(compare)
    ? [...list, { runId: candId, label: compare.candidate.label, compare }]
    : list;
}

/**
 * IT-R4 G6 P1 (rule 27, S1): the ship / don't-ship line of the PAGE
 * candidate, an adapter over G2's `leaderboardHeadline.shipLine` (the only
 * ship-line builder): `Don't ship Claude Code (#2D) yet: it fails T25,
 * which Support Agent v3 (#2B) passes.` (action `Open T25`) / `No task got
 * worse.` Never the run with the most worse tasks.
 * When the candidate skipped rows the line says so instead of "ship"
 * (`… on the 24 it ran: run it on all 30 before you ship.`). Null without a
 * scored candidate.
 * @param {object[]} items  scopeVerdictInputs(...)
 * @param {{candId?: string|null, rowLabelOf: (rowId) => string,
 *   baseLabel: string, candName?: string, baseName?: string,
 *   noun?: string, datasetKind?: string}} opts  `candName` / `baseName`
 *   = `Claude Code (#2D)` (pageShip.whoText); default the labels
 * @returns {{text: string, tone: string, runId: string|null,
 *   rowId: string|null, rowLabel: string|null}|null}
 */
export function shipLineOf(
  items,
  {
    candId,
    strictCandidate = false,
    rowLabelOf,
    baseLabel,
    candName,
    baseName,
    noun = "task",
  } = {},
) {
  const list = (items ?? []).filter((v) => v.compare && !v.compare.partial);
  // Another run's rows are never read out under the page candidate's name.
  const item =
    list.find((v) => v.runId === candId) ??
    (strictCandidate || candId ? null : list[0]);
  if (!item) return null;
  const compare = item.compare;
  const idOfN = new Map((compare.rows ?? []).map((r) => [r.n, r.id]));
  // Step 24: a bare row number reads `Row 3`, so the row is never confused
  // with digits in a run name (`llama-3.1-70b`).
  const labelOfN = (n) => {
    const id = idOfN.get(n);
    const label = String((id != null && rowLabelOf?.(id)) || n);
    return /^\d+$/.test(label) ? `Row ${label}` : label;
  };
  const name =
    candName ??
    [item.label, item.input?.candidate?.name].filter(Boolean).join(" ");
  const s = pageShipLine(compare, {
    cand: name,
    base: baseName ?? baseLabel,
    rowLabel: labelOfN,
    noun,
  });
  if (!s) {
    const text = `No run is ahead of ${baseName ?? baseLabel} yet: try a fix on the failing ${noun}s.`;
    return {
      tone: "tie",
      text,
      runId: null,
      rowId: null,
      rowLabel: null,
      parts: [{ t: "text", text }],
    };
  }
  return {
    tone: s.tone,
    text: s.text,
    runId: item.runId ?? null,
    rowId: s.rowId ?? null,
    rowLabel: s.rowText ? s.rowText.replace(/^Open /, "") : null,
    parts: s.parts ?? [{ t: "text", text: s.text }],
  };
}

/** The verdicts + why + next step as one paragraph (`Copy as text`). */
export function verdictsAsText(verdicts, { why, nextStep } = {}) {
  return [
    ...(verdicts ?? []).map((v) => v?.sentence).filter(Boolean),
    why,
    nextStep,
  ]
    .filter(Boolean)
    .join(" ")
    .replace(/\s+/g, " ")
    .trim();
}

/**
 * The Iterations chain hop (`#2B → #2F`): the same compareRuns call as the
 * headline. `+20.0 pts across 30 tasks · 24 carried over from #2B ·
 * improved 6 · worse 0` (or `Partial · …`).
 */
export function hopCompare(
  matrix,
  parentId,
  childId,
  { labels, noun = "task" } = {},
) {
  if (!matrix || !parentId || !childId) return null;
  const compare = compareRuns({
    matrix,
    baselineId: parentId,
    candidateId: childId,
    labels,
    noun,
  });
  if (!compare.rows.length) return null;
  const text = compare.partial
    ? `${partialText(compare.partial)} · ${compare.scopeText}`
    : `${fmtPts(compare.deltaPts)} ${compare.scopeText} · improved ${compare.better} · worse ${compare.worse}`;
  return { compare, text };
}
