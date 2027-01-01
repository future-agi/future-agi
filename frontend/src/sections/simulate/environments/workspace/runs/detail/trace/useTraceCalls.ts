import { useMemo } from "react";
import { useRunCalls } from "src/api/simulate-environments/runDetail";
import { projectFinishedOnlyRunCalls } from "../live/useLiveToResultsHandoff";
import type { LiveTrial } from "./useFinishedCallScope";
import type { TraceGroup, TraceTask } from "./traceTable.types";

export const PAGE_SIZE = 50;

export interface TraceListQuery {
  page: number;
  limit: number;
  search: string;
  filters: object;
  groupBy: string;
  unit: string;
}

type Counts = Record<string, number>;

interface CallsPage {
  tasks: TraceTask[];
  groups: TraceGroup[];
  count: number;
  statusCounts: Counts;
  // Scenarios by result; null while the server counts calls.
  scenarioStatusCounts: Counts | null;
  totalPages: number;
}

export interface Facet {
  value: string;
  label: string;
  count?: number;
}
export type Facets = Partial<Record<string, Facet[]>>;

export interface CallsColumn {
  key: string;
  label: string;
  group?: string;
  subjectKind?: string;
  subject?: string;
  workerId?: string;
}

interface RunCalls extends Partial<CallsPage> {
  tasks: TraceTask[];
  columns: CallsColumn[];
  facets?: Facets;
  levelLabels?: Record<string, string>;
  agentType?: string | null;
  runActive?: boolean;
  isLoading: boolean;
  isFirstLoad?: boolean;
  error?: unknown;
  refetch?: () => unknown;
}

// Typed here: the helper's own types only know its null and empty defaults.
const projectFinishedCalls = projectFinishedOnlyRunCalls as (
  served: CallsPage & {
    pageSize: number;
    trials: LiveTrial[];
    serverFinishedFiltered: boolean;
  },
) => object;

const NO_CALLS: CallsPage = {
  tasks: [],
  groups: [],
  count: 0,
  statusCounts: {},
  scenarioStatusCounts: null,
  totalPages: 1,
};
const NO_GROUPS: TraceGroup[] = [];
const NO_COUNTS: Counts = {};
const NO_FACETS: Facets = {};

// One page of the run's calls, less the ones a stopped run never finished.
export default function useTraceCalls({
  executionId,
  listQuery,
  finishedOnly,
  emptyScope,
  serverFinishedFiltered,
  liveTrials,
  liveViewEnabled,
}: {
  executionId: string;
  listQuery: TraceListQuery;
  finishedOnly: boolean;
  // A stopped run that finished nothing: there is nothing to ask for.
  emptyScope: boolean;
  serverFinishedFiltered: boolean;
  liveTrials: LiveTrial[] | null;
  liveViewEnabled: boolean;
}) {
  const options = {
    ...listQuery,
    keepPrevious: true,
    ...(emptyScope ? { enabled: false } : {}),
    ...(liveViewEnabled ? { liveViewEnabled: true } : {}),
  };
  const {
    tasks,
    columns,
    count = 0,
    groups = NO_GROUPS,
    facets = NO_FACETS,
    levelLabels,
    statusCounts = NO_COUNTS,
    scenarioStatusCounts = null,
    totalPages = 1,
    agentType = null,
    runActive = false,
    isLoading,
    isFirstLoad = false,
    error,
    refetch,
  }: RunCalls = useRunCalls(executionId, options);

  const page = useMemo<CallsPage>(() => {
    if (emptyScope) return NO_CALLS;
    const served = {
      tasks,
      groups,
      count,
      statusCounts,
      scenarioStatusCounts,
      totalPages,
    };
    if (!finishedOnly) return served;
    return projectFinishedCalls({
      ...served,
      pageSize: PAGE_SIZE,
      trials: liveTrials ?? [],
      serverFinishedFiltered,
    }) as CallsPage;
  }, [
    emptyScope,
    finishedOnly,
    tasks,
    groups,
    count,
    statusCounts,
    scenarioStatusCounts,
    totalPages,
    liveTrials,
    serverFinishedFiltered,
  ]);

  return {
    ...page,
    columns,
    facets,
    levelLabels,
    agentType,
    runActive,
    isLoading: emptyScope ? false : isLoading,
    isFirstLoad: emptyScope ? false : isFirstLoad,
    error: emptyScope ? null : error,
    refetch,
  };
}
