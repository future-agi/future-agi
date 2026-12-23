import { useMemo } from "react";
import {
  buildFinishedOnlyServerFilters,
  partitionTerminalRunTrials,
} from "../live/useLiveToResultsHandoff";

export interface LiveTrial {
  call_execution_id?: string | null;
}

// Typed here: the helper's own types only know its null default.
const scopeToFinished = buildFinishedOnlyServerFilters as (
  serverFilters: object,
  finishedCallIds: string[] | null,
) => { filters: object; empty: boolean; serverFinishedFiltered: boolean };

// The ids one request may list; a longer scope is left to the server's own
// finished filter.
const MAX_SCOPED_CALLS = 100;

const callIdsOf = (trials: LiveTrial[]) =>
  trials
    .map((trial) => trial.call_execution_id)
    .filter((id): id is string => Boolean(id));

// The finished calls to scope the list to, or null when the live trials can't
// name every one of them.
function finishedIds(
  trials: LiveTrial[] | null,
  finishedCount: number | null,
): string[] | null {
  if (finishedCount === 0) return [];
  if (!Array.isArray(trials) || trials.length === 0) return null;
  const finishedTrials: LiveTrial[] =
    partitionTerminalRunTrials(trials).finishedTrials;
  if (finishedTrials.length === 0) {
    return finishedCount != null && finishedCount > 0 ? null : [];
  }
  const callIds = callIdsOf(finishedTrials);
  if (
    callIds.length !== finishedTrials.length ||
    (finishedCount != null && callIds.length < finishedCount) ||
    callIds.length > MAX_SCOPED_CALLS
  ) {
    return null;
  }
  return callIds;
}

// A stopped run lists only the calls it finished: the server filters that ask
// for them, and the calls a "select all" has to leave out.
export default function useFinishedCallScope({
  finishedOnly,
  finishedCount,
  liveTrials,
  serverFilters,
}: {
  finishedOnly: boolean;
  finishedCount: number | null;
  liveTrials: LiveTrial[] | null;
  serverFilters: object;
}) {
  const unfinishedCallIds = useMemo(() => {
    if (!finishedOnly || !Array.isArray(liveTrials) || !liveTrials.length)
      return [];
    return callIdsOf(partitionTerminalRunTrials(liveTrials).unfinishedTrials);
  }, [finishedOnly, liveTrials]);
  const finishedCallIds = useMemo(
    () => (finishedOnly ? finishedIds(liveTrials, finishedCount) : null),
    [finishedOnly, finishedCount, liveTrials],
  );
  const scope = useMemo(
    () =>
      finishedOnly
        ? scopeToFinished(serverFilters, finishedCallIds)
        : {
            filters: serverFilters,
            empty: false,
            serverFinishedFiltered: false,
          },
    [finishedOnly, serverFilters, finishedCallIds],
  );
  return { ...scope, unfinishedCallIds };
}
