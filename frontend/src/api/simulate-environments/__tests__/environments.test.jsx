import { describe, it, expect, beforeEach, vi } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/api/harness/harness", () => ({
  createHarnessJob: vi.fn(),
  preflightHarnessJob: vi.fn(),
  harnessIdempotencyKey: () => "idem-test",
  uploadHarnessSecretFile: vi.fn(),
}));
vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn(),
  deleteHarnessEnvironment: vi.fn(),
  renameHarnessEnvironment: vi.fn(),
  getHarnessEnvironment: vi.fn(),
  deleteAppliedEvaluation: vi.fn(),
  updateAppliedEvaluation: vi.fn(),
  addRunEvaluation: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    runTests: {
      detail: (id) => `/simulate/run-tests/${id}/`,
      addEvals: (id) => `/simulate/run-tests/${id}/eval-configs/`,
    },
  },
}));

const { NOT_PROVIDED } = await import(
  "src/sections/simulate/environments/myEnvironments.constants"
);
const { createHarnessJob, preflightHarnessJob, uploadHarnessSecretFile } =
  await import("src/api/harness/harness");
const { useRuntimePreflight } = await import("../useRuntimePreflight");
const {
  listHarnessEnvironments,
  deleteHarnessEnvironment,
  deleteAppliedEvaluation,
  addRunEvaluation,
} = await import("src/api/simulate-environments/harnessEnvironments");
const {
  useMyEnvironments,
  useDeleteEnvironment,
  useBuildEnvironment,
  useUploadSecretFile,
  useRunSimulation,
  useAddRunEvaluation,
  useRemoveAppliedEvaluation,
  useEnvironmentRunTest,
  useAddRunTestEval,
  environmentRunTestKey,
  SIMULATE_ENVIRONMENTS_KEY,
  myEnvironmentsQueryKey,
  readListedEnvironmentsTotal,
  useListedEnvironmentsTotal,
} = await import("../environments");
const { EMPTY_ENV_FILTERS } = await import(
  "src/api/simulate-environments/environmentListParams"
);

// The paginated harness-environments payload the hook maps into table rows.
const HARNESS_ENVS = {
  count: 2,
  next: null,
  previous: null,
  total_pages: 1,
  current_page: 1,
  results: [
    {
      id: "env-voice",
      name: "Customer Support Line",
      description: "Handles inbound billing calls",
      source_kind: "provider",
      agent_type: "voice",
      status: "completed",
      stage: "completed",
      scenario_count: 12,
      tools_count: 4,
      last_updated: "2026-09-15T09:00:00Z",
      created_at: "2026-09-10T09:00:00Z",
    },
    {
      id: "env-chat",
      name: "Billing Chat Agent",
      description: null,
      source_kind: "github",
      agent_type: "chat",
      status: "running",
      stage: "running",
      scenario_count: 0,
      tools_count: null,
      last_updated: null,
      created_at: "2026-09-15T11:00:00Z",
    },
  ],
};

const makeWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return { queryClient, Wrapper };
};

beforeEach(() => {
  listHarnessEnvironments.mockReset();
  listHarnessEnvironments.mockResolvedValue(HARNESS_ENVS);
  deleteHarnessEnvironment.mockReset();
  deleteHarnessEnvironment.mockResolvedValue(undefined);
  createHarnessJob.mockReset();
  createHarnessJob.mockResolvedValue({ job: { job_id: "job-real" } });
});

describe("useMyEnvironments", () => {
  it("maps the harness-environments results into a page of flat rows + total", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(
      () => useMyEnvironments({ page: 0, pageSize: 25 }),
      {
        wrapper: Wrapper,
      },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    // The endpoint is 1-indexed; the table pager is 0-indexed.
    expect(listHarnessEnvironments).toHaveBeenCalledWith(
      {
        page: 1,
        limit: 25,
      },
      { signal: expect.any(AbortSignal) },
    );
    expect(result.current.data.total).toBe(2);
    expect(result.current.data.rows).toHaveLength(2);
    expect(result.current.data.rows[0]).toMatchObject({
      id: "env-voice",
      name: "Customer Support Line",
      description: "Handles inbound billing calls",
      status: "ready",
      agentType: "voice",
      tools: 4,
      scenarios: 12,
      updatedAt: "2026-09-15T09:00:00Z",
    });
    // last_updated is null → fall back to created_at; chat → AGENT_TYPES text.
    expect(result.current.data.rows[1]).toMatchObject({
      id: "env-chat",
      status: "running",
      agentType: "text",
      updatedAt: "2026-09-15T11:00:00Z",
    });
  });

  it("reads status counts, or marks them missing", async () => {
    const counts = { building: 1, running: 0, completed: 30, failed: 6 };
    listHarnessEnvironments.mockResolvedValue({
      count: 0,
      results: [],
      status_counts: counts,
    });
    const first = makeWrapper();
    const withCounts = renderHook(() => useMyEnvironments(), {
      wrapper: first.Wrapper,
    });
    await waitFor(() => expect(withCounts.result.current.isSuccess).toBe(true));
    expect(withCounts.result.current.data.statusCounts).toEqual(counts);

    listHarnessEnvironments.mockResolvedValue({ count: 0, results: [] });
    const second = makeWrapper();
    const without = renderHook(() => useMyEnvironments(), {
      wrapper: second.Wrapper,
    });
    await waitFor(() => expect(without.result.current.isSuccess).toBe(true));
    expect(without.result.current.data.statusCounts).toBe(NOT_PROVIDED);
  });

  it("keeps the filters on the polled request", async () => {
    listHarnessEnvironments.mockResolvedValue({
      count: 1,
      results: [
        {
          id: "env-b",
          name: "b",
          agent_type: "chat",
          status: "building",
          stage: "building",
        },
      ],
    });
    // The poll waits seconds between reads: move the clock rather than wait it out.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { Wrapper } = makeWrapper();
      const filters = { search: "", status: "", agentType: "", agentId: "u1" };
      renderHook(() => useMyEnvironments({ page: 0, pageSize: 25, filters }), {
        wrapper: Wrapper,
      });
      await waitFor(() =>
        expect(listHarnessEnvironments).toHaveBeenCalledTimes(1),
      );
      await vi.advanceTimersByTimeAsync(10000);
      await waitFor(() =>
        expect(
          listHarnessEnvironments.mock.calls.length,
        ).toBeGreaterThanOrEqual(2),
      );
      for (const [args] of listHarnessEnvironments.mock.calls) {
        expect(args).toEqual({ page: 1, limit: 25, agentDefinitionId: "u1" });
      }
    } finally {
      vi.useRealTimers();
    }
  });

  it("requests the 1-indexed page for a later table page", async () => {
    const { Wrapper } = makeWrapper();
    renderHook(() => useMyEnvironments({ page: 2, pageSize: 10 }), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(listHarnessEnvironments).toHaveBeenCalledWith(
        {
          page: 3,
          limit: 10,
        },
        { signal: expect.any(AbortSignal) },
      ),
    );
  });

  it("maps a payload without results to an empty page", async () => {
    listHarnessEnvironments.mockResolvedValue({});
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useMyEnvironments(), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({
      rows: [],
      total: 0,
      statusCounts: NOT_PROVIDED,
    });
  });

  describe("polling", () => {
    const envRow = (id, status) => ({
      id,
      name: id,
      agent_type: "chat",
      status,
      stage: status,
    });

    const renderList = async () => {
      const { queryClient, Wrapper } = makeWrapper();
      const view = renderHook(() => useMyEnvironments(), { wrapper: Wrapper });
      await waitFor(() => expect(view.result.current.isSuccess).toBe(true));
      const query = queryClient
        .getQueryCache()
        .find({ queryKey: myEnvironmentsQueryKey(0, 25) });
      return { queryClient, query, unmount: view.unmount };
    };

    it("polls every 10s while a row is still building", async () => {
      listHarnessEnvironments.mockResolvedValue({
        count: 1,
        results: [envRow("env-b", "building")],
      });
      const { query, unmount } = await renderList();
      expect(query.options.refetchInterval(query)).toBe(10000);
      unmount();
    });

    it("polls while a design is drafting or awaiting approval", async () => {
      listHarnessEnvironments.mockResolvedValue({
        count: 1,
        results: [envRow("env-d", "designing")],
      });
      const { queryClient, query, unmount } = await renderList();
      expect(query.options.refetchInterval(query)).toBe(10000);
      queryClient.setQueryData(query.queryKey, {
        count: 1,
        results: [
          { ...envRow("env-d", "awaiting_approval"), source_kind: "design" },
        ],
      });
      expect(query.options.refetchInterval(query)).toBe(10000);
      unmount();
    });

    it("polls while one row is running among finished ones", async () => {
      const { query, unmount } = await renderList();
      expect(query.options.refetchInterval(query)).toBe(10000);
      unmount();
    });

    it("polls slowly while the only building rows wait for approval", async () => {
      listHarnessEnvironments.mockResolvedValue({
        count: 2,
        results: [
          { ...envRow("env-w", "building"), stage: "awaiting_approval" },
          envRow("env-c", "completed"),
        ],
      });
      const { queryClient, query, unmount } = await renderList();
      expect(query.options.refetchInterval(query)).toBe(30000);

      queryClient.setQueryData(query.queryKey, {
        count: 2,
        results: [
          { ...envRow("env-w", "building"), stage: "awaiting_approval" },
          envRow("env-b", "building"),
        ],
      });
      expect(query.options.refetchInterval(query)).toBe(10000);
      unmount();
    });

    it("polls slowly while the only live rows wait for user input", async () => {
      listHarnessEnvironments.mockResolvedValue({
        count: 2,
        results: [
          { ...envRow("env-i", "needs_input"), stage: "awaiting_user_input" },
          envRow("env-c", "completed"),
        ],
      });
      const { queryClient, query, unmount } = await renderList();
      expect(query.options.refetchInterval(query)).toBe(30000);

      queryClient.setQueryData(query.queryKey, {
        count: 2,
        results: [
          { ...envRow("env-i", "needs_input"), stage: "awaiting_user_input" },
          envRow("env-b", "building"),
        ],
      });
      expect(query.options.refetchInterval(query)).toBe(10000);
      unmount();
    });

    it("polls slowly for parked source_read_failed and source_needs_repair rows and stays at 10s while reading or applying sources", async () => {
      listHarnessEnvironments.mockResolvedValue({
        count: 2,
        results: [
          { ...envRow("env-f", "source_failed"), stage: "source_read_failed" },
          envRow("env-c", "completed"),
        ],
      });
      const { queryClient, query, unmount } = await renderList();
      expect(query.options.refetchInterval(query)).toBe(30000);

      queryClient.setQueryData(query.queryKey, {
        count: 2,
        results: [
          { ...envRow("env-r", "needs_review"), stage: "source_needs_repair" },
          envRow("env-c", "completed"),
        ],
      });
      expect(query.options.refetchInterval(query)).toBe(30000);

      queryClient.setQueryData(query.queryKey, {
        count: 2,
        results: [
          { ...envRow("env-rs", "reading_sources"), stage: "reading_sources" },
          { ...envRow("env-f", "source_failed"), stage: "source_read_failed" },
        ],
      });
      expect(query.options.refetchInterval(query)).toBe(10000);

      queryClient.setQueryData(query.queryKey, {
        count: 1,
        results: [
          {
            ...envRow("env-as", "applying_sources"),
            stage: "applying_sources",
          },
        ],
      });
      expect(query.options.refetchInterval(query)).toBe(10000);
      unmount();
    });

    it("stops polling once every row is finished", async () => {
      listHarnessEnvironments.mockResolvedValue({
        count: 1,
        results: [envRow("env-b", "building")],
      });
      const { queryClient, query, unmount } = await renderList();
      queryClient.setQueryData(query.queryKey, {
        count: 2,
        results: [envRow("a", "completed"), envRow("b", "failed")],
      });
      expect(query.options.refetchInterval(query)).toBe(false);
      unmount();
    });

    it("does not poll an empty list or a payload without results", async () => {
      listHarnessEnvironments.mockResolvedValue({ count: 0, results: [] });
      const empty = await renderList();
      expect(empty.query.options.refetchInterval(empty.query)).toBe(false);
      empty.unmount();

      listHarnessEnvironments.mockResolvedValue({});
      const bare = await renderList();
      expect(bare.query.options.refetchInterval(bare.query)).toBe(false);
      bare.unmount();
    });
  });
});

describe("useListedEnvironmentsTotal", () => {
  const failedOnly = { ...EMPTY_ENV_FILTERS, status: "failed" };

  it("reads the unfiltered total from a filtered page", () => {
    const { queryClient } = makeWrapper();
    queryClient.setQueryData(myEnvironmentsQueryKey(0, 25, failedOnly), {
      count: 1,
      listed_total: 9,
      results: [],
    });
    expect(readListedEnvironmentsTotal(queryClient)).toEqual({
      total: 9,
      isError: false,
    });
  });

  it("falls back to the count only of an unfiltered page", () => {
    const { queryClient } = makeWrapper();
    queryClient.setQueryData(myEnvironmentsQueryKey(0, 25, failedOnly), {
      count: 1,
      results: [],
    });
    expect(readListedEnvironmentsTotal(queryClient).total).toBeNull();
    queryClient.setQueryData(myEnvironmentsQueryKey(1, 25), {
      count: 4,
      results: [],
    });
    expect(readListedEnvironmentsTotal(queryClient).total).toBe(4);
  });

  it("follows the list as its pages load, without a request of its own", async () => {
    const { queryClient, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useListedEnvironmentsTotal(), {
      wrapper: Wrapper,
    });
    expect(result.current.total).toBeNull();

    act(() => {
      queryClient.setQueryData(myEnvironmentsQueryKey(0, 25, failedOnly), {
        count: 0,
        listed_total: 3,
        results: [],
      });
    });

    await waitFor(() => expect(result.current.total).toBe(3));
    expect(listHarnessEnvironments).not.toHaveBeenCalled();
  });

  it("leaves the list unread while disabled", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(
      () => useMyEnvironments({ page: 0, pageSize: 25, enabled: false }),
      { wrapper: Wrapper },
    );
    await act(async () => {});
    expect(result.current.fetchStatus).toBe("idle");
    expect(listHarnessEnvironments).not.toHaveBeenCalled();
  });
});

describe("useDeleteEnvironment", () => {
  it("deletes by id and invalidates the list so the page refetches", async () => {
    const { queryClient, Wrapper } = makeWrapper();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(
      () => ({
        list: useMyEnvironments(),
        del: useDeleteEnvironment(),
      }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));

    await result.current.del.mutateAsync("env-chat");

    expect(deleteHarnessEnvironment).toHaveBeenCalledWith("env-chat");
    // The visible page is refetched (rows shift up from later pages) rather than
    // filtered in place.
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: [...SIMULATE_ENVIRONMENTS_KEY, "list"],
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["agents", "connected"],
    });
  });
});

describe("useBuildEnvironment", () => {
  it("creates a real job from a source-repo draft and returns its job id", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useBuildEnvironment(), {
      wrapper: Wrapper,
    });
    const out = await result.current.mutateAsync({
      draft: { kind: "repo", value: "acme/agent" },
    });

    expect(createHarnessJob).toHaveBeenCalledTimes(1);
    const [body, idem] = createHarnessJob.mock.calls[0];
    expect(body.source).toMatchObject({
      kind: "github",
      repository: "acme/agent",
    });
    expect(body.agent.connector).toBe("auto");
    expect(idem).toBe("idem-test");
    expect("credential_values" in body).toBe(false);
    // The real job id is returned, never the raw draft.
    expect(out.envId).toBe("job-real");
    expect(out.source).toBeUndefined();
  });

  it("sends the checked values write-only as credential_values", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useBuildEnvironment(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({
      draft: { kind: "platform", provider: "vapi", agentId: "asst_1" },
      credentialValues: { VAPI_API_KEY: "sk-x" },
    });

    const [body] = createHarnessJob.mock.calls[0];
    expect(body.credential_values).toEqual({ VAPI_API_KEY: "sk-x" });
    expect(body.agent.secret_refs).toEqual({});
  });

  it("carries a draft's stored refs into the create body's secret_refs", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useBuildEnvironment(), {
      wrapper: Wrapper,
    });
    const secretRefs = {
      VAPI_API_KEY: {
        manager: "platform-vault",
        key: "harness-vapi_api_key-abc",
        version: "1",
        purpose: "target_provider",
      },
    };
    await result.current.mutateAsync({
      draft: {
        kind: "platform",
        provider: "vapi",
        agentId: "asst_1",
        secret_refs: secretRefs,
      },
      credentialValues: {},
    });

    const [body] = createHarnessJob.mock.calls[0];
    expect(body.agent.connector).toBe("vapi");
    expect(body.agent.config).toMatchObject({ assistant_id: "asst_1" });
    expect(body.agent.secret_refs).toEqual(secretRefs);
  });

  it("sends the names the form marked required as required_env_names", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useBuildEnvironment(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({
      draft: {
        kind: "upload",
        folderName: "support-agent",
        entry: "agent.py",
        archive_artifact_id: "src-1",
        requiredEnvNames: ["OPENAI_API_KEY", "SEARCH_TOKEN"],
      },
      credentialValues: { OPENAI_API_KEY: "sk-x" },
    });

    const [body] = createHarnessJob.mock.calls[0];
    expect(body.source).toEqual({
      kind: "archive",
      archive_artifact_id: "src-1",
    });
    expect(body.required_env_names).toEqual(["OPENAI_API_KEY", "SEARCH_TOKEN"]);
    expect("requiredEnvNames" in body).toBe(false);
  });

  it.each([
    ["an empty list", []],
    ["no list", undefined],
  ])("sends no required_env_names for %s", async (_label, names) => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useBuildEnvironment(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({
      draft: {
        kind: "upload",
        folderName: "support-agent",
        entry: "agent.py",
        archive_artifact_id: "src-1",
        ...(names ? { requiredEnvNames: names } : {}),
      },
    });

    const [body] = createHarnessJob.mock.calls[0];
    expect("required_env_names" in body).toBe(false);
  });

  it("sends the groups the form needs one of as required_env_choices", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useBuildEnvironment(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({
      draft: {
        kind: "upload",
        folderName: "support-agent",
        entry: "agent.py",
        archive_artifact_id: "src-1",
        requiredEnvChoices: [["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
      },
    });

    const [body] = createHarnessJob.mock.calls[0];
    expect(body.required_env_choices).toEqual([
      ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
    ]);
    expect("requiredEnvChoices" in body).toBe(false);
  });

  it.each([
    ["an empty list", []],
    ["no list", undefined],
  ])("sends no required_env_choices for %s", async (_label, choices) => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useBuildEnvironment(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({
      draft: {
        kind: "upload",
        folderName: "support-agent",
        entry: "agent.py",
        archive_artifact_id: "src-1",
        ...(choices ? { requiredEnvChoices: choices } : {}),
      },
    });

    const [body] = createHarnessJob.mock.calls[0];
    expect("required_env_choices" in body).toBe(false);
  });

  it("keeps the client-minted id and skips create for a non-buildable draft", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useBuildEnvironment(), {
      wrapper: Wrapper,
    });
    // A platform draft with no recognised provider cannot be built for real.
    const out = await result.current.mutateAsync({
      draft: { kind: "platform", apiKey: "sk-secret" },
    });
    expect(createHarnessJob).not.toHaveBeenCalled();
    expect(out.envId).toMatch(/^env-/);
    expect(out.source).toBeUndefined();
  });
});

describe("credential values in the mutation cache", () => {
  it.each([
    ["build", () => useBuildEnvironment(), createHarnessJob],
    ["preflight", () => useRuntimePreflight(), preflightHarnessJob],
  ])("drops the %s variables once unmounted", async (_, hook, request) => {
    request.mockResolvedValue({ job: { job_id: "job-real" } });
    const { queryClient, Wrapper } = makeWrapper();
    const { result, unmount } = renderHook(hook, { wrapper: Wrapper });
    await result.current.mutateAsync({
      draft: { kind: "platform", provider: "vapi", agentId: "asst_1" },
      credentialValues: { VAPI_API_KEY: "sk-x" },
    });
    expect(queryClient.getMutationCache().getAll()).toHaveLength(1);
    unmount();
    await waitFor(() =>
      expect(queryClient.getMutationCache().getAll()).toHaveLength(0),
    );
  });
});

describe("useUploadSecretFile", () => {
  it("posts the file as multipart and returns the real ref, never the contents", async () => {
    uploadHarnessSecretFile.mockResolvedValue({
      secret_ref: {
        manager: "platform-vault",
        key: "ref-9",
        version: "1",
        purpose: "target_provider",
      },
      environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
      size: 42,
    });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useUploadSecretFile(), {
      wrapper: Wrapper,
    });
    const file = new File(["SECRET=1"], "creds.json", {
      type: "application/json",
    });
    const out = await result.current.mutateAsync({ file });

    // The request is FormData carrying the file + the alias, never inline bytes.
    const form = uploadHarnessSecretFile.mock.calls[0][0];
    expect(form).toBeInstanceOf(FormData);
    expect(form.get("file")).toBe(file);
    // The upload endpoint accepts exactly one label, Google's own variable name.
    // `_JSON` is what the REPLY names the stored secret, and is the key
    // `secret_refs` must use — not the label to upload with.
    expect(form.get("environment_name")).toBe("GOOGLE_APPLICATION_CREDENTIALS");
    expect(out.environment_name).toBe("GOOGLE_APPLICATION_CREDENTIALS_JSON");

    expect(out.secret_ref).toEqual({
      manager: "platform-vault",
      key: "ref-9",
      version: "1",
      purpose: "target_provider",
    });
    expect(out.environment_name).toBe("GOOGLE_APPLICATION_CREDENTIALS_JSON");
    expect(out.name).toBe("creds.json");
    expect(out.size).toBe(42);
    expect(out).not.toHaveProperty("contents");
  });

  it("drops the file from the cache on reset when asked to keep nothing", async () => {
    uploadHarnessSecretFile.mockResolvedValue({
      secret_ref: { key: "ref-9" },
      environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
      size: 42,
    });
    const { Wrapper, queryClient } = makeWrapper();
    const { result } = renderHook(() => useUploadSecretFile({ gcTime: 0 }), {
      wrapper: Wrapper,
    });
    const file = new File(["{}"], "creds.json", { type: "application/json" });
    await result.current.mutateAsync({ file });
    const [mutation] = queryClient.getMutationCache().getAll();
    expect(mutation.state.variables.file).toBe(file);
    expect(mutation.options.meta).toEqual({ errorHandled: true });

    act(() => result.current.reset());

    await waitFor(() =>
      expect(queryClient.getMutationCache().getAll()).toHaveLength(0),
    );
  });

  it("surfaces a rejected upload rather than swallowing it", async () => {
    const rejection = {
      statusCode: 422,
      message: "Hosted credential uploads…",
    };
    uploadHarnessSecretFile.mockRejectedValue(rejection);
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useUploadSecretFile(), {
      wrapper: Wrapper,
    });
    const file = new File(["{}"], "creds.json", { type: "application/json" });

    // `meta.errorHandled` suppresses the global error toast, so the caller has
    // to see the rejection or the user is told nothing at all.
    await expect(result.current.mutateAsync({ file })).rejects.toBe(rejection);
  });
});

describe("useRunSimulation", () => {
  it("resolves the env id and a run id", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useRunSimulation(), {
      wrapper: Wrapper,
    });
    const out = await result.current.mutateAsync("env-x");
    expect(out.envId).toBe("env-x");
    expect(out.runId).toMatch(/^run-/);
  });
});

describe("useAddRunEvaluation", () => {
  it("posts the name on the run and returns the five counts", async () => {
    addRunEvaluation.mockResolvedValue({
      queued: 12,
      skipped_existing: 3,
      skipped_in_flight: 0,
      skipped_pending: 1,
      completed_calls: 16,
    });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useAddRunEvaluation(), {
      wrapper: Wrapper,
    });

    result.current.mutate({
      id: "env-1",
      executionId: "ex-1",
      name: "no_misselling",
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(addRunEvaluation).toHaveBeenCalledWith(
      "env-1",
      "ex-1",
      "no_misselling",
    );
    expect(result.current.data).toMatchObject({
      queued: 12,
      completed_calls: 16,
    });
  });

  // The same rule the environment-level add follows, for the same reason:
  // both adds are pressed from the picker, so neither refetches anything the
  // open picker is observing. The run path has no body to seed from either —
  // its receipt is the click's confirmation, and the drawer's close is what
  // refetches the detail.
  it("does not refetch the detail while the picker that triggered it can still be open", async () => {
    addRunEvaluation.mockResolvedValue({
      queued: 1,
      skipped_existing: 0,
      skipped_in_flight: 0,
      skipped_pending: 0,
      completed_calls: 1,
    });
    const { queryClient, Wrapper } = makeWrapper();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useAddRunEvaluation(), {
      wrapper: Wrapper,
    });

    result.current.mutate({
      id: "env-1",
      executionId: "ex-1",
      name: "no_misselling",
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(invalidate).not.toHaveBeenCalledWith({
      queryKey: ["harness-environment", "env-1"],
    });
    // The run page behind it does refetch, so it shows grading without a reload.
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["simulation-run-results-v3", "ex-1"],
    });
  });

  // The 202 carries counts, not the detail — so nothing may be written into
  // the detail cache from it either.
  it("never patches the detail cache from the 202 counts", async () => {
    addRunEvaluation.mockResolvedValue({
      queued: 1,
      skipped_existing: 0,
      skipped_in_flight: 0,
      skipped_pending: 0,
      completed_calls: 1,
    });
    const { queryClient, Wrapper } = makeWrapper();
    const setData = vi.spyOn(queryClient, "setQueryData");
    const { result } = renderHook(() => useAddRunEvaluation(), {
      wrapper: Wrapper,
    });

    result.current.mutate({
      id: "env-1",
      executionId: "ex-1",
      name: "no_misselling",
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(setData).not.toHaveBeenCalled();
  });
});

describe("useRemoveAppliedEvaluation", () => {
  const KEYS = (id) => [
    ["harness-environment", id],
    [...SIMULATE_ENVIRONMENTS_KEY, "run-test"],
  ];

  it("refetches the applied list and the run test's evals after a remove", async () => {
    deleteAppliedEvaluation.mockResolvedValue(undefined);
    const { queryClient, Wrapper } = makeWrapper();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useRemoveAppliedEvaluation(), {
      wrapper: Wrapper,
    });

    result.current.mutate({ id: "env-1", evalConfigId: "cfg-1" });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(deleteAppliedEvaluation).toHaveBeenCalledWith("env-1", "cfg-1");
    KEYS("env-1").forEach((queryKey) =>
      expect(invalidate).toHaveBeenCalledWith({ queryKey }),
    );
  });

  // A 404 means the row is already gone server-side, so the list on screen is
  // the stale one — refetching is exactly what reconciles it. Invalidating
  // only on success left the row there, refusing every retry the same way.
  it("still reconciles the list when the remove 404s because the row is already gone", async () => {
    deleteAppliedEvaluation.mockRejectedValue({
      detail: "Not found",
      statusCode: 404,
    });
    const { queryClient, Wrapper } = makeWrapper();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useRemoveAppliedEvaluation(), {
      wrapper: Wrapper,
    });

    result.current.mutate({ id: "env-1", evalConfigId: "cfg-1" });

    await waitFor(() => expect(result.current.isError).toBe(true));
    KEYS("env-1").forEach((queryKey) =>
      expect(invalidate).toHaveBeenCalledWith({ queryKey }),
    );
  });
});

describe("useEnvironmentRunTest", () => {
  it("reads the run test's own eval configs, result columns included", async () => {
    const axios = (await import("src/utils/axios")).default;
    axios.get.mockResolvedValue({
      data: {
        simulate_eval_configs_detail: [
          { id: "c1", name: "a", template_id: "t1", mapping: {} },
        ],
      },
    });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(
      () => useEnvironmentRunTest("rt-1", { enabled: true }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith("/simulate/run-tests/rt-1/", {
      signal: expect.any(AbortSignal),
    });
    expect(result.current.data).toEqual([
      { id: "c1", name: "a", template_id: "t1", mapping: {} },
    ]);
  });
});

describe("useAddRunTestEval", () => {
  it("posts one config to the run test's add endpoint and refreshes both the run test and environment detail", async () => {
    const axios = (await import("src/utils/axios")).default;
    axios.post.mockResolvedValue({ data: {} });
    const { queryClient, Wrapper } = makeWrapper();
    queryClient.setQueryData(["harness-environment", "env-1"], { id: "env-1" });
    queryClient.setQueryData(["harness-environment", "env-other"], {
      id: "env-other",
    });
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useAddRunTestEval(), {
      wrapper: Wrapper,
    });
    const body = {
      template_id: "t1",
      name: "mine",
      mapping: { output: "call.transcript" },
    };
    await result.current.mutateAsync({ envId: "env-1", runTestId: "rt-1", body });
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/run-tests/rt-1/eval-configs/",
      { evaluations_config: [body] },
    );
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: environmentRunTestKey("rt-1"),
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["harness-environment", "env-1"],
    });
    expect(
      queryClient.getQueryState(["harness-environment", "env-1"])?.isInvalidated,
    ).toBe(true);
    expect(
      queryClient.getQueryState(["harness-environment", "env-other"])
        ?.isInvalidated,
    ).toBe(false);
  });

  it("falls back to invalidating all harness-environment details when envId is omitted", async () => {
    const axios = (await import("src/utils/axios")).default;
    axios.post.mockResolvedValue({ data: {} });
    const { queryClient, Wrapper } = makeWrapper();
    queryClient.setQueryData(["harness-environment", "env-1"], { id: "env-1" });
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useAddRunTestEval(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({
      runTestId: "rt-1",
      body: { template_id: "t1", name: "mine", mapping: { output: "call.transcript" } },
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["harness-environment"],
    });
    expect(
      queryClient.getQueryState(["harness-environment", "env-1"])?.isInvalidated,
    ).toBe(true);
  });

  it("does not block mutateAsync on background refetch promises", async () => {
    const axios = (await import("src/utils/axios")).default;
    axios.post.mockResolvedValue({ data: {} });
    const { queryClient, Wrapper } = makeWrapper();
    vi.spyOn(queryClient, "invalidateQueries").mockReturnValue(
      new Promise(() => {}),
    );
    const { result } = renderHook(() => useAddRunTestEval(), {
      wrapper: Wrapper,
    });
    const settled = await Promise.race([
      result.current
        .mutateAsync({
          envId: "env-1",
          runTestId: "rt-1",
          body: {
            template_id: "t1",
            name: "mine",
            mapping: { output: "call.transcript" },
          },
        })
        .then(() => "resolved"),
      new Promise((resolve) => setTimeout(() => resolve("blocked"), 50)),
    ]);
    expect(settled).toBe("resolved");
  });

  it("suppresses the global error toast so the drawer's own refusal message is the only one shown", async () => {
    const axios = (await import("src/utils/axios")).default;
    axios.post.mockRejectedValueOnce({ detail: "already exists" });
    const { queryClient, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useAddRunTestEval(), {
      wrapper: Wrapper,
    });
    await expect(
      result.current.mutateAsync({ runTestId: "rt-1", body: {} }),
    ).rejects.toBeTruthy();
    expect(
      queryClient.getMutationCache().getAll().at(-1)?.options.meta,
    ).toEqual({ errorHandled: true });
  });

  it("does not read the run test until it is known and wanted", async () => {
    const axios = (await import("src/utils/axios")).default;
    axios.get.mockClear();
    const { Wrapper } = makeWrapper();
    renderHook(() => useEnvironmentRunTest("", { enabled: true }), {
      wrapper: Wrapper,
    });
    renderHook(() => useEnvironmentRunTest("rt-1", { enabled: false }), {
      wrapper: Wrapper,
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(axios.get).not.toHaveBeenCalled();
  });
});

describe("dead offer-list exports", () => {
  it("no longer exports the offer-list hooks", async () => {
    const mod = await import("../environments");
    for (const k of [
      "useAvailableEvaluations",
      "availableEvaluationsKey",
      "useAddEvaluation",
    ]) {
      expect(mod[k]).toBeUndefined();
    }
    const h = await vi.importActual(
      "src/api/simulate-environments/harnessEnvironments",
    );
    for (const k of ["getAvailableEvaluations", "addEvaluation"]) {
      expect(h[k]).toBeUndefined();
    }
  });
});

describe("useRemoveAppliedEvaluation — effect on a cached run test", () => {
  it("marks a cached run test's eval list stale after a remove", async () => {
    deleteAppliedEvaluation.mockResolvedValue(undefined);
    const { queryClient, Wrapper } = makeWrapper();
    queryClient.setQueryData(environmentRunTestKey("rt-1"), {
      simulate_eval_configs_detail: [],
    });
    const { result } = renderHook(() => useRemoveAppliedEvaluation(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({ id: "env-1", evalConfigId: "cfg-1" });
    expect(
      queryClient.getQueryState(environmentRunTestKey("rt-1")).isInvalidated,
    ).toBe(true);
  });
});

describe("useEnvironmentRunTest — failure display", () => {
  it("leaves a failed read to the drawer's own message, without the global toast", async () => {
    const { queryClient, Wrapper } = makeWrapper();
    renderHook(() => useEnvironmentRunTest("rt-1"), { wrapper: Wrapper });
    expect(
      queryClient
        .getQueryCache()
        .find({ queryKey: environmentRunTestKey("rt-1") }).options.meta,
    ).toEqual({ errorHandled: true });
  });
});
