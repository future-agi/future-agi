import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";

import {
  mapCallRow,
  runCallsQueryOptions,
  useRunCalls,
} from "src/api/simulate-environments/runCalls";

// A call can sit in several groups (one per sub-goal); prev/next visits it
// once, where it first appears.
function uniqueById(rows) {
  const seen = new Set();
  return rows.filter((row) => !seen.has(row.id) && seen.add(row.id));
}

// A fetched page's raw rows in on-screen order: each group's result ids, in
// group order, the same way the table lays them out.
function onScreenRows(data) {
  const results = data?.results ?? [];
  const groups = data?.groups ?? [];
  if (!groups.length) return results;
  const byId = new Map(results.map((row) => [row.id, row]));
  return uniqueById(
    groups
      .flatMap((group) => group.result_ids ?? [])
      .map((id) => byId.get(id))
      .filter(Boolean),
  );
}

/**
 * Prev/next for the call drawer, worked out in the browser the way LLM Tracing
 * does it: the neighbours are the rows either side of the open call in the
 * order the trace table shows them — its groups top to bottom, then the rows
 * inside each group. The table only holds one page, so at a page edge the
 * adjacent page is fetched through the same query the table uses, and the
 * step lands on that page's first (or last) row on screen.
 *
 * `tableQuery` is the exact query the table reads (null when the table isn't
 * mounted), so reading it here is a cache hit that shares the table's live
 * polling. A call opened from anywhere else, or no longer on the table's page,
 * gets no prev/next rather than a guess.
 *
 * @param {{ executionId: string,
 *   openCall: ?{ task: { id: string }, source: "table"|"analytics", page: ?number },
 *   tableQuery: ?{ page: number, limit: number, search: string, filters: Object, groupBy: string },
 *   live?: boolean,
 *   onStep: (next: { task: Object, source: "table", page: number }) => void }} args
 */
export default function useCallListNavigation({
  executionId,
  openCall,
  tableQuery,
  live = false,
  liveViewEnabled = false,
  onStep,
}) {
  const queryClient = useQueryClient();
  // The open call a page fetch started from, while it runs.
  const [crossingFrom, setCrossingFrom] = useState(null);
  const crossing = !!openCall && crossingFrom === openCall;
  // The call open now, or null once the drawer closes or the page goes away.
  const openCallRef = useRef(null);
  useEffect(() => {
    openCallRef.current = openCall;
    return () => {
      openCallRef.current = null;
    };
  }, [openCall]);

  const enabled = openCall?.source === "table" && !!tableQuery;
  const { tasks, groups, totalPages } = useRunCalls(executionId, {
    ...(tableQuery ?? {}),
    enabled,
    ...(liveViewEnabled ? { liveViewEnabled: true } : {}),
  });
  // The rows as they appear on screen: the table always groups, but fall back
  // to the results order if a response has no groups.
  const onScreen = useMemo(
    () =>
      groups.length ? uniqueById(groups.flatMap((group) => group.rows)) : tasks,
    [groups, tasks],
  );
  const page = tableQuery?.page ?? 1;
  const openId = openCall?.task?.id;
  const exact = enabled ? onScreen.findIndex((task) => task.id === openId) : -1;
  // A trial opened from its scenario row steps from that row: prev/next move
  // between rows, the trial picker between trials.
  const index =
    exact >= 0 || !enabled
      ? exact
      : onScreen.findIndex((task) =>
          task.trials?.some((trial) => trial.callId === openId),
        );
  const onFirstRow = index === 0;
  const onLastRow = index >= 0 && index === onScreen.length - 1;

  const pageOptions = useCallback(
    (target) =>
      runCallsQueryOptions(executionId, { ...tableQuery, page: target }),
    [executionId, tableQuery],
  );

  // Preload the page a step off the edge would land on.
  useEffect(() => {
    if (onFirstRow && page > 1) {
      queryClient.prefetchQuery(pageOptions(page - 1));
    }
    if (onLastRow && page < totalPages) {
      queryClient.prefetchQuery(pageOptions(page + 1));
    }
  }, [queryClient, pageOptions, onFirstRow, onLastRow, page, totalPages]);

  const cross = async (direction) => {
    const target = page + direction;
    const from = openCall;
    // Closed, or on another call, by the time the page answers.
    const left = () => openCallRef.current !== from;
    setCrossingFrom(from);
    try {
      const data = await queryClient.fetchQuery({
        ...pageOptions(target),
        // A live run's rows shift, so don't step onto an old copy of the page.
        ...(live ? { staleTime: 0 } : {}),
      });
      const rows = onScreenRows(data);
      const row = direction > 0 ? rows[0] : rows[rows.length - 1];
      if (!row || left()) return;
      onStep({
        task: mapCallRow(row, data.evaluation_columns ?? [], {
          liveViewEnabled,
        }),
        source: "table",
        page: target,
      });
    } catch {
      if (left()) return;
      enqueueSnackbar(
        direction > 0
          ? "Couldn't load the next calls"
          : "Couldn't load the previous calls",
        { variant: "error" },
      );
    } finally {
      setCrossingFrom((current) => (current === from ? null : current));
    }
  };

  const step = (direction) => {
    if (index < 0 || crossing) return undefined;
    const next = index + direction;
    if (next >= 0 && next < onScreen.length) {
      onStep({ task: onScreen[next], source: "table", page });
      return undefined;
    }
    return cross(direction);
  };

  return {
    // The rows on screen, in table order.
    rows: onScreen,
    // The open call's row as the table last read it; the task it opened with is a snapshot.
    openRow: exact >= 0 ? onScreen[exact] : null,
    hasPrev: !crossing && index >= 0 && (index > 0 || page > 1),
    hasNext:
      !crossing &&
      index >= 0 &&
      (index < onScreen.length - 1 || page < totalPages),
    onPrev: () => step(-1),
    onNext: () => step(1),
  };
}
