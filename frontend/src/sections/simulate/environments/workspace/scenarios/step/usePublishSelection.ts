import { useEffect } from "react";
import {
  clearScenarioSelection,
  publishScenarioSelection,
} from "../../../buildEnvironment/console/scenarioSelectionBus";
import type { ScenarioRow, ScenarioSelection } from "./scenariosStep.types";

// Mirror the predicate selection into the workspace builder chat. include-mode
// names the picked rows; all-mode can't enumerate the match cheaply, so it
// publishes just the count and the chip reads "all N matching". Keyed on a
// signature so it only fires on a real change.
export default function usePublishSelection(
  sel: ScenarioSelection,
  selSig: string,
  selected: ScenarioRow[],
) {
  useEffect(() => {
    if (sel.count === 0) {
      clearScenarioSelection();
      return;
    }
    if (sel.mode === "all") {
      publishScenarioSelection({
        ids: [],
        rows: [],
        count: sel.count,
        all: true,
      });
    } else {
      const rows = selected.filter((s) => sel.idList.includes(s.id));
      publishScenarioSelection({ ids: sel.idList, rows, count: sel.count });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selSig]);
  // Clear the bus on unmount so navigating off the tab doesn't leave a stale
  // "N selected" chip hanging in the chat.
  useEffect(() => () => clearScenarioSelection(), []);
}
