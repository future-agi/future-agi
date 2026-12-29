import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";

// The app's global error toast, recorded.
const toast = vi.hoisted(() => vi.fn());
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const { withFakeFixRunsApi } = await import(
    "src/api/simulate-environments/__tests__/fixtures/fixRunsApi"
  );
  return withFakeFixRunsApi(await importOriginal());
});

const capability = vi.hoisted(() => ({ allowed: true }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: capability.allowed, isLoading: false }),
}));

const axios = (await import("src/utils/axios")).default;
const {
  FIX_RUN_FIXTURES,
  fixtureFixRun,
  resetFixRunFixtures,
  updateFixtureFixRun,
} = await import("./fixtures/fixRuns");
const {
  useEnvironmentFixRuns,
  useWorkspaceFixRuns,
  refreshFixRuns,
  WORKSPACE_FIX_RUNS_KEY,
  fixRunsKey,
  FIX_RUNS_PAGE_SIZE,
  useFixRun,
  fixRunKey,
  fixPollInterval,
  FIX_POLL_MS,
  FIX_POLL_FALLBACK_MS,
  FIX_POLL_DISCONNECTED_MS,
  fixErrorOf,
  collectAllCalls,
  checkRunsForScenarios,
  shipCandidate,
  epochTargets,
  epochTargetsNote,
} = await import("../fixRuns");

describe("Run Epoch's starting cases", () => {
  const scenario = (key, evidence, failing = true) => ({
    key,
    evidence_import_id: evidence,
    failing_sub_goals: failing ? ["booked"] : [],
  });
  const options = (min, scenarios) => ({
    limits: { scenarios_min: min },
    scenarios,
  });

  it("takes only the imported failing cases when they reach the minimum", () => {
    const got = epochTargets(
      options(2, [
        scenario("a", "i1"),
        scenario("x", null),
        scenario("b", "i1"),
      ]),
    );
    expect(got).toEqual({ imported: ["a", "b"], added: [], keys: ["a", "b"] });
    expect(epochTargetsNote(got)).toBe(
      "2 failing scenarios from imported evidence",
    );
  });

  it("tops up with the run's other failing cases when short, imported first", () => {
    const got = epochTargets(
      options(3, [
        scenario("x", null),
        scenario("y", null, false),
        scenario("a", "i1"),
        scenario("z", null),
      ]),
    );
    expect(got.keys).toEqual(["a", "x", "z"]);
    expect(got.added).toEqual(["x", "z"]);
    expect(epochTargetsNote(got)).toBe(
      "1 from imported evidence, 2 more failing scenarios from this run to reach the minimum",
    );
  });

  it("never adds past the minimum", () => {
    const got = epochTargets(
      options(2, [
        scenario("a", "i1"),
        ...["p", "q", "r"].map((k) => scenario(k, null)),
      ]),
    );
    expect(got.keys).toEqual(["a", "p"]);
  });

  it("adds what there is when the run has too few failing cases; the form says why", () => {
    const got = epochTargets(
      options(5, [scenario("a", "i1"), scenario("x", null)]),
    );
    expect(got.keys).toEqual(["a", "x"]);
  });

  it("adds nothing without a minimum (before the launch limits exist)", () => {
    const got = epochTargets({
      scenarios: [scenario("a", "i1"), scenario("x", null)],
    });
    expect(got.keys).toEqual(["a"]);
  });
});

const makeWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

describe("fix-run list", () => {
  beforeEach(() => {
    axios.get.mockClear();
    resetFixRunFixtures();
    capability.allowed = true;
  });

  it("asks for one 1-based page and reports the server's total", async () => {
    const { result } = renderHook(
      () => useEnvironmentFixRuns("env-1", { page: 1, pageSize: 10 }),
      { wrapper: makeWrapper() },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(axios.get).toHaveBeenCalledWith("/simulate/api/agent-fix-runs/", {
      params: { environment_id: "env-1", page: 2, limit: 10 },
      signal: expect.any(AbortSignal),
    });
    expect(result.current.fixes).toHaveLength(FIX_RUN_FIXTURES.length - 10);
    expect(result.current.count).toBe(FIX_RUN_FIXTURES.length);
  });

  it("asks the server for the filter's states, one page at a time", async () => {
    const live = ["queued", "running", "stopping"];
    const { result } = renderHook(
      () => useEnvironmentFixRuns("env-1", { states: live }),
      { wrapper: makeWrapper() },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(axios.get).toHaveBeenCalledWith("/simulate/api/agent-fix-runs/", {
      params: {
        environment_id: "env-1",
        page: 1,
        limit: 25,
        state: "queued,running,stopping",
      },
      signal: expect.any(AbortSignal),
    });
    const expected = FIX_RUN_FIXTURES.filter((f) => live.includes(f.state));
    expect(result.current.count).toBe(expected.length);
    expect(result.current.fixes.map((f) => f.id).sort()).toEqual(
      expected.map((f) => f.id).sort(),
    );
  });

  it("steps past the end quietly: no toast and no retry of a 404", async () => {
    const { handleError } = await import("src/utils/queryErrorHandler");
    // The app's client: its cache toasts every failed read, and it retries once.
    const client = new QueryClient({
      queryCache: new QueryCache({ onError: handleError }),
      defaultOptions: { queries: { retry: 1, retryDelay: 0 } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    toast.mockClear();
    const { result } = renderHook(
      () => useEnvironmentFixRuns("env-1", { page: 5, pageSize: 25 }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.error).toBeTruthy());
    expect(result.current.error.statusCode).toBe(404);
    expect(toast).not.toHaveBeenCalled();
    const pageReads = axios.get.mock.calls.filter(
      ([url, config]) =>
        url === "/simulate/api/agent-fix-runs/" && config.params.page === 6,
    );
    expect(pageReads).toHaveLength(1);
  });

  it("never shows another environment's fixes while its own load", async () => {
    const { result, rerender } = renderHook(
      ({ envId }) => useEnvironmentFixRuns(envId),
      { wrapper: makeWrapper(), initialProps: { envId: "env-1" } },
    );
    await waitFor(() => expect(result.current.fixes.length).toBeGreaterThan(0));
    rerender({ envId: "env-2" });
    expect(result.current.fixes).toEqual([]);
  });

  it("never shows the last filter's fixes while another filter loads", async () => {
    const { result, rerender } = renderHook(
      ({ states }) => useEnvironmentFixRuns("env-1", { states }),
      { wrapper: makeWrapper(), initialProps: { states: ["ready"] } },
    );
    await waitFor(() => expect(result.current.fixes.length).toBeGreaterThan(0));
    rerender({ states: ["failed"] });
    expect(result.current.fixes).toEqual([]);
    await waitFor(() =>
      expect(result.current.fixes.map((f) => f.state)).toEqual(["failed"]),
    );
  });

  it("refreshes a list of other statuses once a live fix it lacks ends", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    // The workspace's unfiltered list, and the Epochs tab filtered to Ready.
    const { result } = renderHook(
      () => ({
        all: useEnvironmentFixRuns("env-1"),
        ready: useEnvironmentFixRuns("env-1", { states: ["ready"] }),
      }),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(result.current.ready.fixes.length).toBeGreaterThan(0),
    );
    const readyIds = () => result.current.ready.fixes.map((f) => f.id);
    expect(readyIds()).not.toContain("fix-search");

    updateFixtureFixRun("fix-search", (f) => ({ ...f, state: "ready" }));
    // Only the unfiltered list polls (it shows a live fix): its next read.
    await client.refetchQueries({
      queryKey: fixRunsKey("env-1", 0, FIX_RUNS_PAGE_SIZE, []),
      exact: true,
    });
    await waitFor(() => expect(readyIds()).toContain("fix-search"));
  });

  it("the Epochs page asks for every environment, with its search, and reads the counts", async () => {
    const { result } = renderHook(
      () => useWorkspaceFixRuns({ search: "booking" }),
      { wrapper: makeWrapper() },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(axios.get).toHaveBeenCalledWith("/simulate/api/agent-fix-runs/", {
      params: { page: 1, limit: 25, search: "booking" },
      signal: expect.any(AbortSignal),
    });
    expect(result.current.environmentCounts).toEqual({
      "env-fixture": FIX_RUN_FIXTURES.length,
    });
  });

  it("the Epochs page keeps a page on screen while the next loads, never another filter's", async () => {
    const { result, rerender } = renderHook(
      (props) => useWorkspaceFixRuns({ pageSize: 10, ...props }),
      { wrapper: makeWrapper(), initialProps: { page: 0, search: "" } },
    );
    await waitFor(() => expect(result.current.fixes.length).toBe(10));
    const first = result.current.fixes.map((f) => f.id);

    rerender({ page: 1, search: "" });
    expect(result.current.fixes.map((f) => f.id)).toEqual(first);

    rerender({ page: 1, search: "returns" });
    expect(result.current.fixes).toEqual([]);
  });

  it("refreshes the Epochs page's list with an environment's", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    const { result } = renderHook(() => useWorkspaceFixRuns(), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    const reads = () =>
      axios.get.mock.calls.filter(
        ([url, config]) =>
          url === "/simulate/api/agent-fix-runs/" &&
          !config.params.environment_id,
      ).length;
    const before = reads();

    // What launch, stop, retry and shipping call once they succeed.
    refreshFixRuns(client, "env-fixture");
    await waitFor(() => expect(reads()).toBe(before + 1));
  });

  it("an epoch that ends on the Epochs page refreshes its environment's other lists", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    // The Epochs page, and that environment's Epochs tab filtered to Ready.
    const { result } = renderHook(
      () => ({
        page: useWorkspaceFixRuns(),
        ready: useEnvironmentFixRuns("env-fixture", { states: ["ready"] }),
      }),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(result.current.ready.fixes.length).toBeGreaterThan(0),
    );
    const readyIds = () => result.current.ready.fixes.map((f) => f.id);
    expect(readyIds()).not.toContain("fix-search");

    updateFixtureFixRun("fix-search", (f) => ({ ...f, state: "ready" }));
    // Only the Epochs page polls here (it shows a live fix): its next read.
    await client.refetchQueries({ queryKey: WORKSPACE_FIX_RUNS_KEY });
    await waitFor(() => expect(readyIds()).toContain("fix-search"));
  });

  it("asks nothing when the org lacks Fix my agent", async () => {
    capability.allowed = false;
    const { result } = renderHook(() => useEnvironmentFixRuns("env-1"), {
      wrapper: makeWrapper(),
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(axios.get).not.toHaveBeenCalled();
    expect(result.current.count).toBe(0);
  });

  it("polls only while the fix is live and backs off when WS is connected", () => {
    expect(FIX_POLL_DISCONNECTED_MS).toBe(15000);
    expect(FIX_POLL_FALLBACK_MS).toBe(60000);
    expect(FIX_POLL_MS).toBe(FIX_POLL_FALLBACK_MS);
    ["queued", "running", "stopping"].forEach((state) => {
      expect(fixPollInterval({ state })).toBe(FIX_POLL_DISCONNECTED_MS);
      expect(fixPollInterval({ state }, { socketConnected: true })).toBe(
        FIX_POLL_FALLBACK_MS,
      );
    });
    [
      "ready",
      "no_improvement",
      "not_reproduced",
      "out_of_budget",
      "out_of_time",
      "stopped",
      "failed",
    ].forEach((state) => {
      expect(fixPollInterval({ state })).toBe(false);
      expect(fixPollInterval({ state }, { socketConnected: true })).toBe(false);
    });
  });

  it("polls a finished fix while its winner's evals are grading", () => {
    expect(fixPollInterval({ state: "ready", eval_grading: "pending" })).toBe(
      FIX_POLL_DISCONNECTED_MS,
    );
    expect(
      fixPollInterval(
        { state: "ready", eval_grading: "pending" },
        { socketConnected: true },
      ),
    ).toBe(FIX_POLL_FALLBACK_MS);
    ["done", "incomplete", "none"].forEach((grading) =>
      expect(fixPollInterval({ state: "ready", eval_grading: grading })).toBe(
        false,
      ),
    );
  });
});

describe("shipCandidate", () => {
  it.each([
    ["activated", "activated"],
    ["already_default", "already_default"],
    ["validating", "validating"],
  ])("reads a make-default %s as %s", async (outcome, kind) => {
    const post = vi
      .spyOn(axios, "post")
      .mockResolvedValueOnce({ data: { outcome } });

    const shipped = await shipCandidate(
      { id: "f1", agent: { kind: "archive" } },
      "c1",
    );

    expect(shipped).toEqual({ kind });
    post.mockRestore();
  });
});

describe("fixErrorOf", () => {
  it("reads the code and message from the app's or axios's error shape", () => {
    expect(
      fixErrorOf({
        statusCode: 409,
        error: "fix_candidate_not_activated",
        message: "Could not activate v9",
      }),
    ).toEqual({
      code: "fix_candidate_not_activated",
      message: "Could not activate v9",
      offerPatch: false,
    });
    expect(
      fixErrorOf({
        response: {
          status: 422,
          data: { error: "fix_candidate_not_proven", message: "m" },
        },
      }).code,
    ).toBe("fix_candidate_not_proven");
  });

  it.each([
    "fix_github_not_connected",
    "fix_github_commit_unknown",
    "github_repository_invalid",
  ])("offers the patch on %s", (code) => {
    expect(
      fixErrorOf({ statusCode: 422, error: code, message: "m" }).offerPatch,
    ).toBe(true);
  });

  it("tells an entitlement 402 from a usage 402", () => {
    expect(
      fixErrorOf({
        statusCode: 402,
        upgrade_required: true,
        error: { code: "x", message: "Fix my agent is not on your plan" },
      }),
    ).toEqual({
      code: "entitlement",
      message: "Fix my agent is not on your plan",
      offerPatch: false,
    });
    expect(
      fixErrorOf({
        statusCode: 402,
        error_code: "usage_limit",
        message: "Credit limit reached",
      }),
    ).toEqual({
      code: "usage",
      message: "Credit limit reached",
      offerPatch: false,
    });
  });

  it("falls back to usage or entitlement when 402 error is human prose", () => {
    expect(
      fixErrorOf({
        statusCode: 402,
        error: "Insufficient credits to run this epoch.",
        message: "Insufficient credits to run this epoch.",
      }),
    ).toEqual({
      code: "usage",
      message: "Insufficient credits to run this epoch.",
      offerPatch: false,
    });
    expect(
      fixErrorOf({
        statusCode: 402,
        upgrade_required: true,
        error: "Run Epoch is not included on your current plan.",
        message: "Run Epoch is not included on your current plan.",
      }),
    ).toEqual({
      code: "entitlement",
      message: "Run Epoch is not included on your current plan.",
      offerPatch: false,
    });
  });

  it("preserves specific 402 and 429 quota and rate-limit error codes", () => {
    expect(
      fixErrorOf({
        statusCode: 402,
        error: "fix_org_monthly_quota_exceeded",
        upgrade_required: true,
        message: "Your plan includes 3 epochs per month (3 used).",
      }),
    ).toEqual({
      code: "fix_org_monthly_quota_exceeded",
      message: "Your plan includes 3 epochs per month (3 used).",
      offerPatch: false,
    });
    expect(
      fixErrorOf({
        response: {
          status: 402,
          data: {
            error: "fix_org_spend_cap_exceeded",
            message: "Spend cap exceeded.",
          },
        },
      }),
    ).toEqual({
      code: "fix_org_spend_cap_exceeded",
      message: "Spend cap exceeded.",
      offerPatch: false,
    });
    expect(
      fixErrorOf({
        statusCode: 429,
        error: "fix_org_queue_limit_exceeded",
        message: "Too many queued epochs.",
      }),
    ).toEqual({
      code: "fix_org_queue_limit_exceeded",
      message: "Too many queued epochs.",
      offerPatch: false,
    });
    expect(
      fixErrorOf({
        statusCode: 429,
        error: "fix_start_rate_limited",
        message: "Too many epochs started this hour (3/hr).",
      }),
    ).toEqual({
      code: "fix_start_rate_limited",
      message: "Too many epochs started this hour (3/hr).",
      offerPatch: false,
    });
  });
});

describe("Scenarios tab data", () => {
  it("counts every fix-level check run as baseline and reads every page of calls", async () => {
    const fix = structuredClone(fixtureFixRun("fix-ready-archive"));
    fix.check_runs = [
      { run_id: "rt", test_execution_id: "te-b1", label: "baseline-r1" },
      { run_id: "rt", test_execution_id: "te-b2", label: "base-2" },
    ];
    expect(
      checkRunsForScenarios(fix, "fix-ready-archive-c3").before.map(
        (r) => r.test_execution_id,
      ),
    ).toEqual(["te-b1", "te-b2"]);

    const pages = { 1: 200, 2: 200, 3: 37 };
    const fetchPage = vi.fn(async (page) => ({
      count: 437,
      results: Array.from({ length: pages[page] || 0 }, (_, i) => ({
        id: `${page}-${i}`,
      })),
    }));
    expect(await collectAllCalls(fetchPage, 200)).toHaveLength(437);
    expect(fetchPage).toHaveBeenCalledTimes(3);
  });
});

describe("Epoch WebSocket integration", () => {
  class FakeSocket {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSING = 2;
    static CLOSED = 3;
    static instances = [];

    constructor(url, protocols) {
      this.url = url;
      this.protocols = protocols;
      this.readyState = FakeSocket.CONNECTING;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this.onclose = null;
      FakeSocket.instances.push(this);
    }

    send() {}

    close() {
      this.readyState = FakeSocket.CLOSED;
    }

    open() {
      this.readyState = FakeSocket.OPEN;
      this.onopen?.({});
    }

    emitMessage(payload) {
      this.onmessage?.({ data: JSON.stringify(payload) });
    }

    emitClose(code) {
      this.readyState = FakeSocket.CLOSED;
      this.onclose?.({ code });
    }
  }

  let originalWebSocket;

  beforeEach(() => {
    axios.get.mockClear();
    resetFixRunFixtures();
    capability.allowed = true;
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeSocket;
    FakeSocket.instances = [];
    localStorage.setItem("accessToken", "ws-test-token");
    // The signed-in tab knows its account, so its socket opens at once.
    sessionStorage.setItem("currentUserId", "u1");
  });

  afterEach(async () => {
    const { __resetEpochSocketForTests } = await import(
      "src/hooks/useEpochSocket"
    );
    __resetEpochSocketForTests();
    globalThis.WebSocket = originalWebSocket;
    localStorage.clear();
    sessionStorage.removeItem("currentUserId");
    vi.useRealTimers();
  });

  it("drops poll cadence from 15s to 60s when socket connects and invalidates on epoch_update and reconnect", async () => {
    const { act } = await import("@testing-library/react");
    vi.useFakeTimers();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };

    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useFixRun("fix-search"), {
      wrapper: Wrapper,
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.fix?.state).toBe("running");
    expect(FakeSocket.instances).toHaveLength(1);

    // While disconnected, polling runs every 15s
    const callsDisconnected = axios.get.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_100);
    });
    expect(axios.get.mock.calls.length).toBeGreaterThan(callsDisconnected);

    // Once WS connects, polling backs off to 60s
    const ws = FakeSocket.instances[0];
    act(() => ws.open());
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    const callsBefore = axios.get.mock.calls.length;

    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(axios.get.mock.calls.length).toBe(callsBefore);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(40_500);
    });
    expect(axios.get.mock.calls.length).toBeGreaterThan(callsBefore);

    // Unrelated fix_run_id does not invalidate
    invalidateSpy.mockClear();
    act(() => {
      ws.emitMessage({
        type: "epoch_update",
        data: {
          event: "stage_changed",
          fix_run_id: "other-fix",
          environment_id: "env-1",
          workspace_id: null,
          state: "running",
          stage: "diagnose",
          step: "diagnose",
        },
      });
    });
    expect(invalidateSpy).not.toHaveBeenCalled();

    // Matching fix_run_id invalidates fixRunKey
    act(() => {
      ws.emitMessage({
        type: "epoch_update",
        data: {
          event: "stage_changed",
          fix_run_id: "fix-search",
          environment_id: "env-1",
          workspace_id: null,
          state: "running",
          stage: "diagnose",
          step: "diagnose",
        },
      });
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: fixRunKey("fix-search"),
    });

    // Transient disconnect + reconnect triggers one catch-up invalidation
    invalidateSpy.mockClear();
    act(() => ws.emitClose(1006));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(FakeSocket.instances).toHaveLength(2);
    act(() => FakeSocket.instances[1].open());
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: fixRunKey("fix-search"),
    });
  });

  it("invalidates queued fix on epoch_queue_changed after jitter", async () => {
    const { act } = await import("@testing-library/react");
    vi.useFakeTimers();
    updateFixtureFixRun("fix-search", (f) => ({ ...f, state: "queued" }));

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };

    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useFixRun("fix-search"), {
      wrapper: Wrapper,
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.fix?.state).toBe("queued");
    expect(FakeSocket.instances).toHaveLength(1);

    const ws = FakeSocket.instances[0];
    act(() => ws.open());
    invalidateSpy.mockClear();

    act(() => {
      ws.emitMessage({
        type: "epoch_queue_changed",
        data: { affected_fix_run_ids: ["fix-search"] },
      });
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: fixRunKey("fix-search"),
    });
  });

  it("debounces list refresh in useWorkspaceFixRuns and drops poll cadence to 60s", async () => {
    const { act } = await import("@testing-library/react");
    vi.useFakeTimers();
    updateFixtureFixRun("fix-search", (f) => ({ ...f, state: "running" }));

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };

    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(
      () => useWorkspaceFixRuns({ page: 0, states: [] }),
      { wrapper: Wrapper },
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.fixes.length).toBeGreaterThan(0);
    expect(FakeSocket.instances).toHaveLength(1);

    const ws = FakeSocket.instances[0];
    act(() => ws.open());
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });

    const callsBefore = axios.get.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(axios.get.mock.calls.length).toBe(callsBefore);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(40_500);
    });
    expect(axios.get.mock.calls.length).toBeGreaterThan(callsBefore);

    invalidateSpy.mockClear();
    act(() => {
      ws.emitMessage({
        type: "epoch_update",
        data: {
          event: "stage_changed",
          fix_run_id: "fix-search",
          environment_id: "env-1",
          workspace_id: null,
          state: "running",
          stage: "diagnose",
          step: "diagnose",
        },
      });
      ws.emitMessage({
        type: "epoch_update",
        data: {
          event: "stage_changed",
          fix_run_id: "fix-search",
          environment_id: "env-1",
          workspace_id: null,
          state: "running",
          stage: "fix",
          step: "fix",
        },
      });
    });

    expect(invalidateSpy).not.toHaveBeenCalled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: WORKSPACE_FIX_RUNS_KEY,
    });
  });

  it("adds randomized jitter to epoch_update list refetch debounce so tabs do not synchronize", async () => {
    const { act } = await import("@testing-library/react");
    vi.useFakeTimers();
    const randomSpy = vi.spyOn(Math, "random").mockReturnValue(0.9);
    try {
      updateFixtureFixRun("fix-search", (f) => ({ ...f, state: "running" }));

      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const Wrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      Wrapper.propTypes = { children: PropTypes.node };

      const invalidateSpy = vi.spyOn(client, "invalidateQueries");
      renderHook(() => useWorkspaceFixRuns({ page: 0, states: [] }), {
        wrapper: Wrapper,
      });

      await act(async () => {
        await vi.advanceTimersByTimeAsync(10);
      });
      const ws = FakeSocket.instances[0];
      act(() => ws.open());
      invalidateSpy.mockClear();

      act(() => {
        ws.emitMessage({
          type: "epoch_update",
          data: {
            event: "stage_changed",
            fix_run_id: "fix-search",
            environment_id: "env-1",
            workspace_id: null,
            state: "running",
            stage: "diagnose",
            step: "diagnose",
          },
        });
      });

      // With Math.random() === 0.9, delay is 400 + floor(0.9 * 1100) = 1390ms,
      // so it must not fire at the legacy fixed 400ms mark.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(450);
      });
      expect(invalidateSpy).not.toHaveBeenCalled();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: WORKSPACE_FIX_RUNS_KEY,
      });
    } finally {
      randomSpy.mockRestore();
    }
  });

  it("ignores epoch_update with mismatched or missing environment_id in useEnvironmentFixRuns", async () => {
    const { act } = await import("@testing-library/react");
    vi.useFakeTimers();
    const randomSpy = vi.spyOn(Math, "random").mockReturnValue(0);
    try {
      updateFixtureFixRun("fix-search", (f) => ({ ...f, state: "running" }));

      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const Wrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      Wrapper.propTypes = { children: PropTypes.node };

      const invalidateSpy = vi.spyOn(client, "invalidateQueries");
      renderHook(
        () => useEnvironmentFixRuns("env-fixture", { page: 0, states: [] }),
        {
          wrapper: Wrapper,
        },
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(10);
      });
      const ws = FakeSocket.instances[0];
      act(() => ws.open());
      invalidateSpy.mockClear();

      act(() => {
        ws.emitMessage({
          type: "epoch_update",
          data: {
            event: "stage_changed",
            fix_run_id: "fix-search",
            environment_id: "env-other",
            state: "running",
          },
        });
        ws.emitMessage({
          type: "epoch_update",
          data: {
            event: "stage_changed",
            fix_run_id: "fix-search",
            environment_id: null,
            state: "running",
          },
        });
      });

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1600);
      });
      expect(invalidateSpy).not.toHaveBeenCalled();

      act(() => {
        ws.emitMessage({
          type: "epoch_update",
          data: {
            event: "stage_changed",
            fix_run_id: "fix-search",
            environment_id: "env-fixture",
            state: "running",
          },
        });
      });

      await act(async () => {
        await vi.advanceTimersByTimeAsync(500);
      });
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: fixRunsKey("env-fixture"),
      });
    } finally {
      randomSpy.mockRestore();
    }
  });
});
