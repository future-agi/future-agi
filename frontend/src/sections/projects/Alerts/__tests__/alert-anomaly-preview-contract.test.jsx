import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";
import axiosInstance from "src/utils/axios";
import { buildAlertPreviewPayload } from "../components/AlertSettingsForm";
import AlertConfiguration from "../components/AlertConfiguration";
import { anomalyStateNote } from "../anomalyModel";
import { formatConditionText, transformAlertToConditions } from "../common";

const mocks = vi.hoisted(() => ({
  store: { alertType: "span_response_time", openSheetView: null },
  chartProps: vi.fn(),
  preview: { payload: null },
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
  endpoints: {
    project: {
      getAlertGraph: (id) => `/tracer/user-alerts/${id}/graph/`,
      getAlertGraphPreview: "/tracer/user-alerts/preview-graph/",
    },
  },
}));

vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => ({
    alertRuleDetails: {
      thresholdType: "anomaly_detection",
      metricType: "span_response_time",
    },
  }),
}));

vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => mocks.store,
}));

vi.mock("../../LLMTracing/TracingControls", () => ({
  default: () => <div data-testid="tracing-controls" />,
}));

vi.mock("../components/AlertsChart", () => ({
  default: (props) => {
    mocks.chartProps(props);
    return <div data-testid="alerts-chart" />;
  },
}));

vi.mock("../components/AlertSettingsForm", async (importOriginal) => {
  const actual = await importOriginal();
  // eslint-disable-next-line react/prop-types
  const Form = ({ onPayloadChange }) => {
    React.useEffect(() => {
      onPayloadChange(mocks.preview.payload, Boolean(mocks.preview.payload));
    }, [onPayloadChange]);
    return <div data-testid="mock-alert-settings-form" />;
  };
  return { ...actual, default: Form };
});

const HOUR = 60 * 60 * 1000;
const at = (hour) =>
  new Date(Date.parse("2026-08-01T00:00:00Z") + hour * HOUR).toISOString();

// The graph endpoints' answer for an anomaly alert.
const graph = {
  data: {
    status: true,
    result: {
      graph_data: [10, 11, 60].map((value, hour) => ({
        timestamp: at(hour),
        value,
      })),
      alert_bar_data: ["insufficient_data", "healthy", "critical"].map(
        (status, hour) => ({
          start_timestamp: at(hour),
          end_timestamp: at(hour + 1),
          status,
        }),
      ),
    },
  },
};

const anomalyPreview = () =>
  buildAlertPreviewPayload({
    name: "Latency anomaly",
    observeId: "proj-1",
    metricType: "span_response_time",
    thresholdOperator: "greater_than",
    thresholdType: "anomaly_detection",
    criticalThresholdValue: 100,
    warningThresholdValue: 50,
    alertFrequency: 15,
    filters: [],
  });

const renderConfiguration = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <AlertConfiguration
        dateFilter={{
          dateFilter: ["2026-08-01T00:00:00Z", "2026-08-02T00:00:00Z"],
        }}
        setDateFilter={vi.fn()}
      />
    </QueryClientProvider>,
  );

// The line of the metric, not the coloured strip of statuses under it.
const drawnValues = () =>
  mocks.chartProps.mock.lastCall?.[0].series
    .find((series) => series.type === "line")
    ?.data.map((point) => point.y);

describe("Anomaly alert preview payload and UI contract", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.store = { alertType: "span_response_time", openSheetView: null };
    mocks.preview.payload = null;
  });

  it("omits critical and warning threshold fields for anomaly_detection to match the save contract", () => {
    const payload = anomalyPreview();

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

  it("previews an unsaved anomaly alert with what each period would have been", async () => {
    axiosInstance.post.mockResolvedValue(graph);
    mocks.preview.payload = anomalyPreview();
    renderConfiguration();

    await waitFor(() => expect(drawnValues()).toEqual([10, 11, 60]));
    expect(axiosInstance.post).toHaveBeenCalledWith(
      "/tracer/user-alerts/preview-graph/",
      expect.objectContaining({ threshold_type: "anomaly_detection" }),
      expect.anything(),
    );
    expect(screen.queryByText(/not available/i)).not.toBeInTheDocument();
  });

  it("draws the graph of a saved anomaly alert", async () => {
    axiosInstance.get.mockResolvedValue(graph);
    mocks.store = { ...mocks.store, openSheetView: "alert-1" };
    renderConfiguration();

    await waitFor(() => expect(drawnValues()).toEqual([10, 11, 60]));
    expect(axiosInstance.get).toHaveBeenCalledWith(
      "/tracer/user-alerts/alert-1/graph/",
      expect.anything(),
    );
  });
});

describe("What a saved anomaly alert says about itself", () => {
  const alert = {
    metricName: "Span response time",
    metricType: "span_response_time",
    thresholdType: "anomaly_detection",
    thresholdOperator: "greater_than",
    notificationEmails: ["oncall@example.com"],
  };

  it("names the side it watches and where it sends", () => {
    const [condition, ...rest] = transformAlertToConditions(alert);
    expect(rest).toEqual([]);
    expect(formatConditionText(condition.condition)).toBe(
      "If Span response time goes above the range it usually keeps",
    );
    expect(condition.action).toBe("Then send a notification to these emails");
    expect(
      transformAlertToConditions({
        ...alert,
        notificationEmails: [],
        pagerdutyConfigured: true,
      })[0].action,
    ).toBe("Then send a notification to PagerDuty");
  });

  it("names every place that an alert made through the API sends to", () => {
    expect(
      transformAlertToConditions({
        ...alert,
        pagerdutyConfigured: true,
        slackConfigured: true,
      })[0].action,
    ).toBe("Then send a notification to these emails, PagerDuty, and Slack");
  });

  it("shows no level left over from an earlier static rule", () => {
    expect(
      transformAlertToConditions({ ...alert, criticalThresholdValue: 400 }),
    ).toHaveLength(1);
  });

  it("says that the first check only learns", () => {
    const at = "2026-12-20T10:00:00Z";
    expect(anomalyStateNote({ ...alert, lastEvaluationState: "" })).toMatch(
      /first check only learns/,
    );
    expect(
      anomalyStateNote({
        ...alert,
        lastEvaluationState: "",
        lastEvaluationAt: at,
      }),
    ).toMatch(/sent if the next check is outside too/);
    expect(
      anomalyStateNote({
        ...alert,
        lastEvaluationState: "normal",
        lastEvaluationAt: at,
      }),
    ).toBe("Last check: inside the expected range.");
    expect(anomalyStateNote({ ...alert, thresholdType: "static" })).toBe("");
  });
});
