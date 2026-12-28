import { useEffect, useState } from "react";
import { useEventCallback } from "@mui/material/utils";

// The list's own selection, which survives its paging.
export interface ScenarioSelection {
  isSelected: (id: string) => boolean;
  toggle: (id: string) => void;
  pageState: (ids: string[]) => { allChecked: boolean; someChecked: boolean };
}

// The ticks come from the list's selection when it gives one, else from
// `selectedIds`, else the table keeps them itself.
export default function useScenarioTableSelection({
  allIds,
  selection,
  pageIds,
  onTogglePage,
  selectedIds,
  onSelectionChange,
}: {
  allIds: string[];
  selection?: ScenarioSelection;
  pageIds?: string[];
  onTogglePage?: (checked: boolean) => void;
  selectedIds?: string[];
  onSelectionChange?: (ids: string[]) => void;
}) {
  const [ownSelected, setOwnSelected] = useState(() => new Set<string>());
  const isControlled = Array.isArray(selectedIds);
  const selected = isControlled ? new Set(selectedIds) : ownSelected;
  const keepsOwn = !selection && !isControlled;

  useEffect(() => {
    if (!keepsOwn) return;
    setOwnSelected((prev) => {
      if (prev.size === 0) return prev;
      const present = new Set(allIds);
      const kept = new Set([...prev].filter((id) => present.has(id)));
      return kept.size === prev.size ? prev : kept;
    });
  }, [allIds, keepsOwn]);

  const commit = (next: Set<string>) => {
    if (!isControlled) setOwnSelected(next);
    onSelectionChange?.(Array.from(next));
  };
  // The rows are memoised, so this keeps its identity.
  const toggle = useEventCallback((id: string) => {
    if (selection) {
      selection.toggle(id);
      return;
    }
    const next = new Set(selected);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    commit(next);
  });

  const { allChecked, someChecked } = selection
    ? selection.pageState(pageIds || [])
    : {
        allChecked: allIds.length > 0 && selected.size === allIds.length,
        someChecked: selected.size > 0 && selected.size < allIds.length,
      };
  const toggleAll = () => {
    if (selection) {
      onTogglePage?.(!allChecked);
      return;
    }
    commit(
      selected.size === allIds.length ? new Set<string>() : new Set(allIds),
    );
  };

  return {
    isChecked: (id: string) =>
      selection ? selection.isSelected(id) : selected.has(id),
    toggle,
    allChecked,
    someChecked,
    toggleAll,
  };
}
