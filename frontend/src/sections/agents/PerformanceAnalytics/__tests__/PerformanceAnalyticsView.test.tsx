import { screen, waitFor } from "@testing-library/react";
import { Route, Routes } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import axios, { endpoints } from "src/utils/axios";
import { render } from "src/utils/test-utils";
import PerformanceAnalyticsView from "../PerformanceAnalyticsView";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<typeof import("src/utils/axios")>()),
  default: { get: vi.fn() },
}));

const get = vi.mocked(axios.get);

const EVALS = [
  {
    id: "eval-1",
    name: "Politeness",
    output_type: "score",
    total_avg: 82,
    result: [],
  },
  {
    id: "eval-2",
    name: "Resolved",
    output_type: "Pass/Fail",
    total_pass_rate: 75,
    result: [
      {
        id: "eval-2",
        name: "Resolved",
        total_cells: 4,
        output: { pass: 75, fail: 25, pass_count: 3, fail_count: 1 },
      },
    ],
  },
];

function open() {
  window.history.pushState({}, "", "/agents/agent-1");
  return render(
    <Routes>
      <Route
        path="/agents/:agentDefinitionId"
        element={<PerformanceAnalyticsView versionId="v2" />}
      />
    </Routes>,
  ).container;
}

const isLoading = (view: HTMLElement) =>
  view.querySelector(".MuiSkeleton-root") !== null;

// The tab stays whatever the charts below it show.
const expectNoCharts = async (view: HTMLElement) => {
  await waitFor(() => expect(isLoading(view)).toBe(false));
  expect(screen.getByRole("tab", { name: "Test Analytics" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  expect(view).toHaveTextContent(/^Live AnalyticsTest Analytics$/);
};

beforeEach(() => {
  get.mockReset().mockResolvedValue({ data: { result: EVALS } });
});

describe("PerformanceAnalyticsView", () => {
  it("shows placeholders while the results load", () => {
    get.mockReturnValue(new Promise(() => {}));
    expect(isLoading(open())).toBe(true);
  });

  it("shows each eval's result for the agent's open version", async () => {
    open();

    expect((await screen.findAllByText("Politeness")).length).toBeGreaterThan(
      0,
    );
    expect(screen.getByTestId("radar-eval-summary-0")).toHaveTextContent(
      "82 %",
    );
    expect(screen.getByTestId("radar-eval-summary-1")).toHaveTextContent(
      "75 %",
    );
    expect(get.mock.calls.map(([url]) => url)).toEqual([
      endpoints.agentDefinitions.getTestAnalytics("agent-1", "v2"),
    ]);
  });

  it("shows no charts when no eval has run", async () => {
    get.mockResolvedValue({ data: { result: [] } });
    await expectNoCharts(open());
  });

  it("stops loading and shows no charts when the results can't be read", async () => {
    get.mockRejectedValue({ statusCode: 500 });
    await expectNoCharts(open());
  });

  it("doesn't offer live analytics yet", async () => {
    open();
    await screen.findAllByText("Politeness");
    expect(screen.getByRole("tab", { name: "Live Analytics" })).toBeDisabled();
  });

  it("shows a viewer the same results", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
      canUnlockVersion: false,
    });
    try {
      open();
      expect((await screen.findAllByText("Politeness")).length).toBeGreaterThan(
        0,
      );
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue({
        canCreate: true,
        canEdit: true,
        canRun: true,
        canUnlockVersion: true,
      });
    }
  });
});
