import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";

const mockGet = vi.fn();
const mockApiPath = vi.fn(
  (template: string, params: Record<string, string> = {}) =>
    template.replace(/\{([^}]+)\}/g, (_, key) =>
      encodeURIComponent(String(params[key])),
    ),
);

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args: unknown[]) => mockGet(...args),
  },
}));

vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template: string, params?: Record<string, string>) =>
    mockApiPath(template, params),
}));

import {
  RECENT_RUN_OUTCOME,
  TRIAL_OUTCOME,
  useScenarioRuns,
  type RecentRunSummary,
  type ScenarioRunDetail,
} from "src/api/simulate-environments/scenarioHistory";
import RecentRunsDots from "../RecentRunsDots";
import TrialsByRunPanel from "../TrialsByRunPanel";

function createQueryWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return function QueryWrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  };
}

const makeRun = (
  overrides: Partial<RecentRunSummary> = {},
): RecentRunSummary => ({
  test_execution_id: "exec-1",
  run_number: 1,
  outcome: RECENT_RUN_OUTCOME.PASSED,
  passed_trials: 3,
  failed_trials: 0,
  inconclusive_trials: 0,
  total_trials: 3,
  suite_version_id: "sv-4",
  suite_version_label: "v4",
  agent_version_label: "v2",
  stale: false,
  completed_at: "2026-12-03T10:00:00Z",
  ...overrides,
});

const makeRunDetail = (
  overrides: Partial<ScenarioRunDetail> = {},
): ScenarioRunDetail => ({
  ...makeRun(overrides),
  trials: [
    {
      trial_index: 1,
      call_execution_id: "call-1",
      outcome: TRIAL_OUTCOME.PASSED,
      comparable: true,
    },
    {
      trial_index: 2,
      call_execution_id: "call-2",
      outcome: TRIAL_OUTCOME.FAILED,
      comparable: true,
    },
    {
      trial_index: 3,
      call_execution_id: "call-3",
      outcome: TRIAL_OUTCOME.PASSED,
      comparable: false,
    },
  ],
  ...overrides,
});

describe("RecentRunsDots", () => {
  it("renders nothing when a scenario has never run", () => {
    const { container: emptyContainer } = render(
      <RecentRunsDots recentRuns={[]} />,
    );
    expect(emptyContainer).toBeEmptyDOMElement();

    const { container: nullContainer } = render(
      <RecentRunsDots recentRuns={null} />,
    );
    expect(nullContainer).toBeEmptyDOMElement();
  });

  it("renders at most the last 3 runs ordered oldest-to-latest with outcome states and hollow dot for stale runs", () => {
    // Backend returns newest-first: #12 (passed), #11 (flaky, stale), #10 (failed, stale), #9 (dropped)
    const recentRuns: RecentRunSummary[] = [
      makeRun({
        test_execution_id: "exec-12",
        run_number: 12,
        outcome: RECENT_RUN_OUTCOME.PASSED,
        passed_trials: 3,
        failed_trials: 0,
        total_trials: 3,
        stale: false,
      }),
      makeRun({
        test_execution_id: "exec-11",
        run_number: 11,
        outcome: RECENT_RUN_OUTCOME.FLAKY,
        passed_trials: 2,
        failed_trials: 1,
        total_trials: 3,
        stale: true,
      }),
      makeRun({
        test_execution_id: "exec-10",
        run_number: 10,
        outcome: RECENT_RUN_OUTCOME.FAILED,
        passed_trials: 0,
        failed_trials: 3,
        total_trials: 3,
        stale: true,
      }),
      makeRun({
        test_execution_id: "exec-9",
        run_number: 9,
        outcome: RECENT_RUN_OUTCOME.PASSED,
        stale: true,
      }),
    ];

    render(<RecentRunsDots recentRuns={recentRuns} />);

    const dots = screen.getAllByRole("img");
    expect(dots).toHaveLength(3);

    // Oldest-to-latest left-to-right: Run #10, Run #11, Run #12
    expect(dots[0]).toHaveAttribute("data-outcome", RECENT_RUN_OUTCOME.FAILED);
    expect(dots[0]).toHaveAttribute("data-stale", "true");
    expect(dots[0].getAttribute("aria-label")).toContain("Run #10");
    expect(dots[0].getAttribute("aria-label")).toContain(
      "earlier version of this scenario",
    );

    expect(dots[1]).toHaveAttribute("data-outcome", RECENT_RUN_OUTCOME.FLAKY);
    expect(dots[1]).toHaveAttribute("data-stale", "true");
    expect(dots[1].getAttribute("aria-label")).toContain("Run #11");
    expect(dots[1].getAttribute("aria-label")).toContain("2 of 3 trials");

    expect(dots[2]).toHaveAttribute("data-outcome", RECENT_RUN_OUTCOME.PASSED);
    expect(dots[2]).toHaveAttribute("data-stale", "false");
    expect(dots[2].getAttribute("aria-label")).toContain("Run #12");
    expect(dots[2].getAttribute("aria-label")).toContain("3 of 3 trials");
    expect(dots[2].getAttribute("aria-label")).toContain("suite v4");
    expect(dots[2].getAttribute("aria-label")).toContain("agent v2");
  });

  it("notes when a run played against a different agent version", () => {
    render(
      <RecentRunsDots
        recentRuns={[
          makeRun({
            test_execution_id: "exec-5",
            run_number: 5,
            agent_version_label: "v1",
            suite_version_label: null,
            total_trials: 1,
            passed_trials: 1,
          }),
        ]}
        currentAgentVersion="v2"
      />,
    );

    const dot = screen.getByRole("img");
    expect(dot.getAttribute("aria-label")).toContain("agent v1");
    expect(dot.getAttribute("aria-label")).toContain(
      "not the current agent (v2)",
    );
    expect(dot).toHaveAttribute("data-other-agent", "true");
  });
});

describe("TrialsByRunPanel", () => {
  it("returns nothing when there are no runs and not loading or errored", () => {
    const { container } = render(<TrialsByRunPanel runs={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders per-run trial dots, non-comparable marker, and summary text", () => {
    const runDetail = makeRunDetail({
      test_execution_id: "exec-12",
      run_number: 12,
      outcome: RECENT_RUN_OUTCOME.FLAKY,
      passed_trials: 1,
      failed_trials: 1,
      total_trials: 2,
      stale: false,
    });

    render(<TrialsByRunPanel runs={[runDetail]} truncated />);

    expect(screen.getByText("Trials by run")).toBeInTheDocument();
    expect(screen.getByText("Run 12")).toBeInTheDocument();
    expect(screen.getByText("1 of 2 passed · Flaky")).toBeInTheDocument();
    expect(screen.getByText("Showing latest 1 run")).toBeInTheDocument();

    const firstTrialDot = screen.getByRole("img", {
      name: /Run 12, trial 1, Passed/i,
    });
    expect(firstTrialDot).toHaveAttribute("data-outcome", TRIAL_OUTCOME.PASSED);
    const nonComparableTrialDot = screen.getByRole("img", {
      name: /Run 12, trial 3, Passed.*not comparable/i,
    });
    expect(nonComparableTrialDot).toHaveAttribute("data-comparable", "false");
  });

  it("renders loading and error retry states cleanly", async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();

    const { rerender } = render(<TrialsByRunPanel runs={[]} isLoading />);
    expect(screen.getByText("Trials by run")).toBeInTheDocument();
    expect(screen.getByTestId("trials-by-run-loading")).toBeInTheDocument();

    rerender(<TrialsByRunPanel runs={[]} isError onRetry={onRetry} />);
    expect(
      screen.getByText("Couldn\u2019t load trials by run."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });
});

describe("useScenarioRuns hook", () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockApiPath.mockClear();
  });

  it("calls the exact B1.2 scenario runs apiPath template and returns typed runs", async () => {
    const payload = {
      scenario_key: "refund_after_delivery",
      runs: [makeRunDetail()],
      truncated: false,
    };
    mockGet.mockResolvedValueOnce({ data: payload });

    const { result } = renderHook(
      () => useScenarioRuns("env-1", "refund_after_delivery", { limit: 10 }),
      { wrapper: createQueryWrapper() },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockApiPath).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/{id}/scenarios/{key}/runs/",
      { id: "env-1", key: "refund_after_delivery" },
    );
    expect(mockGet).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/scenarios/refund_after_delivery/runs/",
      { params: { limit: 10 }, signal: expect.any(AbortSignal) },
    );
    expect(result.current.data).toEqual(payload);
  });

  it("stays idle when envId or scenarioKey is missing", () => {
    const { result } = renderHook(() => useScenarioRuns(null, "k1"), {
      wrapper: createQueryWrapper(),
    });
    expect(result.current.fetchStatus).toBe("idle");
    expect(mockGet).not.toHaveBeenCalled();
  });

  it("surfaces API errors without swallowing them", async () => {
    mockGet.mockRejectedValueOnce(new Error("Network timeout"));

    const { result } = renderHook(
      () => useScenarioRuns("env-1", "refund_after_delivery"),
      { wrapper: createQueryWrapper() },
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect((result.current.error as Error).message).toBe("Network timeout");
    await act(async () => {});
  });
});
