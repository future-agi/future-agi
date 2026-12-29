import { useEffect, useMemo, useRef, useState } from "react";
import {
  VOICE_ONLY_COLUMNS,
  defaultTraceColumns,
} from "./traceTable.constants";
import type { ScoredColumn } from "./traceTable.types";
import type { CallsColumn } from "./useTraceCalls";

// The columns the table shows and the ones its picker offers. The eval and
// sub-goal columns come from the calls response.
export default function useTraceColumns({
  columns,
  chatRun,
  foldedGroups,
  waiting,
}: {
  columns: CallsColumn[];
  chatRun: boolean;
  // Grouped, with every group closed.
  foldedGroups: boolean;
  // The request is loading or failed, so an empty list says nothing.
  waiting: boolean;
}) {
  const [visibleColumns, setVisibleColumns] = useState<Set<string>>(() =>
    defaultTraceColumns(),
  );
  // The evaluations the user turned off, so one the run adds later shows.
  const [hiddenEvals, setHiddenEvals] = useState(() => new Set<string>());

  const shownColumns = useMemo(
    () =>
      chatRun
        ? new Set([...visibleColumns].filter((k) => !VOICE_ONLY_COLUMNS.has(k)))
        : visibleColumns,
    [chatRun, visibleColumns],
  );
  const tableColumns = useMemo(() => {
    if (!foldedGroups || !shownColumns.has("scenario")) return shownColumns;
    const next = new Set(shownColumns);
    next.delete("scenario");
    return next;
  }, [foldedGroups, shownColumns]);

  const evals = useMemo<ScoredColumn[]>(
    () =>
      columns
        .filter((c) => c.group === "Evaluations")
        .map((c) => ({ id: c.key, name: c.label })),
    [columns],
  );
  const shownEvals = useMemo(
    () => evals.filter((e) => !hiddenEvals.has(e.id)),
    [evals, hiddenEvals],
  );
  // A query that's loading or failed has no columns; the picker keeps the last
  // evals it had, so its entries and count don't flicker on every filter.
  const lastEvalsRef = useRef(evals);
  useEffect(() => {
    if (evals.length) lastEvalsRef.current = evals;
  }, [evals]);

  const subGoalEvals = useMemo<ScoredColumn[]>(
    () =>
      columns
        .filter((c) => c.group === "Sub-goal Results")
        .map((c) => ({
          id: c.key,
          name: c.label,
          kind: "sub_goal",
          ...(c.subjectKind ? { subjectKind: c.subjectKind } : {}),
          ...(c.subject ? { subject: c.subject } : {}),
          ...(c.workerId ? { workerId: c.workerId } : {}),
        })),
    [columns],
  );

  return {
    visibleColumns,
    setVisibleColumns,
    hiddenEvals,
    setHiddenEvals,
    pickerEvals: waiting && !evals.length ? lastEvalsRef.current : evals,
    tableColumns,
    shownEvals,
    subGoalEvals,
    showsSubGoalEvals: shownColumns.has("subGoalEvals"),
  };
}
