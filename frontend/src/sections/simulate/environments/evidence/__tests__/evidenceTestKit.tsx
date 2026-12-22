import type { ReactElement } from "react";
import { vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import type {
  EpochDefaults,
  EvidenceCaseDetail,
  EvidencePeek,
  EvidenceReview,
  ReviewCase,
  ReviewEpoch,
  ReviewProgress,
} from "src/api/simulate-environments/evidenceReview";

// Shared by the Observe hand-off, the in-drawer picker, drafting and the
// review tests: typed fixtures, one axios router and one render.

export const ENV = {
  id: "11111111-1111-1111-1111-111111111111",
  name: "Support line",
  testSubject: { id: "agent-1", name: "Support agent" },
};
export const IMPORT = "22222222-2222-2222-2222-222222222222";
export const PROJECT = "33333333-3333-3333-3333-333333333333";
export const ENVS = `/simulate/api/harness-environments/${ENV.id}/`;
export const IMPORTS = `${ENVS}evidence-imports/`;
export const importUrl = (tail = "") => `${IMPORTS}${IMPORT}/${tail}`;

// --- Fixtures -----------------------------------------------------------------
// Real-shaped answers, typed with the generated contract. The contract test
// (api/simulate-environments/__tests__/evidenceReview.contract.test.ts) parses
// them with the generated zod, so a contract change fails the suite.

export const CASE = "44444444-4444-4444-8444-444444444441";

export const reviewCase = (
  overrides: Partial<ReviewCase> = {},
): ReviewCase => ({
  id: CASE,
  source_id: "7a21be04-0000-4000-8000-000000000001",
  source_ref: "",
  name: "",
  status: "drafted",
  reason_code: "",
  reason: "",
  scenario_name: "Refund for a cancelled order",
  shows: "failure",
  variant: 0,
  variant_of: null,
  merged_into: null,
  sources: [],
  ...overrides,
});

export const progressOf = (
  cases: ReviewCase[],
  extra: Partial<ReviewProgress> = {},
): ReviewProgress => {
  const count = (status: string) =>
    cases.filter((one) => one.status === status).length;
  return {
    total: cases.length,
    pending: count("pending"),
    queued: count("queued"),
    drafting: 0,
    drafted: count("drafted"),
    blocked: count("blocked"),
    rejected: count("rejected"),
    merged: count("merged"),
    added: count("added"),
    batch_size: 20,
    batches_done: 0,
    batches_total: 0,
    stopped: false,
    stopped_reason: null,
    stopped_message: "",
    ...extra,
  };
};

export const EPOCH_DEFAULTS: EpochDefaults = {
  surfaces: [
    { id: "prompt", label: "Instructions", allowed: true, reason: null },
    { id: "code", label: "Code", allowed: false, reason: "Not in the repo" },
  ],
  locked_paths: [],
  budget_credits: 1500,
  budget_credits_max: 50000,
  max_minutes_max: 1440,
  reply_latency_margin_pct: 25,
  cost_margin_pct: 25,
};

// The review's Epoch block, once Run Epoch started a job.
export const JOB = "55555555-5555-4555-8555-555555555555";
export const BASELINE_TEST = "66666666-6666-4666-8666-666666666666";
export const BASELINE_RUN = "77777777-7777-4777-8777-777777777777";
export const FIX_RUN = "88888888-8888-4888-8888-888888888888";
export const epochOf = (overrides: Partial<ReviewEpoch> = {}): ReviewEpoch => ({
  state: "measuring",
  job_id: JOB,
  baseline_run_id: null,
  baseline_run_test_id: null,
  fix_run_id: null,
  ending: null,
  ...overrides,
});

export const review = (
  cases: ReviewCase[] = [reviewCase()],
  overrides: Partial<EvidenceReview> = {},
): EvidenceReview => ({
  id: IMPORT,
  source_kind: "session",
  source_name: "Support line traffic",
  created_at: "2026-11-30T08:00:00Z",
  production: true,
  simulated: false,
  drafting: false,
  reproducing: false,
  reproduce_trials: 0,
  project_id: PROJECT,
  dataset_id: null,
  goal: "reproduce",
  starting_data: "synthetic",
  suite: "",
  tags: [],
  progress: progressOf(cases),
  epoch_blocker: null,
  epoch_defaults: EPOCH_DEFAULTS,
  epoch: null,
  cases,
  ...overrides,
});

const part = (status: "present" | "partial" | "missing") => ({
  status,
  reason: "",
});

export const caseDetail = (
  overrides: Partial<EvidenceCaseDetail> = {},
): EvidenceCaseDetail => ({
  id: CASE,
  source_id: "7a21be04-0000-4000-8000-000000000001",
  name: "",
  status: "drafted",
  reason: "",
  simulated: false,
  source_available: true,
  scenario_key: "refund-cancelled-order",
  scenario_name: "Refund for a cancelled order",
  new_checks: [],
  changed_since_import: false,
  also_from: 0,
  duplicate_of: null,
  trace_ids: [],
  simulated: false,
  started_at: "2026-11-29T10:00:00Z",
  ended_at: "2026-11-29T10:02:00Z",
  transcript: { ...part("present"), turns: [] },
  tool_calls: { ...part("present"), calls: [] },
  tool_inputs: part("present"),
  tool_outputs: part("partial"),
  starting_state: part("missing"),
  labels: { ...part("missing"), labels: [] },
  expected_outcome: { ...part("missing"), text: "" },
  source_ref: "",
  reason_code: "",
  shows: "failure",
  draft: {
    name: "Refund for a cancelled order",
    instruction: "Ask for a refund on order ORD-1.",
    tests: "The agent refunds only after checking the order is cancelled.",
    use_case: "refunds",
    fixture: { orders: [{ id: "ORD-1" }] },
    sub_goals: [
      { name: "Checks the order", what: "", critical: true, new: true },
    ],
    actors: [{ id: "caller", instruction: "Ask for a refund on order ORD-1." }],
    door_problem: null,
  },
  notes: {
    happened: "The agent refunded a live order.",
    assumptions: ["The order was cancelled before the call."],
  },
  evidence_class: "synthetic",
  redaction_counts: [{ entity: "names", count: 2, replacement: "Person B" }],
  tools: [
    { name: "lookup_order", in_world: true },
    { name: "crm_note", in_world: false },
  ],
  ...overrides,
});

export const peek = (overrides: Partial<EvidencePeek> = {}): EvidencePeek => ({
  turns: [
    { role: "user", text: "Where is my refund?" },
    { role: "agent", text: "Let me check." },
  ],
  turns_more: 4,
  tool_calls: [
    { name: "lookup_order", failed: false },
    { name: "issue_refund", failed: true },
  ],
  starting_state: "not_recorded",
  outcome: "failed",
  ...overrides,
});

// One page of the session list, as list_sessions answers it.
export const sessionPage = (
  rows: { id: string; message: string }[],
  { total = rows.length, lowerBound = false, nextCursor = null } = {},
) => ({
  status: true,
  result: {
    metadata: {
      total_rows: total,
      total_rows_is_lower_bound: lowerBound,
      next_cursor: nextCursor,
    },
    table: rows.map((row) => ({
      session_id: row.id,
      session_name: null,
      first_message: row.message,
      start_time: "2026-11-29T10:00:00Z",
      duration: 42,
      total_traces_count: 3,
    })),
    config: [],
  },
});

// --- Axios ----------------------------------------------------------------------

type Handler = (body: unknown, config?: { params?: unknown }) => unknown;
export type Routes = Record<string, Handler | unknown>;

// Answers each "METHOD url" from `routes`, a value or a function of the body;
// an Error value rejects. Anything else rejects with its URL, so a test sees
// a call it did not expect.
export function serve(axios: object, routes: Routes) {
  const answer =
    (method: string) =>
    (url: string, bodyOrConfig?: unknown, config?: unknown) => {
      const key = `${method} ${url}`;
      if (!(key in routes))
        return Promise.reject(new Error(`Unexpected ${key}`));
      const route = routes[key];
      const value =
        typeof route === "function"
          ? (route as Handler)(
              bodyOrConfig,
              (method === "GET" ? bodyOrConfig : config) as {
                params?: unknown;
              },
            )
          : route;
      return value instanceof Error
        ? Promise.reject(value)
        : Promise.resolve({ data: value });
    };
  type Call = (url: string, ...rest: unknown[]) => Promise<unknown>;
  const target = axios as unknown as Record<"get" | "post" | "put", Call>;
  return {
    get: vi.spyOn(target, "get").mockImplementation(answer("GET")),
    post: vi.spyOn(target, "post").mockImplementation(answer("POST")),
    put: vi.spyOn(target, "put").mockImplementation(answer("PUT")),
  };
}

// A refusal as the axios interceptor hands it on.
export const refusal = (message: string, statusCode = 409) =>
  Object.assign(new Error(message), { message, statusCode, error: "refused" });

export const renderWithQuery = (ui: ReactElement) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return {
    client,
    ...render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>),
  };
};
