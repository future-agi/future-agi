import {
  humanizeKey,
  isBareId,
  metricTitle,
  UNKNOWN_EVALUATOR,
} from "src/sections/common/Leaderboards/metricDisplay";

// The Matrix reads only runs the results endpoint can line up row by row:
// runs that share one dataset version, trial plan and evaluators (the run
// record's `comparison_group`). Any other mix is refused ("mixed comparison
// is not supported"). The experiment page reads its newest such group (Run
// history, ExperimentRunHistory); the compare page keeps the baseline's
// group and names the runs it leaves out; the lineage ribbon's hop numbers
// read the runs of its path that line up. Pure.

/**
 * The group a run lines up in: its `comparison_group`; a record from before
 * the field keeps the old single group, and a run whose plan is unavailable
 * (null) stands alone. Run history (useExperimentRunHistory) groups runs
 * with it too.
 */
export const comparisonKeyOf = (run) =>
  run.comparison_group === undefined
    ? "legacy"
    : run.comparison_group ?? `run:${run.run_id}`;

/** Keep the requested or pinned baseline if it can line up with a peer.
 * Otherwise try the first selected run that can. If the catalog is missing
 * a run, keep the preferred baseline and let the server decide as before.
 */
export function matrixBaselineIds(runIds, runs) {
  const byId = new Map((runs ?? []).map((run) => [run.run_id, run]));
  const selected = runIds.map((id) => byId.get(id));
  if (selected.some((run) => !run)) return null;
  const readable = selected.filter((run) => run.comparison_group !== null);
  const paired = readable.filter((run) =>
    readable.some(
      (peer) => peer !== run && comparisonKeyOf(peer) === comparisonKeyOf(run),
    ),
  );
  return (paired.length ? paired : readable).map((run) => run.run_id);
}

export function matrixCompareBaseline(runIds, preferred, runs) {
  const eligible = matrixBaselineIds(runIds, runs);
  if (!eligible) return preferred;
  return eligible.includes(preferred) ? preferred : eligible[0] ?? null;
}

/**
 * The runs of `runIds` that line up with the baseline (planCompare, with
 * the baseline kept when it has a record; else the group most of them
 * share), in their order, and the runs left out. A run with no record
 * stays: only the server can tell, so its read decides.
 * @param {string[]} runIds
 * @param {{baselineId?: string|null, runs?: object[]}} opts  run records
 *   with `run_id` and `comparison_group` (R1 or the experiment's runs)
 * @returns {{runIds: string[], left: string[]}}
 */
export function comparableRunIds(runIds, { baselineId, runs } = {}) {
  const ids = runIds ?? [];
  const byId = new Map(
    (runs ?? []).filter((r) => r?.run_id).map((r) => [r.run_id, r]),
  );
  const known = ids.filter((id) => byId.has(id)).map((id) => byId.get(id));
  if (!known.length) return { runIds: ids, left: [] };
  const { leftOut: left } = planCompare(known, baselineId, {
    keepBaseline: true,
  });
  return { runIds: ids.filter((id) => !left.includes(id)), left };
}

/**
 * The runs of `runs` that don't line up with the runs shown: not among
 * them, and in another group than the first of them. [] when the first of
 * them has no record.
 * @param {string[]} shownIds
 * @param {object[]} runs  run records with `run_id` and `comparison_group`
 * @returns {string[]}
 */
export function otherGroupIds(shownIds, runs) {
  const ids = shownIds ?? [];
  const list = (runs ?? []).filter((r) => r?.run_id);
  const first = list.find((r) => r.run_id === ids[0]);
  if (!first) return [];
  const key = comparisonKeyOf(first);
  return list
    .filter((r) => !ids.includes(r.run_id) && comparisonKeyOf(r) !== key)
    .map((r) => r.run_id);
}

const listOf = (names) =>
  names.length < 2
    ? names.join("")
    : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;

/**
 * One plain line when runs are left out of the matrix, naming the runs it
 * shows; null when none is left out.
 * `Showing #2 and #3. #1 is left out: it uses a different dataset version,
 * trial plan or evaluators.`
 * @param {string[]} runIds  the runs asked for, in order
 * @param {string[]} left  the runs left out
 * @param {(id: string) => string} labelOf
 */
export function leftOutLine(runIds, left, labelOf) {
  if (!left?.length) return null;
  const name = (id) => labelOf(id) || "a run";
  const shown = (runIds ?? []).filter((id) => !left.includes(id));
  if (shown.length < 2)
    return `${listOf(
      (runIds ?? []).map(name),
    )} can't be lined up row by row: they use different dataset versions, trial plans or evaluators. Pick runs that share all three.`;
  const one = left.length === 1;
  return `Showing ${listOf(shown.map(name))}. ${listOf(left.map(name))} ${
    one ? "is" : "are"
  } left out: ${
    one
      ? "it uses a different dataset version, trial plan or evaluators."
      : "they use a different dataset version, trial plan or evaluators."
  }`;
}

const createdMs = (run) => {
  const t = Date.parse(run?.created_at ?? "");
  return Number.isFinite(t) ? t : Infinity;
};

const runName = (run) => run?.label || run?.name || "a run";

/**
 * Group the run records for resolveComparePlan and comparableRunIds. The
 * baseline is a run of the group that lines up with the most picked runs;
 * between groups as large, the one holding `preferredBaselineId` (the
 * pinned or view baseline), else the one holding the oldest run. Inside
 * the chosen group the preferred run, else its oldest run, is the
 * baseline. `runIds`: the baseline, then the other runs of its group in
 * the order they were picked. `reason`: one plain line when runs are left
 * out, or when no two picked runs line up; null otherwise. With
 * `keepBaseline` the preferred run stays the baseline whatever the size of
 * its group; resolveComparePlan only sets it for a baseline with a partner.
 * @param {object[]} pickedRuns  run records with `run_id`, `created_at`
 *   and `comparison_group`
 * @param {string|null} [preferredBaselineId]
 * @param {{keepBaseline?: boolean}} [opts]
 * @returns {{baselineId: string|null, runIds: string[], leftOut: string[],
 *   reason: string|null}}
 */
export function planCompare(
  pickedRuns,
  preferredBaselineId = null,
  { keepBaseline = false } = {},
) {
  const runs = (pickedRuns ?? []).filter((r) => r?.run_id);
  if (!runs.length)
    return { baselineId: null, runIds: [], leftOut: [], reason: null };
  const groups = new Map();
  runs.forEach((r) => {
    const key = comparisonKeyOf(r);
    groups.set(key, [...(groups.get(key) ?? []), r]);
  });
  const oldestOf = (list) =>
    list.reduce((a, b) => (createdMs(b) < createdMs(a) ? b : a));
  const largest = Math.max(...[...groups.values()].map((g) => g.length));
  const tied = [...groups.values()].filter((g) => g.length === largest);
  const readable = tied.filter((group) => group[0].comparison_group !== null);
  // When none line up, prefer a singleton that Matrix can still read over a
  // run whose immutable plan is explicitly unavailable.
  const eligible = readable.length ? readable : tied;
  const holdsPreferred = (g) => g.some((r) => r.run_id === preferredBaselineId);
  const group =
    (keepBaseline ? [...groups.values()].find(holdsPreferred) : null) ??
    eligible.find(holdsPreferred) ??
    eligible.reduce((a, b) =>
      createdMs(oldestOf(b)) < createdMs(oldestOf(a)) ? b : a,
    );
  const base =
    group.find((r) => r.run_id === preferredBaselineId) ?? oldestOf(group);
  const inGroup = new Set(group.map((r) => r.run_id));
  const runIds = [
    base.run_id,
    ...runs
      .filter((r) => inGroup.has(r.run_id) && r.run_id !== base.run_id)
      .map((r) => r.run_id),
  ];
  const left = runs.filter((r) => !inGroup.has(r.run_id));
  const leftOut = left.map((r) => r.run_id);
  const baseName = `baseline ${runName(base)}`;
  let reason = null;
  if (runIds.length < 2 && left.length)
    reason = `No two of these runs line up row by row: ${runName(
      left[0],
    )} can't be compared with ${runName(base)} because ${differsWords(
      left[0],
      base,
      runName(base),
    )}. Pick runs that share a dataset version, trials and evaluators.`;
  else if (left.length)
    reason =
      left.length === 1
        ? `${runName(left[0])} is left out because it doesn't line up with ${baseName}: ${differsWords(left[0], base, baseName)}.`
        : `${listOf(left.map(runName))} are left out because they don't line up with ${baseName}: another dataset version, trials or evaluators.`;
  return { baselineId: base.run_id, runIds, leftOut, reason };
}

/**
 * True when one results read can compare the run records: one run, or runs
 * whose records each name their `comparison_group` and share it
 * (comparisonKeyOf). A record without the field proves nothing, so such
 * runs never open together; Run history still lists them as one group.
 * @param {object[]} runs  run records with `run_id` and `comparison_group`
 */
export const inOneComparisonGroup = (runs) => {
  const records = runs ?? [];
  return (
    records.length < 2 ||
    (records.every((run) => run.comparison_group !== undefined) &&
      new Set(records.map(comparisonKeyOf)).size < 2)
  );
};

/** True when a run record does not name its `comparison_group`. */
export const groupUnnamed = (runs) =>
  (runs ?? []).some((run) => run.comparison_group === undefined);

/**
 * The line shown where runs picked to open together can't be checked: their
 * catalog could not be read, does not list one of them, or does not name a
 * run's comparison group.
 */
export const COMPARE_CHECK_FAILED =
  "Couldn't check whether these runs can be compared.";

/**
 * The line shown where runs picked to open together don't line up, naming
 * them in the order they were picked:
 * `Runs #1 and #3 can't be compared side by side because their set-ups differ.`
 * @param {string[]} names
 */
export const setUpsDifferLine = (names) =>
  `Runs ${listOf(
    names.map((name) => name || "a run"),
  )} can't be compared side by side because their set-ups differ.`;

/**
 * True when the run records are known not to line up: each names its
 * `comparison_group` and they don't share one. The results read refuses
 * them (409, mixed runs), so it is not sent.
 * @param {object[]} runs
 */
export const knownApart = (runs) =>
  !groupUnnamed(runs) && !inOneComparisonGroup(runs);

const snapshotsDiffer = (a, b) => {
  const [x, y] = [a.dataset_version, b.dataset_version];
  if (!x?.id || !y?.id || x.id === y.id) return false;
  return !x.content_hash || x.content_hash !== y.content_hash;
};
const plansDiffer = (a, b) => {
  const [x, y] = [a.progress?.trial_total, b.progress?.trial_total];
  return Number.isFinite(x) && Number.isFinite(y) && x !== y;
};

/**
 * True when the analysis read is known to refuse the runs together (409):
 * they ran other dataset versions, or planned another number of tries, as a
 * fix run on some of the rows did. Runs that differ only in evaluators stay:
 * that read compares the evaluators they share (`knownApart` is stricter).
 * A run whose `comparison_group` is absent or null is the server's to judge.
 * @param {object[]} runs  run records (R1 or the experiment's runs)
 */
export const refusedTogether = (runs) => {
  const [first, ...others] = runs ?? [];
  return (
    others.length > 0 &&
    runs.every((run) => run.comparison_group != null) &&
    others.some((run) => snapshotsDiffer(run, first) || plansDiffer(run, first))
  );
};

/**
 * The picked runs by the group they line up in (comparisonKeyOf), the
 * biggest group first (ties: the order picked), each in the order picked;
 * null unless they are known not to line up (knownApart).
 * @param {object[]} runs  run records
 * @returns {object[][]|null}
 */
export function selectionGroups(runs) {
  const records = (runs ?? []).filter((r) => r?.run_id);
  if (records.length < 2 || !knownApart(records)) return null;
  const groups = new Map();
  records.forEach((run) => {
    const key = comparisonKeyOf(run);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(run);
  });
  return [...groups.values()].sort((a, b) => b.length - a.length);
}

const SET_UP = "dataset version, trial plan or evaluators";

/**
 * One plain line saying which of the picked runs can be compared together;
 * null when they all line up or that can't be told (selectionGroups).
 * `#5, #4 and #3 can be compared together; #2 and #1 use a different
 * dataset version, trial plan or evaluators.`
 * @param {object[]} runs  run records with `label`
 */
export function selectionGroupsLine(runs) {
  const groups = selectionGroups(runs);
  if (!groups) return null;
  const names = (group) => listOf(group.map((r) => r.label || "a run"));
  const verb = (group, one, many) => (group.length === 1 ? one : many);
  const [first, ...rest] = groups;
  if (first.length < 2)
    return `${names(groups.flat())} can't be compared together: each uses a different ${SET_UP}.`;
  if (rest.length === 1)
    return `${names(first)} can be compared together; ${names(rest[0])} ${verb(
      rest[0],
      "uses",
      "use",
    )} a different ${SET_UP}.`;
  const singles = groups.filter((g) => g.length === 1).flat();
  const together = groups
    .filter((g) => g.length > 1)
    .map(names)
    .join("; ");
  return `Can be compared together: ${together}.${
    singles.length
      ? ` ${names(singles)} ${verb(singles, "uses", "each use")} a ${SET_UP} of ${verb(singles, "its", "their")} own.`
      : ""
  }`;
}

const evalsOf = (run, metricDefOf) => {
  const evals =
    (metricDefOf ? run?.eval_versions : null) ??
    run?.evals ??
    run?.config?.evals;
  if (!Array.isArray(evals)) return null;
  const byKey = new Map();
  for (const evaluator of evals) {
    const id = evaluator?.metric_id ?? evaluator?.id;
    if (!id) continue;
    const def = metricDefOf?.(run.run_id, id);
    byKey.set(def?.key ?? id, {
      ...evaluator,
      def,
      id,
      version: evaluator.evaluator_version_id ?? evaluator.version,
    });
  }
  return byKey;
};
const evaluatorName = (e) => {
  if (e.def && (e.def.name || e.def.label)) {
    const title = metricTitle(e.def);
    if (title !== UNKNOWN_EVALUATOR) return title;
  }
  return (
    [e.display_name, e.label, e.name].find((name) => name && !isBareId(name)) ||
    (!isBareId(e.id) && humanizeKey(e.id))
  );
};

function setupDifferences(run, baseline, baselineName, metricDefOf) {
  const attributes = [];
  const details = [];
  const version = run?.dataset_version?.number;
  const baseVersion = baseline?.dataset_version?.number;
  const runHash = run?.dataset_version?.content_hash || null;
  const baseHash = baseline?.dataset_version?.content_hash || null;
  const sameContent = Boolean(runHash && baseHash && runHash === baseHash);
  if (
    version != null &&
    baseVersion != null &&
    version !== baseVersion &&
    !sameContent
  ) {
    attributes.push("dataset version");
    details.push(
      `it ran on dataset v${version} and ${baselineName} on v${baseVersion}`,
    );
  }
  const trials = run?.trials;
  const baseTrials = baseline?.trials;
  if (
    Number.isFinite(trials) &&
    Number.isFinite(baseTrials) &&
    trials !== baseTrials
  ) {
    attributes.push("trials");
    details.push(
      `it ran ${trials} ${trials === 1 ? "trial" : "trials"} per row and ${baselineName} ran ${baseTrials}`,
    );
  }
  const own = evalsOf(run, metricDefOf);
  const base = evalsOf(baseline, metricDefOf);
  if (own && base) {
    const added = [...own].filter(([key]) => !base.has(key));
    const removed = [...base].filter(([key]) => !own.has(key));
    const versionChanged = [...own].some(
      ([key, e]) =>
        base.has(key) &&
        (e.version ?? null) !== (base.get(key).version ?? null),
    );
    if (added.length || removed.length || versionChanged) {
      attributes.push("evaluators");
      const names = [
        ...added
          .map(([, e]) => evaluatorName(e))
          .filter(Boolean)
          .map((name) => `+${name}`),
        ...removed
          .map(([, e]) => evaluatorName(e))
          .filter(Boolean)
          .map((name) => `−${name}`),
      ];
      details.push(
        `it uses different evaluators than ${baselineName}${names.length ? ` (${names.join(", ")})` : ""}`,
      );
    }
  }
  return {
    attributes,
    words:
      listOf(details) ||
      "it uses a different dataset version, trials or evaluators",
  };
}

export const differsWords = (run, baseline, baselineName = "the baseline") =>
  setupDifferences(run, baseline, baselineName).words;

/** Name the shown runs and explain how each left-out run differs. */
export function lineUpLine({
  shownIds = [],
  leftIds = [],
  records = [],
  metricDefs = [],
  baselineId,
  candidateId,
  labelOf,
  scope,
  alone = "show",
}) {
  const shown = shownIds;
  const left = leftIds;
  if (!left.length) return null;
  const byId = new Map(records.map((run) => [run.run_id, run]));
  const absolute = baselineId === "none";
  const anchorId = baselineId && !absolute ? baselineId : shown[0];
  const defsByKey = new Map();
  const defsByRun = new Map();
  for (const def of metricDefs) {
    if (!def?.key) continue;
    defsByKey.set(def.key.replace(/^eval:/, ""), def);
    for (const [runId, localId] of Object.entries(def.local_metric_ids ?? {})) {
      if (!defsByRun.has(runId)) defsByRun.set(runId, new Map());
      defsByRun.get(runId).set(localId, def);
    }
  }
  // R1 maps snapshot-local metric IDs to comparable evaluator keys.
  const metricDefOf = (runId, id) =>
    defsByRun.get(runId)?.get(id) ?? defsByKey.get(id);
  const label = (id) => labelOf?.(id) || runName(byId.get(id));
  const role = (id) =>
    id === baselineId ? "baseline" : id === candidateId ? "candidate" : "run";
  const inName = (id) => `${role(id)} ${label(id)}`;
  const baseline = byId.get(anchorId);
  const attributes = [];
  const leftText = left
    .map((id) => {
      const { words, attributes: changed } = setupDifferences(
        byId.get(id),
        baseline,
        absolute ? `run ${label(anchorId)}` : "the baseline",
        metricDefOf,
      );
      changed.forEach((name) => {
        if (!attributes.includes(name)) attributes.push(name);
      });
      const name = inName(id);
      return `${name[0].toUpperCase()}${name.slice(1)} is left out: ${words}.`;
    })
    .join(" ");
  const groups = new Map();
  left
    .filter((id) => byId.get(id)?.comparison_group != null)
    .forEach((id) => {
      const key = comparisonKeyOf(byId.get(id));
      groups.set(key, [...(groups.get(key) ?? []), id]);
    });
  const together = [...groups.values()].find((ids) => ids.length >= 2);
  const regroup = together
    ? { baselineId: together[0], runIds: together, labels: together.map(label) }
    : null;
  let text;
  // Step 24: the Compare runs page says it once, above every tab (Summary,
  // Matrix and Data read the same runs), so the line names the page's pair
  // rule instead of one tab's rows.
  if (scope === "page" && absolute)
    text = `Summary shows absolute values for ${listOf(
      shown.map(inName),
    )}, without a baseline. ${leftText}`;
  else if (scope === "page")
    text =
      shown.length >= 2
        ? `Summary, Matrix and Data compare ${listOf(
            shown.map(inName),
          )}, the runs that line up with the baseline row by row. ${leftText}`
        : shown.length === 1
          ? `No other selected run lines up with ${inName(
              shown[0],
            )} row by row. Matrix needs two runs that line up. ${leftText} ${
              regroup
                ? `To compare ${listOf(regroup.labels)}, pick ${regroup.labels[0]} as the baseline.`
                : `Add a run with the same dataset version, trials and evaluators as ${inName(
                    shown[0],
                  )} to compare it.`
            }`
          : `${leftText} Add a run with the same dataset version, trials and evaluators as ${inName(
              anchorId,
            )} to compare it.`;
  else if (shown.length >= 2)
    text = `Showing the rows that line up for ${listOf(
      shown.map(inName),
    )}. ${leftText}`;
  else if (shown.length === 1 && alone === "show")
    text = `Showing the rows of ${inName(shown[0])} on its own. ${leftText}`;
  else if (shown.length === 1)
    text = `${leftText} Pick another run that lines up with ${inName(
      shown[0],
    )}: the same dataset version, trials and evaluators.`;
  else
    text = `${leftText} Pick at least 2 runs that share a dataset version, trials and evaluators.`;
  return { text, attributes, regroup };
}
