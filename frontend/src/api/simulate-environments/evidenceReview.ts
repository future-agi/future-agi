import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints, readQuery } from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import {
  parseAxiosResult,
  parseSessionObserveListResponse,
  parseTraceObserveListResponse,
  parseVoiceCallListResponse,
} from "src/api/project/observe-contracts";
import { isSideUnavailable } from "src/utils/contentUnavailable";
import type {
  AgentFixIssueDefaultsApi,
  EvidenceEpochApi,
  EvidenceImportCaseDetailApi,
  EvidenceImportReviewApi,
  EvidenceImportRunEpochApi,
  EvidencePeekApi,
  EvidenceProgressApi,
  EvidenceReviewCaseApi,
  EvidenceSelectionApi,
  EvidenceSelectionApiFilterItem,
} from "src/generated/api-contracts/api.schemas";
import { simulateApiHarnessEnvironmentsEvidenceImportsBodyIdsMax } from "src/generated/api-contracts/api.zod";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";
import {
  EVIDENCE_REQUEST_TIMEOUT_MS,
  REVIEW_POLL_MS,
  evidenceImportKey,
  evidenceImportsKey,
  importedSourcesKey,
  refreshReviews,
} from "./evidenceImports";

export type ObserveKind = "session" | "call" | "trace";
export { REVIEW_POLL_MS };

// The drafting and review of an evidence import, read light: a progress count
// and one row per case from the database only, and one case's draft when the
// review opens it (simulate/serializers/evidence_import.py). Also the Observe
// reads the in-drawer picker makes: the rows, one source's peek and the
// environments a project's traffic tests.

export type ReviewProgress = EvidenceProgressApi;
export type ReviewCase = EvidenceReviewCaseApi;
export type CaseStatus = ReviewCase["status"];
export type ReasonCode = ReviewCase["reason_code"];
export type ReviewEpoch = EvidenceEpochApi;
export type EvidenceReview = EvidenceImportReviewApi;
// What Run Epoch may change and its limits (the Error Feed's defaults shape).
export type EpochDefaults = AgentFixIssueDefaultsApi;
// One case, read when the review opens it: its source's parts, read now, and
// the builder's draft.
export type EvidenceCaseDetail = EvidenceImportCaseDetailApi;
export type CaseDraft = NonNullable<EvidenceCaseDetail["draft"]>;
export type EvidencePeek = EvidencePeekApi;
// The flat Error Feed launch body Run Epoch sends beside the kept cases.
export type EpochLaunchBody = Omit<EvidenceImportRunEpochApi, "case_ids">;

// The most sources one import takes: sessions, traces or calls.
export const MAX_IMPORT_SOURCES =
  simulateApiHarnessEnvironmentsEvidenceImportsBodyIdsMax;

// One literal path per route, so the API-surface check can read each one.
const IMPORT_ROUTES = {
  review: (id: string, import_id: string) =>
    apiPath(
      "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/review/",
      { id, import_id },
    ),
  stop: (id: string, import_id: string) =>
    apiPath(
      "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/draft/stop/",
      { id, import_id },
    ),
  reject: (id: string, import_id: string) =>
    apiPath(
      "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/reject/",
      { id, import_id },
    ),
  unreject: (id: string, import_id: string) =>
    apiPath(
      "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/unreject/",
      { id, import_id },
    ),
  merge: (id: string, import_id: string) =>
    apiPath(
      "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/merge/",
      { id, import_id },
    ),
  runEpoch: (id: string, import_id: string) =>
    apiPath(
      "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/run-epoch/",
      { id, import_id },
    ),
};
type ImportRoute = keyof typeof IMPORT_ROUTES;
const casePath = (envId: string, importId: string, caseId: string) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/cases/{case_id}/",
    { id: envId, import_id: importId, case_id: caseId },
  );
const peekPath = (envId: string) =>
  apiPath("/simulate/api/harness-environments/{id}/evidence-sources/peek/", {
    id: envId,
  });

// Under the import's key, so a new import that moves another's cases (a retry
// of a blocked case) reads every review of the environment again.
export const evidenceReviewKey = (envId: string, importId?: string | null) => [
  ...evidenceImportKey(envId, importId),
  "review",
];
export const evidenceCaseKey = (
  envId: string,
  importId: string,
  caseId?: string | null,
) => ["harness-evidence-case", envId, importId, caseId];

// Cases still to draft: queued, or in the batch drafting now.
export const draftingLeft = (review?: EvidenceReview | null) =>
  (review?.progress?.queued ?? 0) + (review?.progress?.drafting ?? 0);

// Read again while batches draft, while private reproduce runs check drafts,
// or while the baseline of Run Epoch runs.
export const reviewMoving = (review?: EvidenceReview | null) =>
  Boolean(review?.drafting) ||
  draftingLeft(review) > 0 ||
  Boolean(review?.reproducing) ||
  review?.epoch?.state === "measuring";

// The cases Run Epoch keeps and runs. Today these are the drafts; a case
// already added by an earlier Epoch is not run again.
export const runnableCases = (cases: ReviewCase[]) =>
  cases.filter((one) => one.status === "drafted");

export const getEvidenceReview = async (
  envId: string,
  importId: string,
  { signal }: { signal?: AbortSignal } = {},
) =>
  (
    await axios.get<EvidenceReview>(IMPORT_ROUTES.review(envId, importId), {
      signal,
      timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
    })
  ).data;

// From the database only, so asking again is cheap: read while batches draft.
export function useEvidenceReview(
  envId: string,
  importId?: string | null,
  { enabled = true }: { enabled?: boolean } = {},
) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(enabled && envId && importId);
  const queryKey = evidenceReviewKey(envId, importId);
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.EVIDENCE_IMPORT &&
        (event.import_id === String(importId) ||
          event.environment_id === String(envId))) ||
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
        event.environment_id === String(envId)),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey });
    },
  });

  return useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      getEvidenceReview(envId, importId as string, { signal }),
    enabled: isEnabled,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      fallbackRefetchInterval(query, {
        active: reviewMoving(query.state.data as EvidenceReview | undefined),
        baseMs: MIN_FALLBACK_POLL_MS,
        connectedPollMs: REVIEW_POLL_MS,
      }),
    retry: false,
    meta: { errorHandled: true },
  });
}

// One case reads its source now, so it is read once, when opened.
export function useEvidenceCase(
  envId: string,
  importId: string,
  caseId?: string | null,
) {
  return useQuery({
    queryKey: evidenceCaseKey(envId, importId, caseId),
    queryFn: async ({ signal }) =>
      (
        await axios.get<EvidenceCaseDetail>(
          casePath(envId, importId, caseId as string),
          { signal, timeout: EVIDENCE_REQUEST_TIMEOUT_MS },
        )
      ).data,
    enabled: Boolean(envId && importId && caseId),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

// Writes that can move another import's cases: a Reject makes another import's
// copy of a rejected case the one to draft, and a Merge points repeats at the
// case it keeps.
const MOVES_OTHER_IMPORTS = new Set<ImportRoute>(["reject", "merge"]);

// Every write here answers with the review: keep it, and let the strip of
// draft imports and the full import read again.
function useReviewWrite<TBody>(
  envId: string,
  importId: string,
  route: ImportRoute,
) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (body: TBody) =>
      (
        await axios.post<EvidenceReview>(
          IMPORT_ROUTES[route](envId, importId),
          body,
        )
      ).data,
    onSuccess: async (data) => {
      if (MOVES_OTHER_IMPORTS.has(route)) {
        // Every review of the environment reads again, as after a discard.
        // This one then keeps the answer its write returned.
        await refreshReviews(queryClient, envId);
      }
      queryClient.setQueryData(evidenceReviewKey(envId, importId), data);
      queryClient.invalidateQueries({ queryKey: evidenceImportsKey(envId) });
      queryClient.invalidateQueries({
        queryKey: ["harness-evidence-error-feed", envId],
      });
      queryClient.invalidateQueries({
        queryKey: ["harness-evidence-error-feed-situations", envId],
      });
      queryClient.invalidateQueries({
        queryKey: ["harness-evidence-failing-cases", envId],
      });
      queryClient.invalidateQueries({ queryKey: importedSourcesKey(envId) });
    },
  });
}

// The batch drafting now finishes and is kept; no more batches start.
export const useStopDrafting = (envId: string, importId: string) =>
  useReviewWrite<Record<string, never>>(envId, importId, "stop");

export const useRejectCases = (envId: string, importId: string) =>
  useReviewWrite<{ case_ids: string[]; reason: string }>(
    envId,
    importId,
    "reject",
  );

export const useUnrejectCases = (envId: string, importId: string) =>
  useReviewWrite<{ case_ids: string[] }>(envId, importId, "unreject");

export const useMergeCases = (envId: string, importId: string) =>
  useReviewWrite<{ case_ids: string[]; keep: string }>(
    envId,
    importId,
    "merge",
  );

export const useRunImportEpoch = (envId: string, importId: string) =>
  useReviewWrite<{ case_ids: string[] } & EpochLaunchBody>(
    envId,
    importId,
    "runEpoch",
  );

export function useEvidencePeek(
  envId: string,
  source: { projectId: string; kind: ObserveKind; id: string } | null,
) {
  return useQuery({
    queryKey: ["harness-evidence-peek", envId, source],
    queryFn: async ({ signal }) =>
      (
        await axios.get<EvidencePeek>(peekPath(envId), {
          params: {
            project_id: source?.projectId,
            kind: source?.kind,
            id: source?.id,
          },
          signal,
          timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
        })
      ).data,
    enabled: Boolean(envId && source),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

// The environments a project's traffic tests: those of every agent linked to
// it, newest first.
export interface LinkedEnvironment {
  id: string;
  name: string;
  status?: string;
  agent?: { id: string; name: string | null } | null;
  agentVersion?: {
    id: string;
    versionNumber: number;
    ref?: string | null;
    commitSha?: string | null;
  } | null;
  // Where its world came from; false when it keeps no versions, so nothing
  // can be drafted into it.
  sourceKind?: string;
  versioned?: boolean;
}
export const linkedEnvironmentsKey = (projectId?: string | null) => [
  "harness-environments-for-project",
  projectId,
];
// `poll` says, from the list, how soon to read it again (false: not at all),
// for a page that waits for one still being built.
export function useLinkedEnvironments(
  projectId?: string | null,
  {
    enabled = true,
    poll,
  }: {
    enabled?: boolean;
    poll?: (environments?: LinkedEnvironment[]) => number | false;
  } = {},
) {
  return useQuery({
    queryKey: linkedEnvironmentsKey(projectId),
    queryFn: async ({ signal }) => {
      const { data } = await axios.get<{
        results: Array<{
          id: string;
          name: string;
          status?: string;
          agent?: { id: string; name: string | null } | null;
          agent_version?: {
            id: string;
            version_number: number;
            ref?: string | null;
            commit_sha?: string | null;
          } | null;
          source_kind?: string;
          environment_version?: { id: string } | null;
        }>;
      }>(apiPath("/simulate/api/harness-environments/"), {
        params: { project_id: projectId, limit: 50 },
        signal,
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      });
      return (data?.results ?? []).map(
        ({
          id,
          name,
          status,
          agent,
          agent_version,
          source_kind,
          environment_version,
        }): LinkedEnvironment => ({
          id,
          name,
          status,
          sourceKind: source_kind,
          versioned: environment_version !== null,
          agent: agent ?? null,
          agentVersion: agent_version
            ? {
                id: agent_version.id,
                versionNumber: agent_version.version_number,
                ref: agent_version.ref ?? null,
                commitSha: agent_version.commit_sha ?? null,
              }
            : null,
        }),
      );
    },
    enabled: Boolean(enabled && projectId),
    refetchInterval: (query) =>
      query.state.error || !poll ? false : poll(query.state.data),
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

// Every row matching a filter, minus the ones a person unticked: the bulk
// selection the annotation queues already send (model_hub SelectionSerializer).
// Calls are traces of a voice project, Simulator calls included unless the
// grid's "exclude simulation calls" is on, so the import matches the grid.
export interface ObserveSelection extends EvidenceSelectionApi {
  mode: "filter";
  source_type: "trace_session" | "trace";
  project_id: string;
  filter: EvidenceSelectionApiFilterItem[];
  exclude_ids: string[];
  is_voice_call: boolean;
  remove_simulation_calls: boolean;
}
export const observeSelection = (
  kind: ObserveKind,
  projectId: string,
  filter: EvidenceSelectionApiFilterItem[],
  excludeIds: string[] = [],
  removeSimulationCalls = false,
): ObserveSelection => ({
  mode: "filter",
  source_type: kind === "session" ? "trace_session" : "trace",
  project_id: projectId,
  filter,
  exclude_ids: excludeIds,
  is_voice_call: kind === "call",
  remove_simulation_calls: kind === "call" && removeSimulationCalls,
});

// --- The Observe rows the picker lists ---------------------------------------

// What the picker shows of one row, whatever its kind.
export interface ObserveRow {
  id: string;
  title: string;
  startedAt: string | null;
  durationMs: number | null;
  traces: number | null;
  failed: boolean;
}

export interface ObservePage {
  rows: ObserveRow[];
  total: number | null;
  totalIsLowerBound: boolean;
  nextCursor: string | null;
  degraded: boolean;
}

type Row = Record<string, unknown>;
const str = (value: unknown) =>
  value == null || value === "" ? null : String(value);
const num = (value: unknown) =>
  typeof value === "number" && Number.isFinite(value) ? value : null;
const oneLine = (text: string | null) =>
  text ? text.replace(/\s+/g, " ").trim() : null;
const isError = (status: unknown) =>
  typeof status === "string" && /error|fail/i.test(status);

// A session whose first message could not be read in full holds only its
// stored, shortened preview there, so the preview never titles it: its name
// does, else its id.
const sessionTitle = (row: Row) =>
  isSideUnavailable(row, "first_message")
    ? str(row.session_name) ?? String(row.session_id ?? row.id)
    : oneLine(str(row.first_message)) ?? str(row.session_name) ?? "";

export const toObserveRow = (kind: ObserveKind, row: Row): ObserveRow => {
  if (kind === "session")
    return {
      id: String(row.session_id ?? row.id),
      title: sessionTitle(row),
      startedAt: str(row.start_time),
      // Session durations come in seconds.
      durationMs:
        num(row.duration) == null ? null : (row.duration as number) * 1000,
      traces: num(row.total_traces_count),
      failed: false,
    };
  if (kind === "trace")
    return {
      id: String(row.trace_id ?? row.id),
      title: str(row.trace_name) ?? "",
      startedAt: str(row.start_time),
      // The trace list emits `latency`, in milliseconds.
      durationMs: num(row.latency),
      traces: null,
      failed: isError(row.status),
    };
  // A call has no name: the caller's number, else the customer's name.
  return {
    id: String(row.trace_id ?? row.id),
    title: str(row.phone_number) ?? str(row.customer_name) ?? "",
    startedAt: str(row.started_at ?? row.created_at),
    durationMs:
      num(row.duration_seconds) == null
        ? null
        : (row.duration_seconds as number) * 1000,
    traces: null,
    failed: isError(row.status),
  };
};

// The search box as one filter item the list reads: the visible title,
// or an id when the text looks like one. A session id is matched exactly;
// the session builder ignores "contains" on it.
const ID_LIKE = /^[0-9a-f-]{8,}$/i;
export const searchFilter = (kind: ObserveKind, text: string) => {
  const term = text.trim();
  if (!term) return [];
  const idLike = ID_LIKE.test(term);
  const [column, op] =
    kind === "session"
      ? idLike
        ? ["session_id", "equals"]
        : ["first_message", "contains"]
      : kind === "trace"
        ? [idLike ? "trace_id" : "trace_name", "contains"]
        : ["call_id", "contains"];
  return [
    {
      column_id: column,
      filter_config: { filter_type: "text", filter_op: op, filter_value: term },
    },
  ];
};

// The rows of these ids alone.
export const idsFilter = (kind: ObserveKind, ids: string[]) => [
  {
    column_id: kind === "session" ? "session_id" : "trace_id",
    filter_config: { filter_type: "text", filter_op: "in", filter_value: ids },
  },
];

export const OBSERVE_PAGE_SIZE = 50;

// One page of a kind's rows, through the same list reads and filters the
// Observe grids send, so "Select all N matching" resolves the rows shown.
export async function fetchObservePage({
  kind,
  projectId,
  filters,
  cursor,
  exact = false,
  signal,
}: {
  kind: ObserveKind;
  projectId: string;
  filters: unknown[];
  cursor?: string | null;
  exact?: boolean;
  signal?: AbortSignal;
}): Promise<ObservePage> {
  const base = {
    project_id: projectId,
    filters: JSON.stringify(filters),
    page_size: OBSERVE_PAGE_SIZE,
    cursor_mode: true,
    ...(cursor ? { cursor } : {}),
  };
  if (kind === "call") {
    const response = parseAxiosResult(
      await readQuery(endpoints.project.getCallLogs, {
        params: { ...base, remove_simulation_calls: true },
        signal,
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      }),
      parseVoiceCallListResponse,
    );
    const data = response.data as Row;
    return {
      rows: ((data.results as Row[]) ?? []).map((row) =>
        toObserveRow(kind, row),
      ),
      total: num(data.count),
      totalIsLowerBound: data.count_is_lower_bound === true,
      nextCursor: str(data.next_cursor),
      degraded: data.query_status === "degraded",
    };
  }
  const session = kind === "session";
  const response = parseAxiosResult(
    await readQuery(
      session
        ? endpoints.project.projectSessionList()
        : endpoints.project.getTracesForObserveProject(),
      {
        params: {
          ...base,
          // list_traces_of_session/ defaults to newest-first (`start_time desc`)
          // and rejects non-usage sort_params with cursor_mode=true (HTTP 400).
          ...(session
            ? {
                sort_params: JSON.stringify([
                  { column_id: "start_time", direction: "desc" },
                ]),
              }
            : {}),
          ...(exact ? { allow_sampled: false } : {}),
        },
        signal,
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      },
    ),
    session ? parseSessionObserveListResponse : parseTraceObserveListResponse,
  );
  const data = response.data as Row;
  const metadata = (data.metadata as Row) ?? {};
  return {
    rows: ((data.table as Row[]) ?? []).map((row) => toObserveRow(kind, row)),
    total: num(metadata.total_rows),
    totalIsLowerBound: metadata.total_rows_is_lower_bound === true,
    nextCursor: str(metadata.next_cursor),
    degraded: metadata.query_status === "degraded",
  };
}

// The exact number of rows a filter matches, when the list's total is only a
// lower bound.
export function useCountObserveRows() {
  return useMutation({
    networkMode: "always",
    meta: { errorHandled: true },
    mutationFn: async (list: {
      kind: ObserveKind;
      projectId: string;
      filters: unknown[];
    }) => (await fetchObservePage({ ...list, exact: true })).total,
  });
}

export function useObserveRows({
  kind,
  projectId,
  filters,
}: {
  kind: ObserveKind;
  projectId?: string | null;
  filters: unknown[];
}) {
  return useInfiniteQuery({
    queryKey: ["evidence-observe-rows", projectId, kind, filters],
    queryFn: ({ pageParam, signal }) =>
      fetchObservePage({
        kind,
        projectId: projectId as string,
        filters,
        cursor: pageParam,
        signal,
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.nextCursor,
    enabled: Boolean(projectId),
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}
