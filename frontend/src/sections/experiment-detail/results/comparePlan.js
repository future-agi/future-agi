import { fmtCount } from "src/sections/common/format/fmt";
import { runIdsInCreatedOrder } from "src/sections/common/Runs/runColors";
import { comparisonKeyOf, planCompare } from "../matrix/comparableRuns";
import { pageCandidate } from "./pageCandidate";

/**
 * The plan both the run list and Compare use. The list prefers its pinned/view
 * baseline in a tie; a row-aligned link can name a smaller group, but only
 * with a partner. Summary can also read shared evaluations across groups.
 * Keep all linked ids as well as the ones shown, so the count, left-out notice,
 * and the option to switch to another group survive opening or sharing a link.
 */
export function resolveComparePlan(
  ids,
  {
    runs = [],
    preferredBaselineId = null,
    requestedBaselineId = null,
    requestedCandidateId = null,
    allowNone = false,
    allowSharedEvaluations = false,
  } = {},
) {
  const byId = new Map(runs.filter((r) => r?.run_id).map((r) => [r.run_id, r]));
  const pickedIds = [...new Set((ids ?? []).filter(Boolean))];
  const ordered = runIdsInCreatedOrder(pickedIds, [...byId.values()]);
  const known = ordered.map((id) => byId.get(id)).filter(Boolean);
  const groupSizes = new Map();
  known.forEach((run) => {
    const key = comparisonKeyOf(run);
    groupSizes.set(key, (groupSizes.get(key) ?? 0) + 1);
  });
  const hasPartner = (run) => groupSizes.get(comparisonKeyOf(run)) > 1;
  const requested = byId.get(requestedBaselineId);
  const noBaseline = allowNone && requestedBaselineId === "none";
  const keepBaseline =
    ordered.includes(requestedBaselineId) && requested && hasPartner(requested);
  const plan = planCompare(
    known,
    noBaseline
      ? null
      : keepBaseline
        ? requestedBaselineId
        : preferredBaselineId,
    { keepBaseline: Boolean(keepBaseline) },
  );

  // Runs missing from the catalog stay in the read, as with comparableRunIds:
  // only the server can tell whether they fit. An unknown explicit baseline
  // also stays unless we already know of a group that can compare.
  const requestedUnknown = ordered.includes(requestedBaselineId) && !requested;
  const alignedAnchor =
    requestedUnknown && plan.runIds.length < 2
      ? requestedBaselineId
      : plan.baselineId ??
        (ordered.includes(preferredBaselineId)
          ? preferredBaselineId
          : ordered[0] ?? null);
  // Summary can show per-run means without a baseline or when an explicit
  // pair has no row-aligned deltas. Other callers still use the aligned group.
  const sharedEvaluations =
    allowSharedEvaluations &&
    (noBaseline ||
      (ordered.includes(requestedBaselineId) &&
        (requestedBaselineId !== alignedAnchor ||
          (!keepBaseline && plan.leftOut.length > 0))) ||
      plan.leftOut.includes(requestedCandidateId));
  const anchorId =
    sharedEvaluations && ordered.includes(requestedBaselineId)
      ? requestedBaselineId
      : alignedAnchor;
  const baselineId = noBaseline ? "none" : anchorId;
  const linkedIds =
    anchorId && !noBaseline
      ? [anchorId, ...ordered.filter((id) => id !== anchorId)]
      : ordered;
  const leftOut = sharedEvaluations ? [] : plan.leftOut;
  const shownIds = linkedIds.filter((id) => !leftOut.includes(id));
  const countText = leftOut.length
    ? `${shownIds.length} of ${fmtCount(linkedIds.length, "run")} compared`
    : fmtCount(linkedIds.length, "run");

  const candidateFor = ({ cand, fallback, newest = false } = {}) => {
    const baseline = noBaseline ? null : baselineId;
    if (newest) {
      const candidates = ordered.filter(
        (id) => id !== baseline && shownIds.includes(id),
      );
      return candidates.includes(cand) ? cand : candidates.at(-1) ?? null;
    }
    return pageCandidate({
      runs: known,
      runIds: shownIds,
      baselineId: baseline,
      cand,
      fallback,
    }).id;
  };

  return {
    baselineId,
    candidateFor,
    linkedIds,
    shownIds,
    leftOut,
    reason: sharedEvaluations ? null : plan.reason,
    countText,
    sharedEvaluations,
    // Don't disable choices while a linked run's set-up is unknown.
    unpairedIds:
      !sharedEvaluations && known.length === ordered.length
        ? known.filter((r) => !hasPartner(r)).map((r) => r.run_id)
        : [],
  };
}
