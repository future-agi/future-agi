import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, renderHook, waitFor } from "@testing-library/react";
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
  SCENARIO_HISTORY_KIND,
  useInfiniteScenarioHistory,
  type ScenarioHistoryItem,
} from "src/api/simulate-environments/scenarioHistory";
import ScenarioHistoryDrawer from "../ScenarioHistoryDrawer";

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

const SAMPLE_ITEMS: ScenarioHistoryItem[] = [
  {
    id: "run-12",
    kind: SCENARIO_HISTORY_KIND.RUN,
    occurred_at: "2026-12-03T10:15:00Z",
    title: "Run #12",
    summary: "All scenarios",
    actor: { id: "u-1", name: "Arjun Kapoor" },
    origin: null,
    version_label: "v4",
    status: "completed",
    scenario_count: 69,
    run_id: "r-12",
    test_execution_id: "exec-12",
    run_number: 12,
    pass_rate: 85,
    outcome_status: "passed",
  },
  {
    id: "sv-4",
    kind: SCENARIO_HISTORY_KIND.SUITE_VERSION,
    occurred_at: "2026-12-03T09:40:00Z",
    title: "Suite v4 saved",
    summary: "2 must-pass",
    actor: { id: "u-1", name: "Arjun Kapoor" },
    origin: "manual",
    version_label: "v4",
    status: "active",
    scenario_count: 2,
    run_id: null,
    test_execution_id: null,
    run_number: null,
    pass_rate: null,
    outcome_status: null,
  },
  {
    id: "ev-2",
    kind: SCENARIO_HISTORY_KIND.ENVIRONMENT_VERSION,
    occurred_at: "2026-12-03T09:00:00Z",
    title: "Environment v2",
    summary: "Refund tool contract updated",
    actor: { id: "u-2", name: "Vel" },
    origin: "release",
    version_label: "v2",
    status: "active",
    scenario_count: null,
    run_id: null,
    test_execution_id: null,
    run_number: null,
    pass_rate: null,
    outcome_status: null,
  },
  {
    id: "imp-1",
    kind: SCENARIO_HISTORY_KIND.EVIDENCE_IMPORT,
    occurred_at: "2026-12-03T08:10:00Z",
    title: "Imported transcripts",
    summary: "3 transcripts imported",
    actor: { id: "u-2", name: "Vel" },
    origin: "transcript",
    version_label: null,
    status: "completed",
    scenario_count: 3,
    run_id: null,
    test_execution_id: null,
    run_number: null,
    pass_rate: null,
    outcome_status: null,
  },
];

describe("ScenarioHistoryDrawer", () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockApiPath.mockClear();
  });

  it("renders header subtitle and square/circle/diamond markers for runs, batches, and environment versions", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        results: SAMPLE_ITEMS,
        next_before: null,
        next_before_id: null,
        has_more: false,
      },
    });
    const Wrapper = createQueryWrapper();

    render(
      <Wrapper>
        <ScenarioHistoryDrawer
          open
          onClose={vi.fn()}
          envId="env-9"
          scenarioCount={69}
          batchCount={3}
        />
      </Wrapper>,
    );

    expect(await screen.findByText("Run #12 · 85% passed")).toBeInTheDocument();
    expect(screen.getByText("Scenario history")).toBeInTheDocument();
    expect(
      screen.getByText(/3 batches · newest first/),
    ).toHaveTextContent("69 scenarios · 3 batches · newest first");

    expect(screen.getByTestId("history-dot-run-12")).toHaveAttribute(
      "data-shape",
      "square",
    );
    expect(screen.getByTestId("history-dot-sv-4")).toHaveAttribute(
      "data-shape",
      "circle",
    );
    expect(screen.getByText("Arjun Kapoor")).toBeInTheDocument();
    expect(screen.getByText(/\+2 by hand · 2 must-pass/)).toBeInTheDocument();

    expect(screen.getByTestId("history-dot-ev-2")).toHaveAttribute(
      "data-shape",
      "diamond",
    );
    expect(screen.getByText("Environment v2")).toBeInTheDocument();
    expect(
      screen.getByText("Runs before and after this aren't the same test"),
    ).toBeInTheDocument();

    expect(screen.getByTestId("history-dot-imp-1")).toHaveAttribute(
      "data-shape",
      "circle",
    );
  });

  it("renders empty, loading, and error states with retry", async () => {
    mockGet.mockResolvedValueOnce({
      data: { results: [], next_before: null, next_before_id: null, has_more: false },
    });
    const EmptyWrapper = createQueryWrapper();
    const { unmount } = render(
      <EmptyWrapper>
        <ScenarioHistoryDrawer
          open
          onClose={vi.fn()}
          envId="env-empty"
          scenarioCount={0}
        />
      </EmptyWrapper>,
    );
    expect(await screen.findByText("No scenario history yet.")).toBeInTheDocument();
    unmount();

    mockGet.mockRejectedValueOnce(new Error("boom")).mockResolvedValueOnce({
      data: {
        results: [SAMPLE_ITEMS[0]],
        next_before: null,
        next_before_id: null,
        has_more: false,
      },
    });
    const ErrorWrapper = createQueryWrapper();
    render(
      <ErrorWrapper>
        <ScenarioHistoryDrawer
          open
          onClose={vi.fn()}
          envId="env-err"
          scenarioCount={1}
        />
      </ErrorWrapper>,
    );
    expect(
      await screen.findByText("Couldn\u2019t load scenario history."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Run #12 · 85% passed")).toBeInTheDocument();
  });

  it("fetches and paginates automatically when mounted with envId", async () => {
    mockGet
      .mockResolvedValueOnce({
        data: {
          results: SAMPLE_ITEMS.slice(0, 2),
          next_before: "2026-12-03T09:40:00Z",
          next_before_id: "sv-4",
          has_more: true,
        },
      })
      .mockResolvedValueOnce({
        data: {
          results: SAMPLE_ITEMS.slice(2),
          next_before: null,
          next_before_id: null,
          has_more: false,
        },
      });

    const Wrapper = createQueryWrapper();
    render(
      <Wrapper>
        <ScenarioHistoryDrawer
          open
          onClose={vi.fn()}
          envId="env-9"
          scenarioCount={69}
        />
      </Wrapper>,
    );

    expect(await screen.findByText("Run #12 · 85% passed")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Environment v2")).toBeInTheDocument();
    expect(mockGet).toHaveBeenCalledTimes(2);
  });
});

describe("useInfiniteScenarioHistory hook", () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockApiPath.mockClear();
  });

  it("calls scenarios/history apiPath and forwards compound before + before_id cursor", async () => {
    mockGet
      .mockResolvedValueOnce({
        data: {
          results: [SAMPLE_ITEMS[0]],
          next_before: "2026-12-03T10:15:00Z",
          next_before_id: "run-12",
          has_more: true,
        },
      })
      .mockResolvedValueOnce({
        data: {
          results: [SAMPLE_ITEMS[1]],
          next_before: null,
          next_before_id: null,
          has_more: false,
        },
      });

    const { result } = renderHook(
      () =>
        useInfiniteScenarioHistory("env-9", {
          limit: 25,
          kind: [SCENARIO_HISTORY_KIND.RUN, SCENARIO_HISTORY_KIND.SUITE_VERSION],
        }),
      { wrapper: createQueryWrapper() },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockApiPath).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/{id}/scenarios/history/",
      { id: "env-9" },
    );

    await result.current.fetchNextPage();
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));
    expect(mockGet).toHaveBeenLastCalledWith(
      "/simulate/api/harness-environments/env-9/scenarios/history/",
      expect.objectContaining({
        params: {
          limit: 25,
          before: "2026-12-03T10:15:00Z",
          before_id: "run-12",
          kind: [
            SCENARIO_HISTORY_KIND.RUN,
            SCENARIO_HISTORY_KIND.SUITE_VERSION,
          ],
        },
      }),
    );
  });
});
