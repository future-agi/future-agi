import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import axiosInstance from "src/utils/axios";
import { buildAlertPreviewPayload } from "../components/AlertSettingsForm";
import AlertConfiguration from "../components/AlertConfiguration";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
  endpoints: {
    project: {
      getAlertGraph: (id) => `/tracer/monitors/${id}/graph/`,
      getAlertGraphPreview: "/tracer/monitors/preview-graph/",
    },
  },
}));

vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => ({
    alertRuleDetails: {
      thresholdType: "anomaly_detection",
      metricType: "total_requests",
    },
  }),
}));

vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => ({
    alertType: "total_requests",
    openSheetView: null,
  }),
}));

vi.mock("../../LLMTracing/TracingControls", () => ({
  default: () => <div data-testid="tracing-controls" />,
}));

vi.mock("../components/AlertsChart", () => ({
  default: () => <div data-testid="alerts-chart" />,
}));

vi.mock("../components/AlertSettingsForm", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: () => <div data-testid="mock-alert-settings-form" />,
  };
});

describe("Anomaly alert preview payload and UI contract", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("omits critical and warning threshold fields for anomaly_detection to match the save contract", () => {
    const payload = buildAlertPreviewPayload({
      name: "Latency anomaly",
      observeId: "proj-1",
      metricType: "average_latency",
      thresholdOperator: "greater_than",
      thresholdType: "anomaly_detection",
      criticalThresholdValue: 100,
      warningThresholdValue: 50,
      alertFrequency: 15,
      filters: [],
    });

    expect(payload.threshold_type).toBe("anomaly_detection");
    expect(payload).not.toHaveProperty("critical_threshold_value");
    expect(payload).not.toHaveProperty("warning_threshold_value");
  });

  it("retains critical and warning threshold fields for static and percentage_change monitors", () => {
    for (const thresholdType of ["static", "percentage_change"]) {
      const payload = buildAlertPreviewPayload({
        name: "Requests monitor",
        observeId: "proj-1",
        metricType: "total_requests",
        thresholdOperator: "greater_than",
        thresholdType,
        criticalThresholdValue: 500,
        warningThresholdValue: 250,
        alertFrequency: 15,
        filters: [],
      });

      expect(payload.threshold_type).toBe(thresholdType);
      expect(payload.critical_threshold_value).toBe(500);
      expect(payload.warning_threshold_value).toBe(250);
    }
  });

  it("shows an honest unsupported-preview notice for anomaly_detection without firing a preview POST or rendering an empty chart", () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <AlertConfiguration
          dateFilter={{
            dateFilter: ["2026-08-01T00:00:00Z", "2026-08-02T00:00:00Z"],
          }}
          setDateFilter={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(
      screen.getByTestId("anomaly-preview-unsupported"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Historical threshold replay preview is not available/i),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("alerts-chart")).not.toBeInTheDocument();
    expect(axiosInstance.post).not.toHaveBeenCalled();
    expect(axiosInstance.get).not.toHaveBeenCalled();
  });
});
