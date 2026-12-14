import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import type {
  RunCostDetailApi,
  RunCostSummaryApi,
} from "src/generated/api-contracts/api.schemas";

const runDetailState = {
  identity: null as Record<string, unknown> | null,
};
const costDetailState = {
  data: null as RunCostDetailApi | null,
};

vi.mock("src/api/simulate-environments/runDetail", async (orig) => ({
  ...(await orig()),
  useRunDetail: () => ({
    identity: runDetailState.identity,
    stats: {
      total: 10,
      passed: 6,
      failed: 4,
      connected: 10,
      failingCalls: 4,
      agentType: "text",
    },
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

vi.mock("src/api/simulate-environments/runCost", async (orig) => ({
  ...(await orig()),
  useRunCostDetail: () => ({
    data: costDetailState.data,
    isLoading: false,
  }),
}));

vi.mock("src/api/simulate-environments/runPolicy", () => ({
  useSimulationRunPolicy: () => ({
    data: { max_run_credits: 5000, billing_active: true, can_edit: true },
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

vi.mock("../trace/RunTraceTable", () => ({ default: () => <div /> }));
vi.mock("../ReliabilityHeadline", () => ({ default: () => null }));

const { default: RunDetail } = await import("../RunDetail");

function makeIdentity(cost: RunCostSummaryApi | null) {
  return {
    id: "exec-1",
    executionId: "exec-1",
    ordinal: 2,
    letter: "2",
    color: "data.1",
    name: "Refunds line",
    status: "passed",
    runState: "finished",
    executionStatus: "completed",
    scoringPending: false,
    resume: { resumable: true, finished: 4, unfinished: 6, history: [] },
    cost,
  };
}

function renderRunDetail() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <RunDetail
        env={{ id: "env-1", name: "Refunds line" }}
        backed
        testId="rt-1"
        executionId="exec-1"
      />
    </QueryClientProvider>,
  );
}

describe("RunDetail run cost header and stopped banner", () => {
  beforeEach(() => {
    costDetailState.data = {
      credits: 425,
      basis: "list_rate",
      state: "final",
      max_credits: 500,
      limit_reached_at: "2026-12-02T00:11:00Z",
      stopped_by: "run_limit",
      not_started: 6,
      final_credits: 425,
      cost_final_at: "2026-12-02T00:11:00Z",
      cost_adjusted_at: null,
      late_usage_credits: null,
      reason: null,
      by_action: [
        {
          action: "simulation",
          quantity: 500_000,
          unit: "tokens",
          rate_credits: 0.0004,
          credits: 200,
        },
        {
          action: "evaluations",
          quantity: null,
          unit: null,
          rate_credits: null,
          credits: 225,
        },
      ],
      not_in_total: [{ item: "not_started", count: 6 }],
      uncounted: ["error_localizer", "eval_only_reruns"],
    };
  });

  it("shows credits · final in header, opens Cost drawer on click, hides plain Resume, and shows StoppedAtLimitBanner", async () => {
    runDetailState.identity = makeIdentity(costDetailState.data);
    const user = userEvent.setup();
    renderRunDetail();

    const costBtn = screen.getByTestId("run-header-cost");
    expect(costBtn).toHaveTextContent("425 credits · final · limit 500");
    expect(screen.getByTestId("stopped-at-limit-banner")).toHaveTextContent(
      "Stopped at limit · 6 calls not started, not charged",
    );
    expect(screen.queryByRole("button", { name: /^Resume$/ })).toBeNull();

    await user.click(costBtn);
    expect(await screen.findByTestId("run-cost-drawer")).toBeVisible();
  });

  it("hides header cost and banner when billing_off", () => {
    runDetailState.identity = makeIdentity({
      ...costDetailState.data!,
      credits: null,
      reason: "billing_off",
    });
    renderRunDetail();

    expect(screen.queryByTestId("run-header-cost")).toBeNull();
    expect(screen.queryByTestId("stopped-at-limit-banner")).toBeNull();
  });

  it("omits the run limit suffix in header when max_credits is null", () => {
    runDetailState.identity = makeIdentity({
      ...costDetailState.data!,
      max_credits: null,
      limit_reached_at: null,
      stopped_by: null,
    });
    renderRunDetail();

    const costBtn = screen.getByTestId("run-header-cost");
    expect(costBtn).toHaveTextContent("425 credits · final");
    expect(costBtn).not.toHaveTextContent(/limit/);
  });

  it("surfaces the run limit in header even when credits are unavailable", () => {
    runDetailState.identity = makeIdentity({
      ...costDetailState.data!,
      credits: null,
      max_credits: 5000,
    });
    renderRunDetail();

    expect(screen.getByTestId("run-header-cost")).toHaveTextContent(
      "Cost unavailable · limit 5,000",
    );
  });

  it("formats numeric-string max_credits without falling back to limit 0", () => {
    runDetailState.identity = makeIdentity({
      ...costDetailState.data!,
      max_credits: "500" as unknown as number,
    });
    renderRunDetail();

    expect(screen.getByTestId("run-header-cost")).toHaveTextContent(
      "425 credits · final · limit 500",
    );
  });
});
