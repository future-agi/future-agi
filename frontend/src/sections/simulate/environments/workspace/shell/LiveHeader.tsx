import { useEffect, useState, type ComponentProps } from "react";

import { subscribeScenarioSelection } from "../../buildEnvironment/console/scenarioSelectionBus";
import WorkspaceHeader from "../WorkspaceHeader";

interface ScenarioSelection {
  ids: string[];
  rows: object[];
  count?: number;
  all: boolean;
}

// Mirror the module-level scenario selection into component state so the header
// yields its primary Run to the Scenarios tab's selection bar while rows are
// checked (selectionActive). The bus fires the current value on subscribe.
function useScenarioSelection() {
  const [selection, setSelection] = useState<ScenarioSelection>({
    ids: [],
    rows: [],
    count: 0,
    all: false,
  });
  useEffect(() => subscribeScenarioSelection(setSelection), []);
  return selection;
}

/** The workspace header over the tabs. Takes WorkspaceHeader's props. */
export default function LiveHeader(
  props: Omit<ComponentProps<typeof WorkspaceHeader>, "selectionActive">,
) {
  const selection = useScenarioSelection();
  // A scenario selection on the Scenarios tab owns the primary Run — the header
  // yields its Run/Repeats while one is active ("one primary at a time").
  const selectionActive = (selection.count ?? selection.ids.length) > 0;
  return <WorkspaceHeader {...props} selectionActive={selectionActive} />;
}
