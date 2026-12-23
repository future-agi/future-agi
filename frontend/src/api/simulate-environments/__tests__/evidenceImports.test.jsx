import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as epoch from "src/hooks/useEpochSocket";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));
// Add keys are counted so a test can tell a reused key from a fresh one.
let keyCount = 0;
vi.mock("src/api/harness/harness", async (importOriginal) => ({
  ...(await importOriginal()),
  harnessIdempotencyKey: vi.fn(() => {
    keyCount += 1;
    return `key-${keyCount}`;
  }),
}));

const { default: axios } = await import("src/utils/axios");
const {
  EVIDENCE_REQUEST_TIMEOUT_MS,
  REVIEW_POLL_MS,
  evidenceImportKey,
  evidenceImportsKey,
  expectedDraftsOf,
  useAddEvidenceCases,
  useCreateEvidenceImport,
  useDiscardEvidenceImport,
  useDraftAllPending,
  useEvidenceImports,
} = await import("../evidenceImports");
const { evidenceReviewKey, useEvidenceReview, useMergeCases, useRejectCases } =
  await import("../evidenceReview");
const { draftsKey } = await import("../versions");
const { validateContractedRequestConfig, validateContractedResponse } =
  await import("src/api/contracts/openapi-contract");

const ENV = "11111111-1111-1111-1111-111111111111";
const IMPORT = "22222222-2222-2222-2222-222222222222";
const BASE = `/simulate/api/harness-environments/${ENV}/evidence-imports/`;

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

const bundle = (overrides = {}) => ({
  id: IMPORT,
  source_kind: "session",
  drafting: false,
  cases: [],
  redaction: { method: "presidio", reason: "", findings: [], total: 0 },
  ...overrides,
});

beforeEach(() => {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  axios.get.mockReset();
  axios.post.mockReset();
  keyCount = 0;
});

afterEach(() => {
  vi.useRealTimers();
});

describe("expectedDraftsOf", () => {
  it("sends a piece with no open draft as id null, revision 0", () => {
    expect(
      expectedDraftsOf({ environment: null, suite: { id: "s1", revision: 3 } }),
    ).toEqual({
      environment: { id: null, revision: 0 },
      suite: { id: "s1", revision: 3 },
    });
  });

  it("reads no drafts at all as nothing open", () => {
    expect(expectedDraftsOf(undefined)).toEqual({
      environment: { id: null, revision: 0 },
      suite: { id: null, revision: 0 },
    });
  });
});

describe("useCreateEvidenceImport", () => {
  it("posts the picked sources and seeds the review's cache", async () => {
    const made = bundle();
    axios.post.mockResolvedValue({ data: made });
    const { result } = renderHook(() => useCreateEvidenceImport(), { wrapper });

    await act(() =>
      result.current.mutateAsync({
        envId: ENV,
        projectId: "p1",
        sourceKind: "call",
        ids: ["t1", "t2"],
      }),
    );

    expect(axios.post).toHaveBeenCalledWith(BASE, {
      project_id: "p1",
      source_kind: "call",
      ids: ["t1", "t2"],
    });
    expect(client.getQueryData(evidenceImportKey(ENV, IMPORT))).toEqual(made);
  });

  it("a retry reads an open review of an earlier import again", async () => {
    // Importing a blocked case's source again (B) supersedes the blocked case
    // of the earlier import (A), so A's open review is out of date.
    const EARLIER = "33333333-3333-3333-3333-333333333333";
    axios.get.mockResolvedValue({ data: { id: EARLIER, cases: [] } });
    const review = renderHook(() => useEvidenceReview(ENV, EARLIER), {
      wrapper,
    });
    await waitFor(() => expect(review.result.current.data).toBeTruthy());
    expect(axios.get).toHaveBeenCalledTimes(1);

    axios.post.mockResolvedValue({ data: bundle() });
    const { result } = renderHook(() => useCreateEvidenceImport(), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        envId: ENV,
        projectId: "p1",
        sourceKind: "session",
        ids: ["s1"],
      }),
    );

    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    expect(axios.get).toHaveBeenLastCalledWith(`${BASE}${EARLIER}/review/`, {
      signal: expect.any(AbortSignal),
      timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
    });
  });
});

describe("review writes that move another import's cases", () => {
  const OTHER = "33333333-3333-3333-3333-333333333333";

  it.each([
    ["reject", () => useRejectCases, { case_ids: ["c1"], reason: "Not real" }],
    ["merge", () => useMergeCases, { case_ids: ["c1", "c2"], keep: "c2" }],
  ])(
    "a %s reads another import's open review again",
    async (route, writeHook, body) => {
      // A Reject can make the other import's copy the case to draft, and a
      // Merge can point its repeat at another case.
      axios.get.mockResolvedValue({ data: { id: OTHER, cases: [] } });
      const other = renderHook(() => useEvidenceReview(ENV, OTHER), {
        wrapper,
      });
      await waitFor(() => expect(other.result.current.data).toBeTruthy());
      expect(axios.get).toHaveBeenCalledTimes(1);

      const written = bundle();
      axios.post.mockResolvedValue({ data: written });
      const useWrite = writeHook();
      const { result } = renderHook(() => useWrite(ENV, IMPORT), { wrapper });
      await act(() => result.current.mutateAsync(body));

      expect(axios.post).toHaveBeenCalledWith(
        `${BASE}${IMPORT}/${route}/`,
        body,
      );
      await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
      expect(axios.get).toHaveBeenLastCalledWith(`${BASE}${OTHER}/review/`, {
        signal: expect.any(AbortSignal),
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      });
      expect(client.getQueryData(evidenceReviewKey(ENV, IMPORT))).toEqual(
        written,
      );
    },
  );
});

describe("useAddEvidenceCases", () => {
  const drafts = { environment: null, suite: { id: "s1", revision: 2 } };

  it("sends the drafts the review saw and refreshes them after", async () => {
    const after = bundle();
    axios.post.mockResolvedValue({
      data: { saved: false, evidence_import: after },
    });
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useAddEvidenceCases(ENV, IMPORT), {
      wrapper,
    });

    await act(() => result.current.mutateAsync({ caseIds: ["c1"], drafts }));

    expect(axios.post).toHaveBeenCalledWith(`${BASE}${IMPORT}/add/`, {
      case_ids: ["c1"],
      expected_drafts: {
        environment: { id: null, revision: 0 },
        suite: { id: "s1", revision: 2 },
      },
      idempotency_key: "key-1",
    });
    expect(client.getQueryData(evidenceImportKey(ENV, IMPORT))).toEqual(after);
    expect(invalidate).toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: draftsKey(ENV) }),
    );
  });

  it("keeps the key when the server may not have seen the add", async () => {
    axios.post
      .mockRejectedValueOnce({ transportCode: "ERR_NETWORK" })
      .mockResolvedValue({ data: { saved: true, evidence_import: bundle() } });
    const { result } = renderHook(() => useAddEvidenceCases(ENV, IMPORT), {
      wrapper,
    });

    await act(() =>
      result.current.mutateAsync({ caseIds: ["c1"], drafts }).catch(() => {}),
    );
    await act(() => result.current.mutateAsync({ caseIds: ["c1"], drafts }));

    const keys = axios.post.mock.calls.map(([, body]) => body.idempotency_key);
    expect(keys).toEqual(["key-1", "key-1"]);
  });

  it("invalidates the cached review as well as drafts when add sees a changed draft", async () => {
    const key = evidenceImportKey(ENV, IMPORT);
    client.setQueryData(key, bundle());
    const conflict = { statusCode: 409, error: "draft_changed" };
    axios.post.mockRejectedValue(conflict);
    const { result } = renderHook(() => useAddEvidenceCases(ENV, IMPORT), {
      wrapper,
    });
    await act(async () => {
      await expect(
        result.current.mutateAsync({ caseIds: ["c1"], drafts }),
      ).rejects.toBe(conflict);
    });
    expect(client.getQueryState(key).isInvalidated).toBe(true);
  });

  it("mints a new key after a refusal", async () => {
    axios.post
      .mockRejectedValueOnce({ statusCode: 409, error: "draft_changed" })
      .mockResolvedValue({ data: { saved: true, evidence_import: bundle() } });
    const { result } = renderHook(() => useAddEvidenceCases(ENV, IMPORT), {
      wrapper,
    });

    await act(() =>
      result.current.mutateAsync({ caseIds: ["c1"], drafts }).catch(() => {}),
    );
    await act(() => result.current.mutateAsync({ caseIds: ["c1"], drafts }));

    const keys = axios.post.mock.calls.map(([, body]) => body.idempotency_key);
    expect(keys).toEqual(["key-1", "key-2"]);
  });
});

// The dev request guard reads the published contract before a body is sent;
// a body it refuses never reaches the server, so each one is checked here.
describe("evidence request bodies match the published contract", () => {
  const CASE = "33333333-3333-3333-3333-333333333333";
  const SUITE = "44444444-4444-4444-4444-444444444444";

  it("accepts the create, draft and add bodies the hooks send", async () => {
    axios.post.mockResolvedValue({
      data: { ...bundle(), saved: false, evidence_import: bundle() },
    });
    const { result: create } = renderHook(() => useCreateEvidenceImport(), {
      wrapper,
    });
    const { result: draft } = renderHook(() => useDraftAllPending(ENV), {
      wrapper,
    });
    const { result: add } = renderHook(() => useAddEvidenceCases(ENV, IMPORT), {
      wrapper,
    });

    await act(() =>
      create.current.mutateAsync({
        envId: ENV,
        projectId: "55555555-5555-5555-5555-555555555555",
        sourceKind: "call",
        ids: [CASE],
      }),
    );
    await act(() => draft.current.mutateAsync(IMPORT));
    await act(() =>
      add.current.mutateAsync({
        caseIds: [CASE],
        drafts: { environment: null, suite: { id: SUITE, revision: 1 } },
      }),
    );

    const results = axios.post.mock.calls.map(([url, data]) =>
      validateContractedRequestConfig({ url, method: "post", data }),
    );
    expect(results).toHaveLength(3);
    results.forEach((one) => {
      expect(one.skipped).toBeFalsy();
      expect(one.ok).toBe(true);
    });
  });

  it("accepts a dataset create body: column roles, select-all, draft settings and production", async () => {
    axios.post.mockResolvedValue({ data: bundle() });
    const { result: create } = renderHook(() => useCreateEvidenceImport(), {
      wrapper,
    });

    for (const selectedAllRows of [false, true]) {
      await act(() =>
        create.current.mutateAsync({
          envId: ENV,
          datasetId: "55555555-5555-5555-5555-555555555555",
          sourceKind: "dataset",
          ids: [CASE],
          selectedAllRows,
          roles: { [SUITE]: "request", [CASE]: "expected" },
          production: selectedAllRows,
          startingData: "synthetic",
          suite: "Refund regressions",
          tags: ["refunds"],
        }),
      );
    }

    const [first] = axios.post.mock.calls;
    expect(first[1]).toEqual({
      source_kind: "dataset",
      dataset_id: "55555555-5555-5555-5555-555555555555",
      ids: [CASE],
      selected_all_rows: false,
      columns: { roles: { [SUITE]: "request", [CASE]: "expected" } },
      production: false,
      starting_data: "synthetic",
      suite: "Refund regressions",
      tags: ["refunds"],
    });
    expect(axios.post.mock.calls[1][1].production).toBe(true);
    axios.post.mock.calls.forEach(([url, data]) => {
      expect(
        validateContractedRequestConfig({ url, method: "post", data }).ok,
      ).toBe(true);
    });
  });

  it("types a piece with no open draft as a null id in the generated client", async () => {
    const {
      SimulateApiHarnessEnvironmentsEvidenceImportsAddEvidenceCasesBody,
    } = await import("src/generated/api-contracts/api.zod");
    const parsed =
      SimulateApiHarnessEnvironmentsEvidenceImportsAddEvidenceCasesBody.safeParse(
        {
          case_ids: [CASE],
          expected_drafts: {
            environment: { id: null, revision: 0 },
            suite: { id: SUITE, revision: 1 },
          },
          idempotency_key: "add-1",
        },
      );
    expect(parsed.success).toBe(true);
  });

  it("refuses a record the contract does not name", () => {
    const result = validateContractedRequestConfig({
      url: `${BASE}${IMPORT}/draft/`,
      method: "post",
      data: { case_ids: [CASE], shows: { [CASE]: "unknown" } },
    });
    expect(result.ok).toBe(false);
  });
});

describe("evidence review bundles match the published contract", () => {
  const part = (status = "missing", reason = "") => ({ status, reason });
  const reviewed = (overrides = {}) => ({
    id: "33333333-3333-3333-3333-333333333333",
    source_id: "row-1",
    name: "",
    status: "pending",
    reason: "",
    source_available: true,
    scenario_key: "",
    scenario_name: "",
    new_checks: [],
    changed_since_import: false,
    also_from: 0,
    duplicate_of: null,
    trace_ids: [],
    started_at: null,
    ended_at: null,
    transcript: {
      ...part("present"),
      turns: [
        { role: "user", text: "hi", truncated: false, trace_id: "", at: null },
      ],
    },
    tool_calls: { ...part(), calls: [] },
    tool_inputs: part(),
    tool_outputs: part(),
    starting_state: part(),
    labels: {
      ...part("present"),
      labels: [
        {
          name: "intent",
          kind: "text",
          value: "refund",
          notes: "",
          target: "row",
        },
      ],
    },
    expected_outcome: { ...part("present"), text: "Refuse it." },
    ...overrides,
  });
  const full = (overrides = {}) => ({
    id: IMPORT,
    environment_id: ENV,
    project_id: "55555555-5555-5555-5555-555555555555",
    dataset_id: null,
    agent_version_id: null,
    source_kind: "session",
    created_at: "2026-11-12T10:00:00Z",
    simulated: false,
    production: true,
    drafting: false,
    cases: [reviewed()],
    redaction: { method: "presidio", reason: "", findings: [], total: 0 },
    ...overrides,
  });
  const check = (data) =>
    validateContractedResponse({
      status: 200,
      data,
      config: { method: "get", url: `${BASE}${IMPORT}/` },
    });

  it("accepts an Observe bundle, whose dataset is null, and a dataset bundle", () => {
    for (const data of [
      full(),
      full({
        source_kind: "dataset",
        project_id: null,
        dataset_id: "55555555-5555-5555-5555-555555555555",
        production: false,
      }),
    ]) {
      const result = check(data);
      expect(result.skipped).toBeFalsy();
      expect(result.ok).toBe(true);
    }
  });

  it("accepts a case more sources hold, and one already imported", () => {
    const repeated = reviewed({
      id: "66666666-6666-6666-6666-666666666666",
      status: "duplicate",
      duplicate_of: {
        import_id: "77777777-7777-7777-7777-777777777777",
        case_id: "88888888-8888-8888-8888-888888888888",
        scenario_name: "",
      },
    });
    expect(
      check(full({ cases: [reviewed({ also_from: 2 }), repeated] })).ok,
    ).toBe(true);
    // A count of sources is never negative.
    expect(check(full({ cases: [reviewed({ also_from: -1 })] })).ok).toBe(
      false,
    );
  });

  it("accepts a label of any JSON value", () => {
    for (const value of ["refund", 4, true, { score: 1 }]) {
      const labels = { ...part("present"), labels: [] };
      labels.labels.push({
        name: "x",
        kind: "text",
        value,
        notes: "",
        target: "span",
      });
      expect(check(full({ cases: [reviewed({ labels })] })).ok).toBe(true);
    }
  });
});

describe("the environment's unfinished imports", () => {
  const listed = {
    id: IMPORT,
    source_kind: "dataset",
    source_name: "Support evals",
    source_available: true,
    case_count: 3,
    added_count: 1,
    drafted_count: 2,
    queued_count: 0,
    status: "partly_added",
    created_at: "2026-11-12T10:00:00Z",
    can_discard: true,
  };

  it("matches the published contract, list and discard", () => {
    // A transcript import is named by its first transcript; one with only
    // blocked cases left stays listed.
    const blocked = {
      ...listed,
      id: "66666666-6666-6666-6666-666666666666",
      source_kind: "transcript",
      source_name: "Refund call",
      added_count: 0,
      status: "blocked",
    };
    const list = validateContractedResponse({
      status: 200,
      data: [listed, blocked],
      config: { method: "get", url: BASE },
    });
    expect(list.skipped).toBeFalsy();
    expect(list.ok).toBe(true);
    const discard = validateContractedRequestConfig({
      url: `${BASE}${IMPORT}/`,
      method: "delete",
    });
    // A DELETE carries no body, so only the route itself is checked: the
    // contract must publish it, or no endpoint is found.
    expect(discard.endpoint?.template).toBe(
      "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}/",
    );
    expect(discard.ok).toBe(true);
  });

  it("discarding one forgets its review and lists again", async () => {
    axios.delete.mockResolvedValue({ data: undefined });
    client.setQueryData(evidenceImportKey(ENV, IMPORT), bundle());
    client.setQueryData(evidenceImportsKey(ENV), [listed]);
    const { result } = renderHook(() => useDiscardEvidenceImport(ENV), {
      wrapper,
    });

    await act(() => result.current.mutateAsync(IMPORT));

    expect(axios.delete).toHaveBeenCalledWith(`${BASE}${IMPORT}/`);
    expect(client.getQueryData(evidenceImportKey(ENV, IMPORT))).toBeUndefined();
    expect(client.getQueryState(evidenceImportsKey(ENV)).isInvalidated).toBe(
      true,
    );
  });

  it("discarding one asks again for the environment's other reviews", async () => {
    // Discard can promote another import's repeat to the case to draft, so a
    // review of that import read before now says "already imported" wrongly.
    const OTHER = "33333333-3333-3333-3333-333333333333";
    const ELSEWHERE = "44444444-4444-4444-4444-444444444444";
    axios.delete.mockResolvedValue({ data: undefined });
    client.setQueryData(evidenceImportKey(ENV, OTHER), bundle({ id: OTHER }));
    client.setQueryData(evidenceImportKey(ELSEWHERE, OTHER), bundle());
    const { result } = renderHook(() => useDiscardEvidenceImport(ENV), {
      wrapper,
    });

    await act(() => result.current.mutateAsync(IMPORT));

    expect(
      client.getQueryState(evidenceImportKey(ENV, OTHER)).isInvalidated,
    ).toBe(true);
    // Another environment's reviews are left alone.
    expect(
      client.getQueryState(evidenceImportKey(ELSEWHERE, OTHER)).isInvalidated,
    ).toBe(false);
  });
});

// A background tick writes these results and sends no update, so none arrives
// in these tests although the live socket is connected.
describe("evidence still moving while the live socket is connected", () => {
  const CASE = "77777777-7777-7777-7777-777777777777";
  const RUN = "88888888-8888-8888-8888-888888888888";

  // One failing case's review as simulate/selectors/evidence_review.py
  // import_review builds it: its draft is checked by one private run.
  const review = (reproduction, epoch = null) => ({
    id: IMPORT,
    source_kind: "failing_case",
    source_name: "Failing cases",
    project_id: null,
    dataset_id: null,
    created_at: "2026-12-20T10:00:00Z",
    production: false,
    simulated: true,
    drafting: false,
    reproducing: reproduction === "running",
    reproduce_trials: 1,
    reproduce_progress: {
      total: 1,
      done: reproduction === "running" ? 0 : 1,
      reproduced: reproduction === "reproduced" ? 1 : 0,
      not_reproduced: 0,
      inconclusive: 0,
      failed: 0,
    },
    goal: "reproduce",
    starting_data: "synthetic",
    suite: "",
    tags: [],
    progress: {
      total: 1,
      pending: 0,
      queued: 0,
      drafting: 0,
      drafted: 1,
      blocked: 0,
      rejected: 0,
      merged: 0,
      added: 0,
      batch_size: 20,
      batches_done: 1,
      batches_total: 1,
      stopped: false,
      stopped_reason: null,
      stopped_message: "",
    },
    epoch_blocker: null,
    epoch_defaults: {
      surfaces: [
        { id: "prompt", label: "Instructions", allowed: true, reason: null },
      ],
      locked_paths: [],
      budget_credits: 1500,
      budget_credits_max: 50000,
      max_minutes_max: 1440,
      reply_latency_margin_pct: 25,
      cost_margin_pct: 25,
      agent_constraints: null,
    },
    epoch,
    cases: [
      {
        id: CASE,
        source_id: "call-1",
        source_ref: "",
        source_unit: "",
        source_issue: null,
        source_run_id: null,
        source_scenario_key: "refund",
        reproduction: {
          status: reproduction,
          trials: 1,
          passed: 0,
          failed: reproduction === "reproduced" ? 1 : 0,
          errored: 0,
          run_id: RUN,
          completed_at:
            reproduction === "reproduced" ? "2026-12-20T10:05:00Z" : null,
        },
        name: "",
        status: "drafted",
        reason_code: "",
        reason: "",
        scenario_name: "Refund",
        shows: "failure",
        variant: 0,
        variant_of: null,
        merged_into: null,
        sources: [{ case_id: CASE, source_id: "call-1", source_ref: "" }],
      },
    ],
  });
  const epochOf = (state, fixRunId) => ({
    state,
    job_id: "99999999-9999-9999-9999-999999999999",
    baseline_run_id: RUN,
    baseline_run_test_id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    fix_run_id: fixRunId,
    ending: null,
  });

  const wait = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));
  let socket;

  beforeEach(() => {
    vi.useFakeTimers();
    socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
  });
  afterEach(() => socket.mockRestore());

  it("shows a draft's verdict once its check settles, then stops reading", async () => {
    axios.get
      .mockResolvedValueOnce({ data: review("running") })
      .mockResolvedValue({ data: review("reproduced") });
    const { result, unmount } = renderHook(
      () => useEvidenceReview(ENV, IMPORT),
      { wrapper },
    );
    await wait(100);
    expect(result.current.data.reproducing).toBe(true);

    await wait(REVIEW_POLL_MS);
    expect(result.current.data.reproducing).toBe(false);
    expect(result.current.data.cases[0].reproduction.status).toBe("reproduced");
    await wait(REVIEW_POLL_MS * 3);
    expect(axios.get).toHaveBeenCalledTimes(2);
    unmount();
  });

  it("shows the Epoch once it starts after its baseline run", async () => {
    const FIX = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb";
    axios.get
      .mockResolvedValueOnce({
        data: review("reproduced", epochOf("measuring", null)),
      })
      .mockResolvedValue({
        data: review("reproduced", epochOf("launched", FIX)),
      });
    const { result, unmount } = renderHook(
      () => useEvidenceReview(ENV, IMPORT),
      { wrapper },
    );
    await wait(100);
    expect(result.current.data.epoch.state).toBe("measuring");

    await wait(REVIEW_POLL_MS);
    expect(result.current.data.epoch).toEqual(epochOf("launched", FIX));
    unmount();
  });

  it("ends the drafting of an import whose last batch had nothing to draft", async () => {
    // As simulate/selectors/evidence_import.py open_evidence_imports lists it.
    const listed = (status, queued) => ({
      id: IMPORT,
      source_kind: "session",
      source_name: "Support",
      source_available: true,
      case_count: 1,
      added_count: 0,
      drafted_count: 0,
      queued_count: queued,
      status,
      created_at: "2026-12-20T10:00:00Z",
      can_discard: true,
    });
    axios.get
      .mockResolvedValueOnce({ data: [listed("drafting", 1)] })
      .mockResolvedValue({ data: [listed("blocked", 0)] });
    const { result, unmount } = renderHook(() => useEvidenceImports(ENV), {
      wrapper,
    });
    await wait(100);
    expect(result.current.data[0].status).toBe("drafting");

    await wait(REVIEW_POLL_MS);
    expect(result.current.data[0].status).toBe("blocked");
    unmount();
  });
});
