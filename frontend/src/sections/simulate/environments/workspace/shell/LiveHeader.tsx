import { useEffect, useState, type ComponentProps } from "react";

import { subscribeScenarioSelection } from "../../buildEnvironment/console/scenarioSelectionBus";
import WorkspaceHeader from "../WorkspaceHeader";

interface ScenarioSelection {
  ids: string[];
  count?: number;
}

// The header yields its primary Run to the Scenarios tab's selection bar while
// rows are checked. Only that yes or no is kept, so ticking a second row does
// not render the header. The bus fires the current value on subscribe.
function useSelectionActive() {
  const [active, setActive] = useState(false);
  useEffect(
    () =>
      subscribeScenarioSelection(({ ids, count }: ScenarioSelection) =>
        setActive((count ?? ids.length) > 0),
      ),
    [],
  );
  return active;
}

/** The workspace header over the tabs. Takes WorkspaceHeader's props. */
export default function LiveHeader(
  props: Omit<ComponentProps<typeof WorkspaceHeader>, "selectionActive">,
) {
  const selectionActive = useSelectionActive();
  return <WorkspaceHeader {...props} selectionActive={selectionActive} />;
}
