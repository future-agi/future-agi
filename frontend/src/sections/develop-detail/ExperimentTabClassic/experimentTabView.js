import { useCallback } from "react";
import { endpoints } from "src/utils/axios";
import { isPrototypeMode } from "src/utils/prototype";
import { useLayoutPrefs } from "src/sections/common/ux/oneview/layoutPrefs";
import { useExperimentSurface } from "src/sections/experiment-detail-classic/experimentsBasic";
import { isDevelopEndpointOffered } from "../DataTab/dataAccessGate";

// Which body the dataset's Experiments tab shows, for its header and its body
// alike:
//   hidden     nothing (the launch switch hides the tab)
//   classic    the experiments list alone
//   list       the experiments list, with an entry to the runs view
//   runs       the runs view, with a way back to the list
//   prototype  the runs view alone
//
// The list is what everyone starts on: it has every experiment with its
// status, date, Rerun, Stop and Delete. The runs view cannot replace it (runs
// that were not recorded are not in it, and an experiment of several runs has
// no Edit or Delete of its own there), so a person opens it beside the list.
// The choice is that person's, for all datasets, in the layout prefs
// (`fa.layout.<userId>.experiments-tab`).
export const EXPERIMENT_TAB_SURFACE = "experiments-tab";

export const EXPERIMENT_TAB_VIEW_COPY = Object.freeze({
  open: "Open the runs view",
  openLine:
    "Every recorded run of this dataset in one table, with charts, a baseline, comparison and the score trend.",
  back: "Back to the experiments list",
  backLine:
    "The list has every experiment of this dataset, also those run without recording.",
});

/** @returns {[shown: string, setView: (view: "runs"|"list") => void]} */
export function useExperimentTabView() {
  const surface = useExperimentSurface();
  const [prefs, patch] = useLayoutPrefs(EXPERIMENT_TAB_SURFACE);
  const setView = useCallback(
    (view) => patch({ extras: { view: view === "runs" ? "runs" : undefined } }),
    [patch],
  );
  const runsServed = isDevelopEndpointOffered(
    endpoints?.develop?.datasetRuns?.list,
  );
  let shown = prefs.extras?.view === "runs" ? "runs" : "list";
  if (surface === "hidden") shown = "hidden";
  else if (surface === "classic" || !runsServed) shown = "classic";
  else if (isPrototypeMode()) shown = "prototype";
  return [shown, setView];
}
