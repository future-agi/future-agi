import { useRef, useState } from "react";
import type { ScenarioPage } from "./scenariosStep.types";

// Hidden groups: click-to-hide directly on the group header. IDs are
// dimension-specific, so switching the axis clears the hidden set.
export default function useHiddenGroups(
  pageData: ScenarioPage,
  // Names the list the totals belong to: its search, filters and grouping.
  totalsKey: string,
) {
  const [hiddenGroupIds, setHiddenGroupIds] = useState<string[]>([]);
  const groupTotals = useRef<{
    key: string | null;
    totals: Record<string, number>;
  }>({ key: null, totals: {} });
  const toggleGroupHidden = (id: string) =>
    setHiddenGroupIds((prev) =>
      prev.includes(id) ? prev.filter((v) => v !== id) : [...prev, id],
    );
  const showAllGroups = () => setHiddenGroupIds([]);

  // Each group's total from every page seen for this list, so a hidden group
  // still counts on a page where none of its rows land.
  if (groupTotals.current.key !== totalsKey)
    groupTotals.current = { key: totalsKey, totals: {} };
  if (!pageData.loading && !pageData.switching)
    (pageData.pageGroups || []).forEach((group) => {
      groupTotals.current.totals[group.id] = group.totalInGroup ?? 0;
    });
  // shortcut: a row in several hidden list-field groups (sub-goals, tags) is subtracted once per group; exact needs a server count.
  const shownAfterHiding = Math.max(
    0,
    (pageData.total ?? 0) -
      hiddenGroupIds.reduce(
        (sum, id) => sum + (groupTotals.current.totals[id] ?? 0),
        0,
      ),
  );

  return {
    hiddenGroupIds,
    hiddenCount: hiddenGroupIds.length,
    shownAfterHiding,
    toggleGroupHidden,
    showAllGroups,
  };
}
