import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useEventCallback } from "@mui/material/utils";
import {
  listMatchingCalls,
  trialCallIds,
  uniqueScenarioKeys,
} from "src/api/simulate-environments/rerunScenarios";
import useSelection from "../../../scenarios/useSelection";
import type { TableSelection, TraceGroup, TraceTask } from "./traceTable.types";

// The calls a re-run can take: only those that carry their scenario.
const tickableIds = (rows: TraceTask[]) =>
  rows.filter((t) => t.sourceScenarioKey).map((t) => t.id);
const canSelect = (task: TraceTask) => Boolean(task.sourceScenarioKey);

// Calls ticked for a re-run. The selection survives paging: "all matching"
// is a mode with the unticked calls as exceptions, never a list of ids.
export default function useTraceSelection({
  executionId,
  tasks,
  count,
  serverFilters,
  scopedFilters,
  settled,
  canRerun,
  finishedOnly,
  unfinishedCallIds,
}: {
  executionId: string;
  tasks: TraceTask[];
  count: number;
  serverFilters: object;
  // The same filters, held to the calls a stopped run finished.
  scopedFilters: object;
  // The list on screen answers the current request.
  settled: boolean;
  canRerun: boolean;
  finishedOnly: boolean;
  unfinishedCallIds: string[];
}) {
  const selection = useSelection(count);
  const allMatching = selection.mode === "all";
  const tickedIds: string[] = selection.idList;
  // Each ticked call's scenario, kept as pages load: a call ticked on another
  // page is no longer in `tasks`, but still counts toward the re-run.
  const keyByIdRef = useRef(new Map<string, string>());
  // And each ticked scenario row's trials, which a re-run in this run makes
  // again together.
  const trialIdsByIdRef = useRef(new Map<string, string[]>());
  useEffect(() => {
    tasks.forEach((t) => {
      if (t.sourceScenarioKey)
        keyByIdRef.current.set(t.id, t.sourceScenarioKey);
      const trialIds = (t.trials ?? [])
        .map((x) => x.callId)
        .filter((id): id is string => Boolean(id));
      if (trialIds.length) trialIdsByIdRef.current.set(t.id, trialIds);
    });
  }, [tasks]);
  // A new filter is a new set of matching calls, so the old selection no
  // longer describes it. Regrouping shows the same calls and keeps it.
  useEffect(() => {
    selection.clearRef.current();
  }, [serverFilters, selection.clearRef]);

  const pageIds = useMemo(() => tickableIds(tasks), [tasks]);
  // Whether this run has a call that can be ticked. Only the unfiltered, loaded
  // list can say: a filter matching nothing proves nothing. A run's calls are
  // all tagged or all untagged, so one page answers for the run, and the
  // answer holds while a filter is on.
  const tickable =
    !settled || Object.keys(serverFilters).length ? null : pageIds.length > 0;
  const [runTickable, setRunTickable] = useState<boolean | null>(null);
  useEffect(() => {
    if (tickable === null) return;
    setRunTickable(tickable);
  }, [tickable]);

  const { allChecked: pageChecked, someChecked: pageIndeterminate } =
    selection.pageState(pageIds);
  // In "all matching" the set holds exceptions, so ticking calls flips each
  // one that differs instead of adding them to the set.
  const setCalls = (ids: string[], checked: boolean) => {
    if (!allMatching) {
      selection.setPage(ids, checked);
      return;
    }
    ids.forEach((id) => {
      if (selection.isSelected(id) !== checked) selection.toggle(id);
    });
  };

  // The rows are memoised, so what they are handed keeps its identity.
  const { toggle } = selection;
  const onToggle = useCallback((t: TraceTask) => toggle(t.id), [toggle]);
  // Ticks the group's calls on this page, or clears them once they are
  // all ticked.
  const onToggleGroup = useEventCallback((g: TraceGroup) => {
    const ids = tickableIds(g.rows);
    setCalls(ids, !ids.every((id) => selection.isSelected(id)));
  });
  const tableSelection: TableSelection | null =
    canRerun && runTickable !== false
      ? {
          isSelected: selection.isSelected,
          canSelect,
          onToggle,
          onTogglePage: (checked) => setCalls(pageIds, checked),
          // A group's box covers its calls on this page, like the header's.
          groupState: (g) => {
            const ids = tickableIds(g.rows);
            const { allChecked, someChecked } = selection.pageState(ids);
            return {
              selectable: ids.length > 0,
              checked: allChecked,
              indeterminate: someChecked,
            };
          },
          onToggleGroup,
          pageChecked,
          pageIndeterminate,
          pageSelectable: pageIds.length > 0,
        }
      : null;

  // The calls behind the selection, with their scenarios: a re-run in this run
  // makes those calls again, a new simulation makes their scenarios again.
  const resolveSelection = async () => {
    const excludedIds =
      finishedOnly && unfinishedCallIds.length > 0
        ? [...new Set([...tickedIds, ...unfinishedCallIds])]
        : tickedIds;
    const calls = allMatching
      ? await listMatchingCalls(executionId, scopedFilters, excludedIds)
      : tickedIds
          .map((id) => ({
            id,
            sourceScenarioKey: keyByIdRef.current.get(id),
            trialIds: trialIdsByIdRef.current.get(id),
          }))
          .filter((call) => call.sourceScenarioKey);
    return {
      keys: uniqueScenarioKeys(calls),
      callIds: trialCallIds(calls),
    };
  };

  // The ticked rows with their trials, for a question about them.
  const readTickedCalls = async (): Promise<string[]> =>
    trialCallIds(
      allMatching
        ? await listMatchingCalls(executionId, serverFilters, tickedIds)
        : tickedIds.map((id) => ({
            id,
            trialIds: trialIdsByIdRef.current.get(id),
          })),
    );

  return {
    allMatching,
    count: selection.count,
    tickedIds,
    pageIds,
    pageChecked,
    hasSelection: canRerun && selection.count > 0,
    // The scenarios behind the ticks; null for "all matching", which never
    // loaded them.
    scenarioCount: allMatching
      ? null
      : uniqueScenarioKeys(
          tickedIds.map((id) => ({
            sourceScenarioKey: keyByIdRef.current.get(id),
          })),
        ).length,
    // For "all matching", its scenarios: each ran at least one call.
    callCount: allMatching
      ? selection.count
      : tickedIds.reduce(
          (sum, id) => sum + (trialIdsByIdRef.current.get(id)?.length || 1),
          0,
        ),
    // Changes whenever the ticks do.
    selectionKey: `${selection.mode}:${selection.count}:${tickedIds.join(",")}`,
    tableSelection,
    clear: selection.clear,
    selectAllMatching: selection.selectAllMatching,
    resolveSelection,
    readTickedCalls,
  };
}
