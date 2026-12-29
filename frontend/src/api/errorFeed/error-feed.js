import {
  keepPreviousData,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { fetchAllObserveProjects } from "src/api/project/observe-project-list";
import {
  fetchProjectDetail,
  fetchProjectDetailWithTraces,
  projectDetailQueryKey,
  projectDetailWithTracesQueryKey,
} from "src/api/project/project-detail";

// Mirrors `DeepAnalysisResponse.status` on the backend
// (futureagi/tracer/types/feed_types.py:DeepAnalysisResponse).
export const DEEP_ANALYSIS_STATUS = Object.freeze({
  IDLE: "idle",
  RUNNING: "running",
  DONE: "done",
  FAILED: "failed",
});

const KEYS = {
  escalationSettings: (organizationId, workspaceId) => [
    "errorFeed",
    "escalationSettings",
    organizationId,
    workspaceId,
  ],
  list: (params) => ["errorFeed", "list", params],
  stats: (params) => ["errorFeed", "stats", params],
  detail: (clusterId, projectId) =>
    projectId
      ? ["errorFeed", "detail", clusterId, projectId]
      : ["errorFeed", "detail", clusterId],
  redirect: (clusterId) => ["errorFeed", "redirect", clusterId],
  overview: (clusterId) => ["errorFeed", "overview", clusterId],
  traces: (clusterId, params) => ["errorFeed", "traces", clusterId, params],
  trends: (clusterId, params) => ["errorFeed", "trends", clusterId, params],
  sidebar: (clusterId, traceId) => ["errorFeed", "sidebar", clusterId, traceId],
  rootCause: (clusterId, traceId) => [
    "errorFeed",
    "rootCause",
    clusterId,
    traceId,
  ],
  rcaTrace: (clusterId) => ["errorFeed", "rcaTrace", clusterId],
  linearTeams: (orgId) => ["errorFeed", "linearTeams", orgId ?? null],
  projects: ["errorFeed", "projects"],
};

const scopeHeaders = (organizationId, workspaceId) => ({
  "X-Organization-Id": organizationId,
  "X-Workspace-Id": workspaceId,
});

export const useErrorFeedEscalationSettings = ({
  organizationId,
  workspaceId,
  enabled = true,
}) =>
  useQuery({
    queryKey: KEYS.escalationSettings(organizationId, workspaceId),
    queryFn: ({ signal }) =>
      axios.get(endpoints.errorFeed.escalationSettings, {
        headers: scopeHeaders(organizationId, workspaceId),
        signal,
      }),
    select: (response) => response.data.result,
    enabled: enabled && !!organizationId && !!workspaceId,
    retry: false,
    staleTime: 30_000,
  });

export const useUpdateErrorFeedEscalationSettings = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ organizationId, workspaceId, values, revision }) =>
      axios.patch(
        endpoints.errorFeed.escalationSettings,
        { ...values, revision },
        {
          headers: scopeHeaders(organizationId, workspaceId),
        },
      ),
    onSuccess: (response, variables) => {
      queryClient.setQueryData(
        KEYS.escalationSettings(
          variables.organizationId,
          variables.workspaceId,
        ),
        response,
      );
      queryClient.invalidateQueries({ queryKey: ["errorFeed", "list"] });
      queryClient.invalidateQueries({ queryKey: ["errorFeed", "stats"] });
    },
  });
};

// The kinds list_projects names a project by ("chat", "agent", "voice"),
// from its source or the unit Topics reads for it.
export const PROJECT_KINDS = Object.freeze(["chat", "agent", "voice"]);
const projectKind = (project) =>
  PROJECT_KINDS.includes(project.kind) ? project.kind : null;

/**
 * Fetch the list of observe projects the user has access to.
 * Used to populate the Project filter dropdown. `source` is the project's
 * source ("simulator" for voice) and `kind` its kind ("chat", "agent" or
 * "voice"), each null where the list does not say.
 */
export const useObserveProjectList = (options = {}) => {
  return useQuery({
    ...options,
    queryKey: KEYS.projects,
    queryFn: ({ signal }) => fetchAllObserveProjects({ signal }),
    select: (rows) =>
      rows.map((project) => ({
        value: project.id,
        label: project.name,
        last30DaysVol: project.last_30_days_vol ?? null,
        lastActive: project.last_active ?? null,
        source: project.source ?? null,
        kind: projectKind(project),
      })),
    staleTime: 5 * 60 * 1000,
    retry: false,
  });
};

// Bound project-detail sampling reads when Error Feed is empty so large orgs
// never fan out unbounded requests. Prioritize projects that have recent traces.
const MAX_SCAN_STATUS_PROJECTS = 10;

export const useObserveProjectScanStatus = (
  projects = [],
  { enabled = false } = {},
) => {
  const validProjects = Array.isArray(projects) ? projects : [];
  const truncated = validProjects.length > MAX_SCAN_STATUS_PROJECTS;
  const targets = enabled
    ? [...validProjects]
        .sort((a, b) => (b?.last30DaysVol ?? 0) - (a?.last30DaysVol ?? 0))
        .slice(0, MAX_SCAN_STATUS_PROJECTS)
    : [];

  const results = useQueries({
    queries: targets.map((project) => {
      const needsHasTraces = !(project.last30DaysVol > 0);
      return {
        queryKey: needsHasTraces
          ? projectDetailWithTracesQueryKey(project.value)
          : projectDetailQueryKey(project.value),
        queryFn: ({ signal }) =>
          needsHasTraces
            ? fetchProjectDetailWithTraces(project.value, { signal })
            : fetchProjectDetail(project.value, { signal }),
        select: (res) => res?.data?.result,
        enabled: Boolean(enabled && project?.value),
        staleTime: 60 * 1000,
        retry: false,
      };
    }),
  });

  return {
    isLoading: results.some((q) => q.isLoading),
    hasError: results.some((q) => q.isError),
    truncated,
    projects: targets.map((project, index) => {
      const detail = results[index]?.data;
      const rate = detail?.sampling_rate;
      return {
        id: project.value,
        name: project.label,
        samplingRate:
          typeof rate === "number" && Number.isFinite(rate) ? rate : null,
        last30DaysVol: project.last30DaysVol ?? null,
        hasTraces: detail?.has_traces === true,
      };
    }),
  };
};

// The activity fields are null when the server could not read activity
// (activity_query_complete false), so a missing count never reads as 0.
const toCatalogRow = (project) => ({
  id: String(project.id),
  name: project.name,
  last_30_days_vol: Number.isFinite(project.last_30_days_vol)
    ? project.last_30_days_vol
    : null,
  daily_volume: Array.isArray(project.daily_volume)
    ? project.daily_volume
    : null,
  last_active: project.last_active ?? null,
  source: project.source ?? null,
  kind: projectKind(project),
});
const selectProjectCatalog = (rows) => rows.map(toCatalogRow);

/**
 * The same observe projects as useObserveProjectList (one cache entry, one
 * request), with each project's 30-day trace count, daily counts, last
 * activity, source and kind:
 * `{ id, name, last_30_days_vol, daily_volume, last_active, source, kind }`.
 */
export const useObserveProjectCatalog = (options = {}) => {
  return useQuery({
    ...options,
    queryKey: KEYS.projects,
    queryFn: ({ signal }) => fetchAllObserveProjects({ signal }),
    select: selectProjectCatalog,
    staleTime: 5 * 60 * 1000,
    retry: false,
  });
};

/**
 * Fetch paginated list of error clusters for the Feed table.
 * Server-side filters/sort/pagination.
 * project_id is optional — backend scopes to all accessible projects when absent.
 */
export const useErrorFeedList = (params, options = {}) => {
  return useQuery({
    ...options,
    queryKey: KEYS.list(params),
    // Thread React Query's AbortSignal so a list read in flight is cancelled
    // when the page unmounts or params change (TH-8209).
    queryFn: ({ signal }) =>
      axios.get(endpoints.errorFeed.list, { params, signal }),
    select: (res) => res?.data?.result,
    staleTime: 30 * 1000,
    keepPreviousData: true,
  });
};

/**
 * Fetch top stats bar totals (counts by status, affected users).
 */
export const useErrorFeedStats = (params, options = {}) => {
  return useQuery({
    ...options,
    queryKey: KEYS.stats(params),
    queryFn: () => axios.get(endpoints.errorFeed.stats, { params }),
    select: (res) => res?.data?.result,
    staleTime: 30 * 1000,
  });
};

/**
 * Fetch detail core for a single cluster (detail view header + sidebar).
 * project_id is optional — backend will find the cluster by cluster_id alone.
 */
export const useErrorFeedDetail = (clusterId, options = {}) => {
  const { projectId, ...queryOptions } = options;
  const enabled = !!clusterId && (queryOptions.enabled ?? true);

  return useQuery({
    ...queryOptions,
    queryKey: KEYS.detail(clusterId, projectId),
    queryFn: () =>
      axios.get(endpoints.errorFeed.detail(clusterId), {
        ...(projectId ? { params: { project_id: projectId } } : {}),
      }),
    select: (res) => res?.data?.result,
    enabled,
  });
};

export const useErrorFeedRedirect = (clusterId, options = {}) => {
  const enabled = !!clusterId && (options.enabled ?? true);

  return useQuery({
    ...options,
    queryKey: KEYS.redirect(clusterId),
    queryFn: () => axios.get(endpoints.errorFeed.redirect(clusterId)),
    select: (res) => res?.data?.result,
    enabled,
    retry: false,
  });
};

/**
 * Overview tab: events over time, pattern summary, representative traces.
 */
export const useErrorFeedOverview = (clusterId, options = {}) => {
  const enabled = !!clusterId && (options.enabled ?? true);

  return useQuery({
    ...options,
    queryKey: KEYS.overview(clusterId),
    queryFn: () => axios.get(endpoints.errorFeed.overview(clusterId)),
    select: (res) => res?.data?.result,
    enabled,
  });
};

// The overview endpoint's `rep_limit` max, so one request covers the export.
export const EXPORT_TRACE_LIMIT = 200;

// Maximum number of individual project IDs accepted by the Error Feed API.
export const MAX_PROJECT_FILTER_IDS = 200;

/**
 * One-shot Overview read for the issue exports: every card up to the max for
 * the traces CSV, or a smaller sample for the analysis. Kept apart from
 * useErrorFeedOverview so an export payload never replaces the tab's cache.
 */
export const useExportErrorFeedTraces = () => {
  return useMutation({
    mutationFn: ({ clusterId, repLimit = EXPORT_TRACE_LIMIT }) =>
      axios
        .get(endpoints.errorFeed.overview(clusterId), {
          params: { rep_limit: repLimit },
        })
        .then((res) => res?.data?.result),
  });
};

/**
 * Traces tab: aggregates + paginated trace list.
 */
export const useErrorFeedTraces = (clusterId, params = {}, options = {}) => {
  const enabled = !!clusterId && (options.enabled ?? true);

  return useQuery({
    ...options,
    queryKey: KEYS.traces(clusterId, params),
    queryFn: () => axios.get(endpoints.errorFeed.traces(clusterId), { params }),
    select: (res) => res?.data?.result,
    enabled,
    placeholderData: keepPreviousData,
  });
};

/**
 * Trends tab: KPI metrics, daily events, score trends, activity heatmap.
 */
export const useErrorFeedTrends = (clusterId, params = {}, options = {}) => {
  const enabled = !!clusterId && (options.enabled ?? true);

  return useQuery({
    ...options,
    queryKey: KEYS.trends(clusterId, params),
    queryFn: () => axios.get(endpoints.errorFeed.trends(clusterId), { params }),
    select: (res) => res?.data?.result,
    enabled,
  });
};

/**
 * Sidebar: timeline, AI metadata, evaluations, co-occurring issues.
 *
 * When ``traceId`` is provided, the backend scopes AI Metadata +
 * Evaluations to that specific trace so the sidebar stays in sync
 * with the Overview tab's trace selection. ``traceId`` is part of
 * the query key so switching selection triggers a refetch.
 */
/**
 * Lazily fetch the persisted RCA investigation trail for a cluster.
 *
 * Only enabled by AnalyzeTab when an issue has a persisted synthesis so the
 * core detail payload stays small.
 */
export const useErrorFeedRcaTrace = (clusterId, options = {}) => {
  const enabled = !!clusterId && (options.enabled ?? true);

  return useQuery({
    ...options,
    queryKey: KEYS.rcaTrace(clusterId),
    queryFn: ({ signal }) =>
      axios.get(endpoints.errorFeed.rcaTrace(clusterId), { signal }),
    select: (res) => res?.data?.result?.trace ?? [],
    enabled,
    staleTime: 60_000,
    retry: false,
  });
};

export const useErrorFeedSidebar = (clusterId, traceId, options = {}) => {
  const enabled = !!clusterId && (options.enabled ?? true);

  return useQuery({
    ...options,
    queryKey: KEYS.sidebar(clusterId, traceId ?? null),
    queryFn: () =>
      axios.get(endpoints.errorFeed.sidebar(clusterId), {
        params: traceId ? { trace_id: traceId } : undefined,
      }),
    select: (res) => res?.data?.result,
    enabled,
  });
};

/**
 * Deep analysis results for a single trace within a cluster.
 *
 * Drives the "Run Deep Analysis" button's state machine:
 *   idle → running → done (or failed)
 *
 * When the server reports ``running``, the query auto-polls every 5
 * seconds until the state flips. ``traceId`` is required — the
 * backend rejects the request without it. The hook stays disabled
 * until both ``clusterId`` and ``traceId`` are present.
 */
export const useErrorFeedDeepAnalysis = (clusterId, traceId, options = {}) => {
  const enabled = !!clusterId && !!traceId && (options.enabled ?? true);

  return useQuery({
    ...options,
    queryKey: KEYS.rootCause(clusterId, traceId),
    queryFn: () =>
      axios.get(endpoints.errorFeed.rootCause(clusterId), {
        params: { trace_id: traceId },
      }),
    select: (res) => res?.data?.result,
    enabled,
    // React Query v5 passes the Query instance to this callback, not the
    // selected data. Read the running flag off `query.state.data` (the raw
    // axios response — `select` doesn't apply here).
    refetchInterval: (query) =>
      query.state.data?.data?.result?.status === DEEP_ANALYSIS_STATUS.RUNNING
        ? 5000
        : false,
    refetchIntervalInBackground: true,
  });
};

/**
 * Dispatch a deep analysis run.
 *
 * Without ``force``, this is an idempotent "run if not already done"
 * call — the backend returns the current status without re-running.
 * With ``force: true`` (the Re-run button), the backend deletes the
 * existing analysis and kicks off a fresh Temporal activity.
 *
 * On success, invalidates the matching root-cause query so the
 * running state picks up immediately.
 */
export const useRunDeepAnalysis = () => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ clusterId, traceId, force = false }) =>
      axios.post(endpoints.errorFeed.deepAnalysis(clusterId), {
        trace_id: traceId,
        force,
      }),
    onSuccess: (res, variables) => {
      const dispatched = res?.data?.result;
      if (dispatched?.status) {
        const key = KEYS.rootCause(variables.clusterId, variables.traceId);
        const previous = queryClient.getQueryData(key);
        const previousResult = previous?.data?.result;
        const traceIdValue =
          dispatched.trace_id ?? previousResult?.trace_id ?? null;
        const wipeOnRunning =
          dispatched.status === DEEP_ANALYSIS_STATUS.RUNNING
            ? {
                root_causes: [],
                recommendations: [],
                immediate_fix: null,
              }
            : {};
        queryClient.setQueryData(key, {
          ...(previous ?? {}),
          data: {
            ...(previous?.data ?? {}),
            result: {
              ...(previousResult ?? {}),
              status: dispatched.status,
              trace_id: traceIdValue,
              ...wipeOnRunning,
            },
          },
        });
      }
      queryClient.invalidateQueries({
        queryKey: KEYS.rootCause(variables.clusterId, variables.traceId),
      });
    },
  });
};

/**
 * Fetch Linear teams for the team picker dropdown.
 * Returns { connected, teams } — connected=false if no Linear integration.
 *
 * The query key is scoped by organization so switching workspaces doesn't
 * serve the previous workspace's connection state. Connect/update/delete
 * from the integrations page cross-invalidates this key — see
 * `invalidateCrossFeatureIntegrationCaches` in `api/integrations`.
 */
export const useLinearTeams = (orgId, options = {}) => {
  return useQuery({
    ...options,
    queryKey: KEYS.linearTeams(orgId),
    queryFn: () => axios.get(endpoints.errorFeed.linearTeams),
    select: (res) => res?.data?.result,
    enabled: !!orgId && (options.enabled ?? true),
    staleTime: 30 * 1000,
  });
};

/**
 * Create a Linear issue from an error cluster.
 * Invalidates detail + sidebar on success.
 */
export const useCreateLinearIssue = () => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      clusterId,
      teamId,
      traceId,
      title,
      description,
      priority,
    }) =>
      axios.post(endpoints.errorFeed.createLinearIssue(clusterId), {
        team_id: teamId,
        ...(traceId && { trace_id: traceId }),
        ...(title && { title }),
        ...(description && { description }),
        ...(priority !== undefined && { priority }),
      }),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({
        queryKey: KEYS.detail(variables.clusterId),
      });
      queryClient.invalidateQueries({
        queryKey: KEYS.sidebar(variables.clusterId),
      });
    },
  });
};

/**
 * PATCH status / severity / assignee on a cluster.
 * Invalidates list, stats, and detail on success.
 */
export const useUpdateErrorFeedIssue = () => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ clusterId, projectId, status, severity, assignee }) =>
      axios.patch(endpoints.errorFeed.update(clusterId), {
        ...(projectId ? { project_id: projectId } : {}),
        ...(status !== undefined && { status }),
        ...(severity !== undefined && { severity }),
        ...(assignee !== undefined && { assignee }),
      }),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({ queryKey: ["errorFeed", "list"] });
      queryClient.invalidateQueries({ queryKey: ["errorFeed", "stats"] });
      queryClient.invalidateQueries({
        queryKey: ["errorFeed", "detail", variables.clusterId],
      });
    },
  });
};
