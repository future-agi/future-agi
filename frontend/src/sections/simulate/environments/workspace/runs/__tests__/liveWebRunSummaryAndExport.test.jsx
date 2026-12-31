import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { enqueueSnackbar } from "notistack";

import { render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import {
  exportBody,
  exportRunResults,
} from "src/api/simulate-environments/runAnalytics";
import { runSummaryKey } from "src/api/simulate-environments/runCalls";

vi.mock("notistack", async (orig) => ({
  ...(await orig()),
  enqueueSnackbar: vi.fn(),
}));

const runDetailState = {
  identity: null,
  liveWebMetrics: null,
  hasStepTrajectories: true,
};

vi.mock("src/api/simulate-environments/runDetail", async (orig) => ({
  ...(await orig()),
  useRunDetail: () => ({
    identity: runDetailState.identity,
    stats: {
      total: 20,
      passed: 15,
      failed: 2,
      connected: 20,
      failingCalls: 2,
      agentType: "text",
    },
    liveWebMetrics: runDetailState.liveWebMetrics,
    hasStepTrajectories: runDetailState.hasStepTrajectories,
    isLoading: false,
  }),
  useOptimizationRuns: () => ({ runs: [], isLoading: false }),
  useDebugAnalysis: () => ({
    analysis: {
      status: "not_requested",
      clusters: [],
      oneOffs: [],
      summary: null,
    },
    isLoading: false,
  }),
}));

vi.mock("src/api/simulate-environments/rerunScenarios", () => ({
  useRerunCallsInRun: () => ({ mutate: vi.fn(), isPending: false }),
  useRerunEvalsInRun: () => ({ mutate: vi.fn(), isPending: false }),
  useResumeRun: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/api/simulate-environments/fixRuns", async (orig) => ({
  ...(await orig()),
  useFixLaunchOptions: () => ({ options: null }),
}));

vi.mock("src/hooks/useCapabilities", async (orig) => ({
  ...(await orig()),
  useCapabilities: () => ({ data: {} }),
  useFeatureAllowed: () => ({ allowed: false, isLoading: false }),
}));

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canRun: true, canEdit: true }),
}));

vi.mock("../detail/trace/RunTraceTable", () => ({ default: () => <div /> }));
vi.mock("../detail/ReliabilityHeadline", () => ({ default: () => null }));

const { default: RunDetail } = await import("../detail/RunDetail");

function makeIdentity(overrides = {}) {
  return {
    id: "exec-live-1",
    executionId: "exec-live-1",
    ordinal: 4,
    letter: "4",
    color: "data.1",
    name: "Live web checkout",
    status: "passed",
    runState: "finished",
    executionStatus: "completed",
    scoringPending: false,
    ...overrides,
  };
}

function renderRunDetail({
  executionId = "exec-live-1",
  queryClient = null,
} = {}) {
  const qc =
    queryClient ??
    new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <RunDetail
        env={{ id: "env-live-1", name: "Live web checkout" }}
        backed
        testId="rt-live-1"
        executionId={executionId}
      />
    </QueryClientProvider>,
  );
}

describe("live-web run export API", () => {
  let postSpy;
  let origCreateObjectURL;
  let origRevokeObjectURL;
  let clickSpy;
  let lastDownloadName;

  beforeEach(() => {
    lastDownloadName = null;
    postSpy = vi.spyOn(axios, "post").mockResolvedValue({
      data: new Blob(['{"episode":1}\n'], { type: "application/x-ndjson" }),
      headers: {},
    });
    origCreateObjectURL = URL.createObjectURL;
    origRevokeObjectURL = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn().mockReturnValue("blob:mock-export");
    URL.revokeObjectURL = vi.fn();
    clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function recordDownload() {
        lastDownloadName = this.download;
      });
  });

  afterEach(() => {
    postSpy.mockRestore();
    URL.createObjectURL = origCreateObjectURL;
    URL.revokeObjectURL = origRevokeObjectURL;
    clickSpy.mockRestore();
  });

  it("passes format=rlds_jsonl and include_unmeasured=false with .rlds.jsonl filename", async () => {
    await exportRunResults(
      "exec-42",
      {
        search: "pricing",
        filters: { goal: ["Checkout"], scenario_result: ["flaky"] },
      },
      { format: "rlds_jsonl" },
    );

    expect(postSpy).toHaveBeenCalledWith(
      endpoints.runResultsV3.export("exec-42"),
      {
        search: "pricing",
        filters: { goal: ["Checkout"] },
        format: "rlds_jsonl",
        include_unmeasured: false,
      },
      expect.objectContaining({
        responseType: "blob",
        validateStatus: expect.any(Function),
      }),
    );
    expect(lastDownloadName).toBe("simulation-run-exec-42.rlds.jsonl");
  });

  it("passes format=sft_jsonl and include_unmeasured=false with .sft.jsonl filename", async () => {
    await exportRunResults("exec-42", {}, { format: "sft_jsonl" });

    expect(postSpy).toHaveBeenCalledWith(
      endpoints.runResultsV3.export("exec-42"),
      {
        search: "",
        filters: {},
        format: "sft_jsonl",
        include_unmeasured: false,
      },
      expect.objectContaining({
        responseType: "blob",
        validateStatus: expect.any(Function),
      }),
    );
    expect(lastDownloadName).toBe("simulation-run-exec-42.sft.jsonl");
  });

  it("extracts JSON error detail from a 400 Blob response without dropping it in axios error handling", async () => {
    postSpy.mockResolvedValueOnce({
      status: 400,
      data: new Blob(['{"detail":"No step trajectories in this run."}'], {
        type: "application/json",
      }),
      headers: {},
    });

    await expect(
      exportRunResults("exec-42", {}, { format: "rlds_jsonl" }),
    ).rejects.toMatchObject({
      statusCode: 400,
      detail: "No step trajectories in this run.",
      message: "No step trajectories in this run.",
    });

    const config = postSpy.mock.calls[0][2];
    expect(config.validateStatus(200)).toBe(true);
    expect(config.validateStatus(400)).toBe(true);
    expect(config.validateStatus(401)).toBe(false);
    expect(config.validateStatus(403)).toBe(false);
    expect(config.validateStatus(500)).toBe(false);
  });

  it("keeps exportBody backwards-compatible when called without options", () => {
    expect(exportBody()).toEqual({ search: "", filters: {} });
  });
});

describe("RunDetail live-web summary strip and export menu", () => {
  let postSpy;
  let origCreateObjectURL;
  let origRevokeObjectURL;
  let clickSpy;

  beforeEach(() => {
    runDetailState.identity = makeIdentity();
    runDetailState.liveWebMetrics = null;
    runDetailState.hasStepTrajectories = true;
    enqueueSnackbar.mockClear();
    postSpy = vi.spyOn(axios, "post").mockResolvedValue({
      data: new Blob(["{}\n"], { type: "application/x-ndjson" }),
      headers: {},
    });
    origCreateObjectURL = URL.createObjectURL;
    origRevokeObjectURL = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn().mockReturnValue("blob:mock-export");
    URL.revokeObjectURL = vi.fn();
    clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
  });

  afterEach(() => {
    postSpy.mockRestore();
    URL.createObjectURL = origCreateObjectURL;
    URL.revokeObjectURL = origRevokeObjectURL;
    clickSpy.mockRestore();
  });

  it("renders Measured pass rate and Bot challenge rate chips when live_web_metrics are present", () => {
    runDetailState.liveWebMetrics = {
      measured_pass_rate: 0.85,
      bot_challenge_rate: 0.15,
      provider_error_rate: 0,
    };
    renderRunDetail();

    expect(screen.getByTestId("live-web-metrics-strip")).toBeInTheDocument();
    expect(screen.getByTestId("live-web-measured-pass-rate")).toHaveTextContent(
      "Measured pass rate: 85%",
    );
    expect(screen.getByTestId("live-web-bot-challenge-rate")).toHaveTextContent(
      "Bot challenge rate: 15%",
    );
  });

  it("keeps the live-web metrics strip hidden for non-live-web runs", () => {
    runDetailState.liveWebMetrics = null;
    renderRunDetail();

    expect(screen.queryByTestId("live-web-metrics-strip")).toBeNull();
  });

  it("does not mount a duplicate useQuery on runSummaryKey or overwrite its queryFn", async () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const summaryPayload = {
      execution: { id: "exec-live-1", summary: { total: 10 } },
      summary: {
        live_web_metrics: {
          measured_pass_rate: 0.9,
          bot_challenge_rate: 0.1,
          provider_error_rate: 0,
        },
      },
      requestedAt: 1,
    };
    const summaryFetcher = vi.fn().mockResolvedValue(summaryPayload);
    await qc.fetchQuery({
      queryKey: runSummaryKey("exec-live-1"),
      queryFn: summaryFetcher,
    });

    runDetailState.liveWebMetrics = summaryPayload.summary.live_web_metrics;
    renderRunDetail({ executionId: "exec-live-1", queryClient: qc });

    expect(screen.getByTestId("live-web-measured-pass-rate")).toHaveTextContent(
      "Measured pass rate: 90%",
    );
    expect(screen.getByTestId("live-web-bot-challenge-rate")).toHaveTextContent(
      "Bot challenge rate: 10%",
    );

    const cachedQuery = qc
      .getQueryCache()
      .find({ queryKey: runSummaryKey("exec-live-1") });
    expect(cachedQuery).toBeDefined();
    expect(cachedQuery.getObserversCount()).toBe(0);

    await qc.invalidateQueries({
      queryKey: runSummaryKey("exec-live-1"),
      refetchType: "all",
    });
    expect(summaryFetcher).toHaveBeenCalledTimes(2);
    expect(qc.getQueryData(runSummaryKey("exec-live-1"))).toEqual(
      summaryPayload,
    );
  });

  it("exports RLDS JSONL and SFT JSONL from the More actions menu", async () => {
    const user = userEvent.setup();
    renderRunDetail();

    await user.click(screen.getByRole("button", { name: "More actions" }));
    expect(screen.getByText("Export CSV")).toBeInTheDocument();
    expect(screen.getByText("Export RLDS (JSONL)")).toBeInTheDocument();
    expect(screen.getByText("Export SFT (JSONL)")).toBeInTheDocument();

    await user.click(screen.getByText("Export RLDS (JSONL)"));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        endpoints.runResultsV3.export("exec-live-1"),
        expect.objectContaining({
          format: "rlds_jsonl",
          include_unmeasured: false,
        }),
        expect.objectContaining({
          responseType: "blob",
          validateStatus: expect.any(Function),
        }),
      );
    });

    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(screen.getByText("Export SFT (JSONL)"));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        endpoints.runResultsV3.export("exec-live-1"),
        expect.objectContaining({
          format: "sft_jsonl",
          include_unmeasured: false,
        }),
        expect.objectContaining({
          responseType: "blob",
          validateStatus: expect.any(Function),
        }),
      );
    });
  });

  it.each([
    ["has none", false],
    ["has not said yet", null],
  ])(
    "offers only CSV when the run %s about step trajectories",
    async (_label, hasStepTrajectories) => {
      runDetailState.hasStepTrajectories = hasStepTrajectories;
      const user = userEvent.setup();
      renderRunDetail();

      await user.click(screen.getByRole("button", { name: "More actions" }));
      expect(screen.getByText("Export CSV")).toBeInTheDocument();
      expect(screen.queryByText("Export RLDS (JSONL)")).toBeNull();
      expect(screen.queryByText("Export SFT (JSONL)")).toBeNull();

      await user.click(screen.getByText("Export CSV"));
      await waitFor(() => {
        expect(postSpy).toHaveBeenCalledWith(
          endpoints.runResultsV3.export("exec-live-1"),
          expect.objectContaining({ format: "csv" }),
          expect.objectContaining({
            responseType: "blob",
            validateStatus: expect.any(Function),
          }),
        );
      });
    },
  );

  it("offers CSV, RLDS and SFT when the run has step trajectories", async () => {
    runDetailState.hasStepTrajectories = true;
    const user = userEvent.setup();
    renderRunDetail();

    await user.click(screen.getByRole("button", { name: "More actions" }));
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual([
      expect.stringContaining("Export CSV"),
      expect.stringContaining("Export RLDS (JSONL)"),
      expect.stringContaining("Export SFT (JSONL)"),
    ]);

    await user.click(screen.getByText("Export CSV"));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        endpoints.runResultsV3.export("exec-live-1"),
        expect.objectContaining({ format: "csv" }),
        expect.objectContaining({
          responseType: "blob",
          validateStatus: expect.any(Function),
        }),
      );
    });
    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith("Run export downloaded", {
        variant: "success",
      });
    });
  });

  it("surfaces a readable Blob JSON error and falls back cleanly on export failure", async () => {
    postSpy.mockResolvedValueOnce({
      status: 400,
      data: new Blob(['{"detail":"No step trajectories in this run."}'], {
        type: "application/json",
      }),
      headers: {},
    });
    const user = userEvent.setup();
    renderRunDetail();

    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(screen.getByText("Export RLDS (JSONL)"));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "No step trajectories in this run.",
        { variant: "error" },
      );
    });
    expect(screen.getByRole("button", { name: "More actions" })).toBeEnabled();

    postSpy.mockRejectedValueOnce({
      detail: "Export denied for workspace.",
      statusCode: 403,
    });
    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(screen.getByText("Export CSV"));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Export denied for workspace.",
        { variant: "error" },
      );
    });

    postSpy.mockRejectedValueOnce(new Error("Network Error"));
    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(screen.getByText("Export CSV"));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Run export could not be generated",
        { variant: "error" },
      );
    });
  });
});
