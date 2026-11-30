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
import type {
  ObserveKind,
  ObserveSelection as PanelSelection,
} from "src/sections/simulate/environments/evidence/sourcePanel";
import { evidenceImportKey, evidenceImportsKey } from "./evidenceImports";

export type { ObserveKind };

// The drafting and review of an evidence import, read light: a progress count
// and one row per case from the database only, and one case's draft when the
// review opens it (simulate/serializers/evidence_import.py). Also the Observe
// reads the in-drawer picker makes: the rows, one source's peek and the
// environments a project's traffic tests.
//
// The new routes are written in their final form: apiPath() throws until the
// contracts are generated with them, then they work with no code change.

export type CaseStatus =
  | "pending"
  | "queued"
  | "drafted"
  | "blocked"
  | "rejected"
  | "merged"
  | "added"
  | "duplicate"
  | "unavailable"
  | "discarded";
export type ReasonCode =
  | "no_starting_state"
  | "not_drafted"
  | "builder_changed_environment"
  | "drafting_failed"
  | "timed_out"
  | "unreadable_draft"
  | "no_version"
  | "";
export type Shows = "failure" | "success" | "partial" | "";

export interface ReviewProgress {
  total: number;
  pending: number;
  queued: number;
  drafting: number;
  drafted: number;
  blocked: number;
  rejected: number;
  merged: number;
  added: number;
  batch_size: number;
  batches_done: number;
  batches_total: number;
  stopped: boolean;
}

export interface ReviewCase {
  id: string;
  source_id: string;
  source_ref: string;
  name: string;
  status: CaseStatus;
  reason_code: ReasonCode;
  reason: string;
  scenario_name: string;
  shows: Shows;
  variant: number;
  variant_of: string | null;
  merged_into: string | null;
  sources: { case_id: string; source_id: string; source_ref: string }[];
}

export interface ReviewEpoch {
  state: "measuring" | "launched" | "ended";
  job_id: string;
  baseline_run_id: string;
  baseline_run_test_id: string | null;
  fix_run_id: string | null;
  ending: { code: string; message: string } | null;
}

export interface EvidenceReview {
  id: string;
  source_kind: ObserveKind | "transcript" | "dataset";
  source_name: string | null;
  created_at: string;
  production: boolean;
  simulated: boolean;
  drafting: boolean;
  project_id?: string | null;
  dataset_id?: string | null;
  goal: "reproduce" | "preserve" | "variants";
  starting_data: "synthetic" | "conversation" | "blocked";
  suite: string;
  tags: string[];
  progress: ReviewProgress;
  epoch_blocker: { code: string; message: string } | null;
  epoch_defaults: EpochDefaults | null;
  epoch: ReviewEpoch | null;
  cases: ReviewCase[];
}

// What Run Epoch may change and its limits (the Error Feed's defaults shape).
export interface EpochDefaults {
  surfaces: { id: string; label: string; allowed: boolean; reason?: string }[];
  reply_latency_margin_pct: number;
  cost_margin_pct: number;
  budget_credits: number;
  [key: string]: unknown;
}

export type PartStatus =
  | "present"
  | "partial"
  | "truncated"
  | "missing"
  | string;

export interface CaseDraft {
  name: string;
  instruction: string;
  tests: string;
  use_case: string;
  fixture: Record<string, unknown>;
  sub_goals: { name: string; what: string; critical: boolean; new: boolean }[];
  actors: { name?: string; role?: string }[];
  door_problem: unknown;
}

export type RedactionEntity =
  | "names"
  | "phone_numbers"
  | "emails"
  | "addresses"
  | "account_numbers"
  | "other";

// One case, read when the review opens it: its source's parts, read now, and
// the builder's draft.
export interface EvidenceCaseDetail {
  id: string;
  source_id: string;
  status: CaseStatus;
  source_available?: boolean;
  transcript?: { status: PartStatus; reason?: string };
  tool_calls?: { status: PartStatus; reason?: string };
  tool_inputs?: { status: PartStatus; reason?: string };
  tool_outputs?: { status: PartStatus; reason?: string };
  starting_state?: { status: PartStatus; reason?: string };
  draft: CaseDraft | null;
  notes: { happened: string; assumptions: string[] } | null;
  evidence_class: "observed" | "synthetic" | "conversation";
  redaction_counts: {
    entity: RedactionEntity;
    count: number;
    example: string;
  }[];
  tools: { name: string; in_world: boolean }[];
  [key: string]: unknown;
}

export interface EvidencePeek {
  turns: { role: "user" | "agent"; text: string }[];
  turns_more: number;
  tool_calls: { name: string; failed: boolean }[];
  starting_state: "recorded" | "not_recorded";
  outcome: "failed" | "passed" | "unknown";
}

// The flat Error Feed launch body Run Epoch sends beside the kept cases.
export interface EpochLaunchBody {
  surfaces: string[];
  locked_paths: string[];
  budget_credits: number;
  max_minutes?: number;
  reply_latency_margin_pct: number;
  cost_margin_pct: number;
  cost_limit_usd?: number;
}

// How often drafting is read again while a batch runs.
export const REVIEW_POLL_MS = 10_000;
// One builder turn drafts this many cases; an import takes at most the cap.
export const DRAFT_BATCH = 20;
export const MAX_IMPORT_CASES = 2000;
export const batchesOf = (count: number) => Math.ceil(count / DRAFT_BATCH);

const importRoute = (envId: string, importId: string, tail: string) =>
  apiPath(
    `/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/${tail}`,
    { id: envId, import_id: importId },
  );
const casePath = (envId: string, importId: string, caseId: string) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/cases/{case_id}/",
    { id: envId, import_id: importId, case_id: caseId },
  );
const peekPath = (envId: string) =>
  apiPath("/simulate/api/harness-environments/{id}/evidence-sources/peek/", {
    id: envId,
  });

export const evidenceReviewKey = (envId: string, importId?: string | null) => [
  "harness-evidence-review",
  envId,
  importId,
];
export const evidenceCaseKey = (
  envId: string,
  importId: string,
  caseId?: string | null,
) => ["harness-evidence-case", envId, importId, caseId];

// Cases still to draft: queued, or in the batch drafting now.
export const draftingLeft = (review?: EvidenceReview | null) =>
  (review?.progress?.queued ?? 0) + (review?.progress?.drafting ?? 0);

export const getEvidenceReview = async (envId: string, importId: string) =>
  (await axios.get<EvidenceReview>(importRoute(envId, importId, "review/")))
    .data;

// From the database only, so asking again is cheap: read while batches draft.
export function useEvidenceReview(
  envId: string,
  importId?: string | null,
  { enabled = true }: { enabled?: boolean } = {},
) {
  return useQuery({
    queryKey: evidenceReviewKey(envId, importId),
    queryFn: () => getEvidenceReview(envId, importId as string),
    enabled: Boolean(enabled && envId && importId),
    refetchOnWindowFocus: false,
    refetchInterval: (query) =>
      draftingLeft(query.state.data as EvidenceReview | undefined) > 0
        ? REVIEW_POLL_MS
        : false,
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
    queryFn: async () =>
      (
        await axios.get<EvidenceCaseDetail>(
          casePath(envId, importId, caseId as string),
        )
      ).data,
    enabled: Boolean(envId && importId && caseId),
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}

// Every write here answers with the review: keep it, and let the strip of
// draft imports and the full import read again.
function useReviewWrite<TBody>(envId: string, importId: string, tail: string) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (body: TBody) =>
      (
        await axios.post<EvidenceReview>(
          importRoute(envId, importId, tail),
          body,
        )
      ).data,
    onSuccess: (data) => {
      queryClient.setQueryData(evidenceReviewKey(envId, importId), data);
      queryClient.invalidateQueries({
        queryKey: evidenceImportKey(envId, importId),
        exact: true,
      });
      queryClient.invalidateQueries({ queryKey: evidenceImportsKey(envId) });
    },
  });
}

// The batch drafting now finishes and is kept; no more batches start.
export const useStopDrafting = (envId: string, importId: string) =>
  useReviewWrite<Record<string, never>>(envId, importId, "draft/stop/");

export const useRejectCases = (envId: string, importId: string) =>
  useReviewWrite<{ case_ids: string[]; reason: string }>(
    envId,
    importId,
    "reject/",
  );

export const useMergeCases = (envId: string, importId: string) =>
  useReviewWrite<{ case_ids: string[]; keep: string }>(
    envId,
    importId,
    "merge/",
  );

export const useRunImportEpoch = (envId: string, importId: string) =>
  useReviewWrite<{ case_ids: string[] } & EpochLaunchBody>(
    envId,
    importId,
    "run-epoch/",
  );

export function useEvidencePeek(
  envId: string,
  source: { projectId: string; kind: ObserveKind; id: string } | null,
) {
  return useQuery({
    queryKey: ["harness-evidence-peek", envId, source],
    queryFn: async () =>
      (
        await axios.get<EvidencePeek>(peekPath(envId), {
          params: {
            project_id: source?.projectId,
            kind: source?.kind,
            id: source?.id,
          },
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
}
export function useLinkedEnvironments(
  projectId?: string | null,
  { enabled = true }: { enabled?: boolean } = {},
) {
  return useQuery({
    queryKey: ["harness-environments-for-project", projectId],
    queryFn: async () => {
      const { data } = await axios.get<{ results: LinkedEnvironment[] }>(
        apiPath("/simulate/api/harness-environments/"),
        { params: { project_id: projectId, limit: 50 } },
      );
      return (data?.results ?? []).map(({ id, name, status }) => ({
        id,
        name,
        status,
      }));
    },
    enabled: Boolean(enabled && projectId),
    retry: false,
    meta: { errorHandled: true },
  });
}

// Every row matching a filter, minus the ones a person unticked: the bulk
// selection the annotation queues already send (model_hub SelectionSerializer).
// Calls are traces of a voice project, Simulator calls included.
export interface ObserveSelection extends PanelSelection {
  mode: "filter";
  source_type: "trace_session" | "trace";
  project_id: string;
  filter: unknown[];
  exclude_ids: string[];
  is_voice_call: boolean;
  remove_simulation_calls: false;
}
export const observeSelection = (
  kind: ObserveKind,
  projectId: string,
  filter: unknown[],
  excludeIds: string[] = [],
): ObserveSelection => ({
  mode: "filter",
  source_type: kind === "session" ? "trace_session" : "trace",
  project_id: projectId,
  filter,
  exclude_ids: excludeIds,
  is_voice_call: kind === "call",
  remove_simulation_calls: false,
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

export const toObserveRow = (kind: ObserveKind, row: Row): ObserveRow => {
  if (kind === "session")
    return {
      id: String(row.session_id ?? row.id),
      title: oneLine(str(row.first_message)) ?? str(row.session_name) ?? "",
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

export const OBSERVE_PAGE_SIZE = 50;

// One page of a kind's rows, through the same list reads and filters the
// Observe grids send, so "Select all N matching" resolves the rows shown.
export async function fetchObservePage({
  kind,
  projectId,
  filters,
  cursor,
  exact = false,
}: {
  kind: ObserveKind;
  projectId: string;
  filters: unknown[];
  cursor?: string | null;
  exact?: boolean;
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
        params: { ...base, remove_simulation_calls: false },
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
          sort_params: JSON.stringify([
            { column_id: "start_time", direction: "desc" },
          ]),
          ...(exact ? { allow_sampled: false } : {}),
        },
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
    queryFn: ({ pageParam }) =>
      fetchObservePage({
        kind,
        projectId: projectId as string,
        filters,
        cursor: pageParam,
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.nextCursor,
    enabled: Boolean(projectId),
    refetchOnWindowFocus: false,
    retry: false,
    meta: { errorHandled: true },
  });
}
