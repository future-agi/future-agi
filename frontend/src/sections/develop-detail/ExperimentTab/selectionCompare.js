// Step 24: what the run list compares for the ticked runs. The selection
// bar, the toolbar's Compare (and `C`) and the selection banner all read
// this one call, so they name the same baseline, candidate and runs as the
// compare page they open (compareSelection → planCompare).
import { inCreatedOrder } from "src/sections/common/Runs/runColors";
import { compareSelection } from "./leaderboardModel";
import { pickHeadline } from "./leaderboardHeadline";

/**
 * compareSelection for the ticked runs, oldest first, with the dataset's
 * pinned baseline and the headline's candidate as the preferred roles.
 * @param {object[]} selected  the ticked run objects
 * @param {{baselineId?: string|null, pinnedId?: string|null,
 *   allRuns?: object[], baselineRun?: object|null}} opts
 */
export function selectionCompare(
  selected,
  { baselineId = null, pinnedId = null, allRuns = [], baselineRun = null } = {},
) {
  const id = baselineId ?? baselineRun?.run_id ?? null;
  const base =
    (id ? (allRuns ?? []).find((r) => r.run_id === id) : null) ?? baselineRun;
  return compareSelection(inCreatedOrder(selected), id, {
    pinnedId,
    candId: pickHeadline(allRuns ?? [], base)?.candidate?.run_id,
  });
}
