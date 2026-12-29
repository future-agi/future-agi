import { useCallback, useMemo, useState } from "react";
import { CLOSED_GROUP_VIEW } from "./traceTable.constants";
import type { GroupView, SetGroupView, TraceGroup } from "./traceTable.types";

const CLOSED: GroupView = CLOSED_GROUP_VIEW;

interface GroupState {
  all: boolean;
  expandedByAxis: Record<string, Set<string>>;
}

// Which groups are open lives here, not in the table: a filter's loading
// and empty states unmount the table, and its own state would go with it,
// folding every group back up. Labels differ per axis, so each axis keeps
// its own opened set and a change under one never touches another; Expand
// all carries over. Calls handed over from a diagnosis issue start open: the
// user came to see those rows, not the groups folded over them.
export default function useTraceGroupView(
  groupBy: string,
  handedOver: boolean,
) {
  const [groupState, setGroupState] = useState<GroupState>({
    all: handedOver,
    expandedByAxis: {},
  });
  // Whether Expand all is still the hand-off's, so dismissing its chip may end
  // it. Once the user works the toggle, Expand all is theirs.
  const [handoffExpanded, setHandoffExpanded] = useState(handedOver);

  const groupView = useMemo<GroupView>(
    () => ({
      all: groupState.all,
      expanded: groupState.expandedByAxis[groupBy] ?? CLOSED.expanded,
    }),
    [groupState, groupBy],
  );
  const setGroupView = useCallback<SetGroupView>(
    (update) =>
      setGroupState((prev) => {
        const current = {
          all: prev.all,
          expanded: prev.expandedByAxis[groupBy] ?? CLOSED.expanded,
        };
        const next = typeof update === "function" ? update(current) : update;
        // Collapse all closes every axis, not just the one on screen.
        if (next === CLOSED) return { all: false, expandedByAxis: {} };
        return {
          all: next.all,
          expandedByAxis: { ...prev.expandedByAxis, [groupBy]: next.expanded },
        };
      }),
    [groupBy],
  );

  const expandAll = (groups: TraceGroup[]) => {
    setHandoffExpanded(false);
    setGroupView((prev) => ({
      all: true,
      expanded: new Set([...prev.expanded, ...groups.map((g) => g.label)]),
    }));
  };
  const collapseAll = () => {
    setHandoffExpanded(false);
    setGroupView(CLOSED);
  };
  // Leaving the affected calls: the groups of those calls the user saw stay
  // open; the rest of the run comes back closed, unless the user turned Expand
  // all on.
  const endHandoff = () => {
    if (handoffExpanded) setGroupState((prev) => ({ ...prev, all: false }));
    setHandoffExpanded(false);
  };

  return { groupView, setGroupView, expandAll, collapseAll, endHandoff };
}
