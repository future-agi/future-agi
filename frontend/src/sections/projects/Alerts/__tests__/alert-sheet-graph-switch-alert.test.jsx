import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { render } from "src/utils/test-utils";
import { registerOfflineIcon } from "src/components/iconify/registry";
import bundled from "src/components/iconify/offline-icons.json";
import { MONITOR_GRAPH_ERROR_MESSAGE } from "../../monitor_graph_read";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  chart: vi.fn(() => <div data-testid="alerts-chart-stub" />),
  openSheetView: "alert-a",
  sheet: {
    handleViewTrace: vi.fn(),
    alertRuleDetails: null,
    refreshGrid: vi.fn(),
    setAlertRuleDetails: vi.fn(),
  },
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get },
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock(
  "src/sections/projects/LLMTracing/TracingControls",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);
vi.mock("../components/AlertsChart", async (importOriginal) => ({
  ...(await importOriginal()),
  default: mocks.chart,
}));
vi.mock("../components/DuplicateALert", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/Issues", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock(
  "../components/AlertsSheetView/AlertDetails",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);
vi.mock("../useMuteAlerMutation", async (importOriginal) => ({
  ...(await importOriginal()),
  useMuteAlertsMutation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../store/useAlertStore", async (importOriginal) => ({
  ...(await importOriginal()),
  useAlertStore: () => ({
    openCreateAlerts: false,
    openSheetView: mocks.openSheetView,
    handleCloseSheetView: vi.fn(),
    handleProjectChange: vi.fn(),
    handleStartCreatingAlerts: vi.fn(),
    handleChangeAlertType: vi.fn(),
    setCurrentTab: vi.fn(),
    setOpenCreateAlerts: vi.fn(),
    mainPage: false,
    refreshGrid: vi.fn(),
  }),
}));
vi.mock("../store/useAlertSheetView", async (importOriginal) => ({
  ...(await importOriginal()),
  useAlertSheetView: () => mocks.sheet,
}));

import AlertsSheetView from "../components/AlertsSheetView/AlertsSheetView";

for (const name of ["solar:arrow-left-linear"]) {
  registerOfflineIcon(name, bundled[name]);
}

const ALERT_A_BUCKETS = [
  { timestamp: "2026-11-11T12:25:00Z", value: 1000 },
  { timestamp: "2026-11-11T12:30:00Z", value: 2000 },
];

const lastSeriesValues = () => {
  const props = mocks.chart.mock.calls.at(-1)?.[0];
  const data = props?.series?.[0]?.data || [];
  return data.map((point) => (Array.isArray(point) ? point[1] : point?.y));
};

describe("AlertsSheetView cross-alert graph isolation", () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.chart.mockClear();
    mocks.openSheetView = "alert-a";
    mocks.sheet.alertRuleDetails = {
      id: "alert-a",
      name: "Latency spike",
      project: "project-1",
      metricType: "system_metrics",
      metricName: "latency",
      thresholdOperator: "greater_than",
      criticalThresholdValue: 1500,
    };
  });

  it("clears alert A graph data while alert B is loading and hides the chart when alert B fails", async () => {
    let rejectAlertB;
    mocks.get.mockImplementation((url) => {
      if (String(url).includes("alert-a")) {
        return Promise.resolve({ data: { result: ALERT_A_BUCKETS } });
      }
      return new Promise((_, reject) => {
        rejectAlertB = reject;
      });
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const ui = () => (
      <QueryClientProvider client={queryClient}>
        <AlertsSheetView />
      </QueryClientProvider>
    );

    const { rerender } = render(ui());

    await waitFor(() => {
      expect(lastSeriesValues()).toEqual([1000, 2000]);
    });

    // Switch to alert B while its graph request is still pending.
    mocks.chart.mockClear();
    mocks.openSheetView = "alert-b";
    mocks.sheet.alertRuleDetails = {
      id: "alert-b",
      name: "Eval failure rate",
      project: "project-1",
      metricType: "evaluation_metrics",
      thresholdOperator: "greater_than",
      criticalThresholdValue: 0.5,
    };
    rerender(ui());

    await waitFor(() => {
      expect(mocks.get).toHaveBeenCalledWith(
        expect.stringContaining("alert-b"),
        expect.any(Object),
      );
    });
    // While B is pending, A's values must not be rendered under B.
    expect(lastSeriesValues()).not.toEqual([1000, 2000]);

    // Reject alert B's graph read: only the error banner renders, no chart.
    rejectAlertB(new Error("Request failed with status code 400"));

    await waitFor(() => {
      expect(screen.getByText(MONITOR_GRAPH_ERROR_MESSAGE)).toBeInTheDocument();
    });
    expect(screen.queryByTestId("alerts-chart-stub")).not.toBeInTheDocument();
  });
});
