// Step 24: ONE compare summary per (baseline, candidate, evaluator set).
// Built once on the compare page from runNumbers.compareRuns; the Worse /
// Better / Changed chips, the column-header line, the verdict, the ship line
// and the Summary note all read it, so their counts and their confidence
// word agree by construction. Pure (plus a React context to hand it down).
import { createContext, useContext } from "react";
import { compareRuns } from "src/sections/common/Runs/runNumbers";
import {
  matrixPairedSuccess,
  withPairedCompare,
} from "src/sections/common/ux/verdictModel";
import { evaluatorLabel } from "src/sections/common/format/evaluatorLabel";

export { evaluatorLabel };

const EPS = 1e-9;
const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const clamp = (v, min, max) => Math.min(max, Math.max(min, v));

/**
 * The 95% range of a compare's success difference, in pts: the served
 * paired interval when the compare carries one (`ci95Pts`), else
 * compareRuns' own `range` (diffRange95). Null without one. A difference of
 * two success rates is within -100 to 100 pts, so its range is too.
 * @param {object} compare  runNumbers.compareRuns(...)
 * @returns {{lo: number, hi: number}|null}
 */
export function noiseRangeOf(compare) {
  if (!compare) return null;
  if (isNum(compare.ci95Pts) && isNum(compare.deltaPts)) {
    const half = Math.abs(compare.ci95Pts);
    return {
      lo: clamp(compare.deltaPts - half, -100, 100),
      hi: clamp(compare.deltaPts + half, -100, 100),
    };
  }
  const r = compare.range;
  if (r && isNum(r.lo) && isNum(r.hi))
    return { lo: clamp(r.lo, -100, 100), hi: clamp(r.hi, -100, 100) };
  return null;
}

/** The confidence words, one per level, used on every compare surface. */
export const CONFIDENCE_WORDS = Object.freeze({
  drop: "Worse beyond noise",
  gain: "Better beyond noise",
  noise: "Too close to call",
});

/**
 * ONE confidence level of a compare: `drop` when the whole 95% range is
 * below 0, `gain` when it is above 0, else `noise`.
 * @returns {{level: "drop"|"gain"|"noise", word: string}}
 */
export function confidenceOf(compare) {
  const r = noiseRangeOf(compare);
  const level = r && r.hi < 0 ? "drop" : r && r.lo > 0 ? "gain" : "noise";
  return { level, word: CONFIDENCE_WORDS[level] };
}

/** True only when the drop is beyond noise (the 95% range is below 0). */
export const dropBeyondNoise = (compare) =>
  confidenceOf(compare).level === "drop";

/**
 * The confidence of a score-only pair: over the rows both runs scored, the
 * per-row score deltas (oriented by higher_is_better), their mean and a 95%
 * range (mean +/- 1.96 sd / sqrt(n), n >= 2; fewer rows are noise). Scores
 * run from 0 to 1, so the range stays within -1 to 1; a number output on a
 * wider scale (a row moved by more than 1) has no such bound. The level is
 * decided on the range before it is bounded.
 * @param {Map<string, number>[]} deltaMaps  one per score evaluator
 * @returns {{range: {lo: number, hi: number, mean: number, n: number}, level: string, word: string}}
 */
export function scoreConfidenceOf(deltaMaps) {
  const ids = new Set(deltaMaps.flatMap((m) => [...m.keys()]));
  const xs = [...ids].map((id) => {
    const ds = deltaMaps.filter((m) => m.has(id)).map((m) => m.get(id));
    return ds.reduce((a, d) => a + d, 0) / ds.length;
  });
  const n = xs.length;
  const mean = n ? xs.reduce((a, d) => a + d, 0) / n : 0;
  const sd =
    n > 1
      ? Math.sqrt(xs.reduce((a, d) => a + (d - mean) ** 2, 0) / (n - 1))
      : 0;
  const half = n > 1 ? (1.96 * sd) / Math.sqrt(n) : 0;
  const lo = mean - half;
  const hi = mean + half;
  const level = n < 2 ? "noise" : hi < 0 ? "drop" : lo > 0 ? "gain" : "noise";
  const bounded = xs.every((d) => Math.abs(d) <= 1 + EPS);
  const range = {
    lo: bounded ? clamp(lo, -1, 1) : lo,
    hi: bounded ? clamp(hi, -1, 1) : hi,
    mean,
    n,
  };
  return { range, level, word: CONFIDENCE_WORDS[level] };
}

const listAt = (list, i) => {
  const v = Array.isArray(list) ? list[i] : null;
  return Array.isArray(v) ? v : v ? [v] : [];
};

const idOf = (def) =>
  typeof def === "string" ? def : def.id ?? def.eval_id ?? def.key ?? def.name;
const cleanKey = (key) => String(key).replace(/^eval:/, "");
const evalKeys = (def, runId) =>
  (typeof def === "string"
    ? [def]
    : [
        def?.local_metric_ids?.[runId],
        def?.key,
        def?.id,
        def?.eval_id,
        def?.name,
      ]
  )
    .filter(Boolean)
    .map(String);
const matchesKey = (keys, key) =>
  keys.some((k) => cleanKey(k) === cleanKey(key));
const matchesDef = (a, b) =>
  evalKeys(a).some((k) => matchesKey(evalKeys(b), k));

const evalIdsIn = (cell) =>
  ["passed_evals", "failed_evals"].flatMap((key) =>
    (Array.isArray(cell?.[key]) ? cell[key] : [])
      .flatMap((_, i) => listAt(cell[key], i))
      .filter(Boolean)
      .map(String),
  );

/** Definitions from the matrix and dataset, including score-only and local keys. */
export function evaluatorsOfMatrix(matrix, defs = [], runIds) {
  const byRun = new Map();
  const served = (matrix?.summary?.metrics ?? []).filter(
    (d) => d?.kind === "eval",
  );
  const saved = (defs ?? []).filter((d) => d && (d.kind === "eval" || !d.kind));
  const known = [
    ...served.map((d) => {
      const match = saved.find((s) => matchesDef(s, d));
      return match
        ? {
            ...match,
            ...d,
            display_name:
              match.display_name ??
              match.displayName ??
              match.label ??
              d.display_name ??
              d.displayName ??
              null,
            local_metric_ids: {
              ...match.local_metric_ids,
              ...d.local_metric_ids,
            },
          }
        : d;
    }),
    ...saved.filter((d) => !served.some((e) => matchesDef(d, e))),
  ];
  (matrix?.rows ?? []).forEach((row) => {
    Object.entries(row?.cells ?? {}).forEach(([id, cell]) => {
      if (runIds && !runIds.includes(id)) return;
      if (!byRun.has(id))
        byRun.set(id, { flags: new Set(), scores: new Set() });
      const keys = byRun.get(id);
      evalIdsIn(cell).forEach((key) => keys.flags.add(key));
      Object.keys(cell?.scores ?? {}).forEach((key) => keys.scores.add(key));
    });
  });
  const out = known.filter((d) =>
    Array.from(byRun).some(([id, { flags, scores }]) => {
      const keys = evalKeys(d, id);
      return [...flags, ...scores].some((key) => matchesKey(keys, key));
    }),
  );
  const unknown = new Set();
  byRun.forEach(({ flags }, id) =>
    flags.forEach((key) => {
      if (!out.some((d) => matchesKey(evalKeys(d, id), key))) unknown.add(key);
    }),
  );
  return [...out, ...[...unknown].sort()];
}

function valueOf(cell, def, runId) {
  const keys = evalKeys(def, runId);
  const tries = Math.max(
    cell?.passed_evals?.length ?? 0,
    cell?.failed_evals?.length ?? 0,
  );
  let pass = 0;
  let judged = 0;
  for (let i = 0; i < tries; i += 1) {
    if (listAt(cell.passed_evals, i).some((key) => matchesKey(keys, key))) {
      pass += 1;
      judged += 1;
    } else if (
      listAt(cell.failed_evals, i).some((key) => matchesKey(keys, key))
    )
      judged += 1;
  }
  if (judged) return { value: pass / judged, flags: true, pass, judged };
  const entry = Object.entries(cell?.scores ?? {}).find(([key]) =>
    matchesKey(keys, key),
  )?.[1];
  if (entry?.status !== "assessed") return null;
  const v =
    typeof entry.value === "boolean" ? Number(entry.value) : entry.value;
  if (isNum(v)) return { value: v, flags: false };
  return typeof v === "string" && v !== ""
    ? { value: v, flags: false, categorical: true }
    : null;
}

// Where candidate `c` stands against baseline `b`, oriented by `sign`.
// Score and stars outputs keep the 0.05 noise rule; every other output
// compares exactly by its own rule: pass rates as fractions, booleans and
// numbers by value, and a different category is a change with no direction.
// Returns "better" | "worse" | "same" | "changed"; the delta is in score units.
function compareValues(b, c, def, sign) {
  if (b.categorical || c.categorical)
    return { change: b.value === c.value ? "same" : "changed", delta: null };
  const delta = (c.value - b.value) * sign;
  if (["score", "stars"].includes(def?.output_type)) {
    const threshold = 0.05 + EPS;
    return {
      change:
        delta > threshold ? "better" : delta < -threshold ? "worse" : "same",
      delta,
    };
  }
  // Pass rates compare by cross-multiplying: c.pass/c.judged vs b.pass/b.judged.
  const exact =
    b.flags && c.flags ? (c.pass * b.judged - b.pass * c.judged) * sign : delta;
  return {
    change: exact > 0 ? "better" : exact < 0 ? "worse" : "same",
    delta,
  };
}

function evaluatorScope(matrix, compare, def) {
  const baselineId = compare.baseline.id;
  const candidateId = compare.candidate.id;
  const counts = { improved: 0, regressed: 0, unchanged: 0, notComparable: 0 };
  const rows = { better: [], worse: [], changed: [] };
  const byRow = new Map();
  const deltas = new Map();
  let isPassFail = def?.output_type === "pass_fail";
  let matchesOverall = true;
  const overall = new Map(compare.rows.map((r) => [r.id, r.change]));
  (matrix?.rows ?? []).forEach((row, i) => {
    const id = row?.id ?? row?.row_id ?? String(i);
    if (!overall.has(id)) return;
    const b = valueOf(row?.cells?.[baselineId], def, baselineId);
    const c = valueOf(row?.cells?.[candidateId], def, candidateId);
    isPassFail ||= Boolean(b?.flags || c?.flags);
    const sign = def?.higher_is_better === false ? -1 : 1;
    const verdict = b && c ? compareValues(b, c, def, sign) : null;
    if (isNum(verdict?.delta)) deltas.set(id, verdict.delta);
    let change = "not_run";
    if (
      !verdict ||
      (def?.higher_is_better === null &&
        (verdict.change === "better" || verdict.change === "worse"))
    )
      counts.notComparable += 1;
    else if (verdict.change === "better") {
      counts.improved += 1;
      rows.better.push(id);
      rows.changed.push(id);
      change = "better";
    } else if (verdict.change === "worse") {
      counts.regressed += 1;
      rows.worse.push(id);
      rows.changed.push(id);
      change = "worse";
    } else if (verdict.change === "changed") {
      // A different category has no direction: changed only.
      rows.changed.push(id);
      change = "changed";
    } else {
      counts.unchanged += 1;
      change = "same";
    }
    byRow.set(id, change);
    matchesOverall &&= overall.get(id) === change;
  });
  return {
    label: evaluatorLabel(def),
    def,
    counts,
    rows,
    byRow,
    deltas,
    isPassFail,
    matchesOverall,
  };
}

// ONE scope over several score evaluators: a row is worse when any evaluator
// is worse and none better, better when any is better and none worse, and a
// row where they disagree counts as changed only (neither better nor worse).
function combinedScoreScope(scores, compare) {
  const counts = { improved: 0, regressed: 0, unchanged: 0, notComparable: 0 };
  const rows = { better: [], worse: [], changed: [] };
  compare.rows.forEach(({ id }) => {
    const seen = scores
      .map((scope) => scope.byRow.get(id))
      .filter((c) => ["better", "worse", "same", "changed"].includes(c));
    const up = seen.includes("better");
    const down = seen.includes("worse");
    if (!seen.length) counts.notComparable += 1;
    else if ((up && down) || (!up && !down && seen.includes("changed")))
      rows.changed.push(id);
    else if (up) {
      counts.improved += 1;
      rows.better.push(id);
      rows.changed.push(id);
    } else if (down) {
      counts.regressed += 1;
      rows.worse.push(id);
      rows.changed.push(id);
    } else counts.unchanged += 1;
  });
  const names = scores.map((scope) => scope.label);
  return {
    // A row counts when ANY of them moved, so the name never says all did.
    label: names.length === 2 ? names.join(" or ") : "any score evaluator",
    def: null,
    counts,
    rows,
    isPassFail: false,
    matchesOverall: false,
    deltas: new Map(
      compare.rows.flatMap(({ id }) => {
        const ds = scores.filter((x) => x.deltas.has(id));
        return ds.length
          ? [[id, ds.reduce((a, x) => a + x.deltas.get(id), 0) / ds.length]]
          : [];
      }),
    ),
    scopes: scores,
  };
}

/**
 * The Pass/fail evaluators a compare's worse rows are on, for the sentence
 * that counts those rows: `Short answer`, or `Judge or Short answer`. Null,
 * so the count stands without a name, when no one or two evaluators got worse
 * on exactly those rows (an errored try has no evaluator to name).
 * @param {object} matrix  R3 shape=matrix
 * @param {object} compare  runNumbers.compareRuns(...) over it
 */
export function worseEvaluatorsText(matrix, compare) {
  const worse = new Set(compare?.worseIds ?? []);
  if (!worse.size) return null;
  const on = evaluatorsOfMatrix(
    matrix,
    [],
    [compare.baseline.id, compare.candidate.id],
  )
    .map((def) => evaluatorScope(matrix, compare, def))
    .filter((scope) => scope.isPassFail && scope.rows.worse.length);
  const rows = new Set(on.flatMap((scope) => scope.rows.worse));
  const exact =
    rows.size === worse.size && [...rows].every((id) => worse.has(id));
  // An evaluator nothing names comes back as its bare id: never shown.
  const named = on.every((scope) => typeof scope.def === "object");
  return exact && named && on.length <= 2
    ? on.map((scope) => scope.label).join(" or ")
    : null;
}

/** One pair, with an overall success scope and an independent scope per evaluator. */
export function buildCompareSummary({
  matrix,
  baselineId,
  candidateId,
  evaluators = [],
  labels,
  noun = "row",
  candidateEnded = false,
}) {
  if (!matrix || !baselineId || !candidateId || baselineId === candidateId)
    return null;
  const hasRun = (id) =>
    Object.hasOwn(matrix.columns ?? {}, id) ||
    (matrix.rows ?? []).some((row) => row?.cells?.[id] != null);
  if (!hasRun(baselineId) || !hasRun(candidateId)) return null;
  const compare = withPairedCompare(
    compareRuns({
      matrix,
      baselineId,
      candidateId,
      labels,
      noun,
      candidateEnded,
    }),
    matrixPairedSuccess(matrix, baselineId, candidateId),
  );
  const changed = compare.rows
    .filter((r) => r.change === "better" || r.change === "worse")
    .map((r) => r.id);
  const counts = {
    improved: compare.better,
    regressed: compare.worse,
    unchanged: compare.same,
    notComparable: compare.notRun,
  };
  const overall = {
    label: "Overall success",
    counts,
    rows: { worse: compare.worseIds, better: compare.betterIds, changed },
  };
  const scopes = (evaluators ?? [])
    .filter(Boolean)
    .map((def) => evaluatorScope(matrix, compare, def));
  const passScopes = scopes.filter((scope) => scope.isPassFail);
  // Use the evaluator's name only when it is the only pass/fail evaluator
  // and the overall-success comparison agrees with it row for row. When
  // overall success compares no row (no evaluator has a pass/fail rule, so
  // every try's outcome is empty), the chips count the evaluator that does
  // compare rows (pass/fail first), so a score that fell beyond noise is
  // never `Worse (0)` beside a column line that counts it.
  const comparable = (scope) =>
    scope.counts.improved + scope.counts.regressed + scope.counts.unchanged > 0;
  const scoreScopes = scopes.filter(comparable);
  const fallbackScope = comparable(overall)
    ? null
    : passScopes.find(comparable) ??
      (scoreScopes.length > 1
        ? combinedScoreScope(scoreScopes, compare)
        : scoreScopes[0] ?? null);
  const countScope =
    passScopes.length === 1 && passScopes[0].matchesOverall
      ? passScopes[0]
      : fallbackScope ?? overall;
  const pair = `${compare.candidate.label} vs baseline ${compare.baseline.label}`;
  const range = noiseRangeOf(compare);
  // A score-only pair has no overall success to read a range from: its
  // confidence comes from the score deltas of the evaluator(s) counted.
  const scoreOnly = countScope.isPassFail === false;
  const scoreConfidence = scoreOnly
    ? scoreConfidenceOf([countScope.deltas])
    : null;
  const confidence = scoreConfidence
    ? { level: scoreConfidence.level, word: scoreConfidence.word }
    : confidenceOf(compare);
  // The range owns the decision, even if an older read's flag disagrees.
  compare.significant = confidence.level !== "noise";
  return {
    baselineId,
    candidateId,
    pair,
    scope: `${pair}, ${countScope.label}`,
    countScope,
    overall,
    counts: countScope.counts,
    perEvaluator: Object.fromEntries(
      scopes.map((s) => [idOf(s.def), s.counts]),
    ),
    evaluatorScopes: scopes,
    rows: countScope.rows,
    chipCounts: {
      regressed: countScope.counts.regressed,
      improved: countScope.counts.improved,
      changed: countScope.rows.changed.length,
    },
    deltaPts: compare.deltaPts,
    range,
    confidence,
    ...(scoreConfidence ? { scoreRange: scoreConfidence.range } : {}),
    dropBeyondNoise: !compare.partial && confidence.level === "drop",
    compare,
  };
}

export const countsLine = (c) =>
  c
    ? [
        `${c.improved} improved`,
        `${c.regressed} regressed`,
        `${c.unchanged} unchanged`,
        c.notComparable > 0 ? `${c.notComparable} not comparable` : null,
      ]
        .filter(Boolean)
        .join(" · ")
    : null;

/** The counts line for one evaluator on the selected pair. */
export function evaluatorCountsLine(summary, evalId) {
  return countsLine(summary?.perEvaluator?.[evalId]);
}

export function evaluatorScopeFor(summary, def, run) {
  if (!summary || !def || run?.run_id !== summary.candidateId) return null;
  const keys = evalKeys(def, run.run_id);
  return (
    summary.evaluatorScopes.find((scope) =>
      evalKeys(scope.def, run.run_id).some((k) => matchesKey(keys, k)),
    ) ?? null
  );
}

/** Name the scope of the Worse count without changing its row set. */
export function withWorseScope(verdict, label, anyEval) {
  if (!verdict || !label) return verdict;
  const named = (parts) =>
    parts.flatMap((p) => {
      const count = p?.k === "worse" && /^worse (\d+)$/.exec(p.text)?.[1];
      return count
        ? [
            { ...p, text: `worse on ${label} ${count}` },
            ...(Number.isFinite(anyEval)
              ? [{ t: "text", text: ` · on any eval ${anyEval}` }]
              : []),
          ]
        : [p];
    });
  const parts = Array.isArray(verdict.parts) ? named(verdict.parts) : null;
  return {
    ...verdict,
    ...(parts ? { parts, sentence: parts.map((p) => p.text).join("") } : {}),
    ...(Array.isArray(verdict.counts) ? { counts: named(verdict.counts) } : {}),
  };
}

const MINUS = "\u2212";
const signedPts = (v) => {
  const r = Math.round(v);
  return r > 0 ? `+${r}` : r < 0 ? `${MINUS}${Math.abs(r)}` : "0";
};

/** One sentence for the selected pair, based on the available success evidence. */
export function pairSignificanceText({ summary, runCount, baselineId } = {}) {
  if (summary?.compare?.partial)
    return "Confidence is available when scoring finishes.";
  const r = summary?.range;
  if (r)
    return `Confidence: ${summary.confidence.word} (95% range ${signedPts(r.lo)} to ${signedPts(r.hi)} pts).`;
  const sr = summary?.scoreRange;
  if (sr && sr.n >= 2)
    return `Confidence: ${summary.confidence.word} (95% range ${signedPts(sr.lo * 100)} to ${signedPts(sr.hi * 100)} pts of score).`;
  if (summary)
    return "Confidence needs scored pass/fail results from both runs on the same rows.";
  if (runCount != null && runCount < 2)
    return "Confidence needs two runs to compare.";
  if (!baselineId || baselineId === "none")
    return "Confidence needs a baseline run.";
  return "Confidence needs paired results.";
}

/** The note under the Summary cards; ranking is separate from significance. */
export function summaryNoteText({ canRank, uncertaintyOff, ...pair } = {}) {
  const rank = canRank
    ? " Choose winner ranks the runs by the weights you set."
    : "";
  const note =
    pair.summary || pair.runCount != null
      ? pairSignificanceText(pair)
      : `${uncertaintyOff ? "Differences are shown without confidence intervals or significance. " : ""}A difference describes these results; it does not pick a winner.`;
  return `${note}${rank}`;
}

/** Replace the generic verdict confidence with the selected pair's sentence. */
export function withSummaryConfidence(verdict, summary) {
  const parts = verdict?.parts;
  if (!summary || !Array.isArray(parts)) return verdict;
  const text = pairSignificanceText({ summary });
  const at = parts.findIndex((p) => p?.t === "term" && p.k === "confidence");
  let next;
  if (at < 0) {
    next = [...parts, { t: "text", text: `. ${text}` }];
  } else if (summary.range && !summary.compare?.partial) {
    next = parts.map((p, i) =>
      i === at + 1 ? { ...p, text: text.slice(parts[at].text.length) } : p,
    );
  } else {
    next = [...parts.slice(0, at), { t: "text", text }, ...parts.slice(at + 2)];
  }
  return {
    ...verdict,
    range: summary.compare?.partial ? null : summary.range,
    parts: next,
    sentence: next.map((p) => p.text).join(""),
  };
}

/** The compare page's one summary, for the tabs below it (null elsewhere). */
export const CompareSummaryContext = createContext(null);
export const useCompareSummary = () => useContext(CompareSummaryContext);
