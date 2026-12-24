import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { render } from "src/utils/test-utils";

import {
  formatConditionText,
  normalizeAlertDetail,
  transformAlertToConditions,
} from "../common";
import { buildAlertTraceLink } from "../alertTraceLink";

// An alert set on a topic page is listed in Observe > Alerts too. The server
// draws no chart for it and refuses a change of its rule there, so the sheet
// asks for no chart and Edit Rule opens the alert editor of the topic page.

const mocks = vi.hoisted(() => ({
  openSheetView: "b1f7c0de-0000-4000-8000-000000000001",
  get: vi.fn(),
  navigate: vi.fn(),
  setOpenCreateAlerts: vi.fn(),
  sheet: {
    handleViewTrace: vi.fn(),
    alertRuleDetails: null,
    refreshGrid: vi.fn(),
    setAlertRuleDetails: vi.fn(),
  },
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get },
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/projects/LLMTracing/TracingControls", () => ({
  default: ({ setDateFilter }) => (
    <button
      data-testid="chart-range"
      onClick={() =>
        setDateFilter({
          dateFilter: ["2026-12-23 00:00:00", "2026-12-24 23:59:59"],
          dateOption: "Custom",
        })
      }
    />
  ),
}));
// Prints the points it draws.
vi.mock("../components/AlertsChart", () => ({
  default: ({ series }) => (
    <div data-testid="alert-chart">
      {(series[0]?.data ?? []).map((point) => point.y).join(" ")}
    </div>
  ),
}));
vi.mock("../components/AlertsSheetView/Issues", () => ({
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/AlertDetails", () => ({
  default: () => null,
}));
vi.mock("../useMuteAlerMutation", () => ({
  useMuteAlertsMutation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => ({
    openCreateAlerts: false,
    openSheetView: mocks.openSheetView,
    handleCloseSheetView: vi.fn(),
    handleProjectChange: vi.fn(),
    handleStartCreatingAlerts: vi.fn(),
    handleChangeAlertType: vi.fn(),
    setCurrentTab: vi.fn(),
    setOpenCreateAlerts: mocks.setOpenCreateAlerts,
    setDuplicateAlertName: vi.fn(),
    duplicateAlertName: "",
    mainPage: false,
    refreshGrid: vi.fn(),
  }),
}));
vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => mocks.sheet,
}));

import AlertsSheetView from "../components/AlertsSheetView/AlertsSheetView";

const PROJECT = "30885e2f-8da1-43d8-94b4-d7cc77347df2";
const TOPIC = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e";

// GET /tracer/user-alerts/<id>/details/ (UserAlertMonitorDetailSerializer and
// the view's own fields) for an alert the topic page saved; the server test
// test_observe_reads_what_the_alert_watches pins the fields used here.
const details = (overrides = {}) => ({
  id: "b1f7c0de-0000-4000-8000-000000000001",
  name: "Topic · Refund status · resolution rate below 85%",
  project: PROJECT,
  workspace: "7c2a3f9e-0000-4000-8000-000000000002",
  metric_type: "topic_measure",
  metric: TOPIC,
  metric_name: "Topic measure",
  alert_when: "point",
  threshold_operator: "less_than",
  threshold_type: "static",
  threshold_metric_value: null,
  threshold_rule: "current",
  critical_threshold_value: 0.85,
  warning_threshold_value: null,
  alert_frequency: 60,
  auto_threshold_time_window: 10080,
  notification_emails: ["owner@example.com"],
  slack_webhook_url: null,
  slack_configured: false,
  webhook_configured: false,
  pagerduty_configured: false,
  dynatrace_configured: false,
  slack_notes: null,
  filters: {
    kind: "measure_below",
    lens: "want",
    measure: "resolution_rate",
    auto_name: true,
  },
  is_mute: false,
  last_checked_at: "2026-12-24T10:00:00Z",
  created_at: "2026-12-20T10:00:00Z",
  created_by: { name: "Sam" },
  last_triggered_at: null,
  window_start: null,
  window_end: null,
  logs: { results: [], metadata: { total_rows: 0, total_pages: 0 } },
  ...overrides,
});

// A row of an existing customer: no topic, no metric, no filters.
const ordinary = (overrides = {}) =>
  details({
    name: "Errors",
    metric_type: "count_of_errors",
    metric: null,
    metric_name: "Count of errors",
    threshold_operator: "greater_than",
    critical_threshold_value: 20,
    warning_threshold_value: 10,
    filters: null,
    ...overrides,
  });

const show = (detail) => {
  mocks.sheet.alertRuleDetails = detail && normalizeAlertDetail(detail);
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <AlertsSheetView />
    </QueryClientProvider>,
  );
};
const action = (name) =>
  document.querySelector(`[data-alert-sheet-action="${name}"]`);

describe("a topic alert in the alert sheet", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue({ data: { status: true, result: [] } });
  });

  it("asks for no chart and says where it is", async () => {
    show(details());

    expect(
      screen.getByText(
        "This alert watches a topic. Its chart is on the topic's page.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("alert-chart")).toBeNull();
    expect(screen.queryByTestId("chart-range")).toBeNull();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(mocks.get).not.toHaveBeenCalled();
    expect(action("mute")).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "Open topic" }));
    expect(mocks.navigate).toHaveBeenCalledWith(
      `/dashboard/insights/${PROJECT}/topics/want/${TOPIC}?source=live&measure=resolution_rate`,
    );
  });

  it("Edit Rule opens the alert editor of the topic page", () => {
    show(details());

    fireEvent.click(action("edit"));

    expect(mocks.navigate).toHaveBeenCalledWith(
      `/dashboard/insights/${PROJECT}/topics/want/${TOPIC}?source=live&measure=resolution_rate&action=watch`,
    );
    expect(mocks.setOpenCreateAlerts).not.toHaveBeenCalled();
  });

  it("offers no copy", () => {
    show(details());
    expect(action("duplicate")).toBeNull();
  });

  it("offers no Edit Rule for a condition the topic page would add beside it", () => {
    show(
      details({
        metric_type: "topic_volume",
        critical_threshold_value: 50,
        filters: {
          kind: "volume_jump",
          lens: "want",
          measure: "resolution_rate",
        },
      }),
    );
    expect(action("edit")).toBeNull();
    expect(screen.getByRole("button", { name: "Open topic" })).toBeEnabled();
  });

  it("sends an alert on all topics to the project's topics", () => {
    show(
      details({
        metric_type: "topic_new",
        metric: "",
        filters: {
          kind: "new_topic",
          lens: "short",
          measure: "resolution_rate",
        },
      }),
    );
    expect(action("edit")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Open Topics" }));
    expect(mocks.navigate).toHaveBeenCalledWith(
      `/dashboard/insights/${PROJECT}/topics?lens=short`,
    );
  });
});

describe("every other alert in the alert sheet", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue({ data: { status: true, result: [] } });
  });

  it.each([
    ["with no filters", ordinary()],
    [
      "on an evaluation",
      ordinary({
        metric_type: "evaluation_metrics",
        metric: "5cfa68e4-eeb2-4fdb-9ad3-824f67c994fe",
        metric_name: "Groundedness",
        filters: { observation_type: ["llm"] },
      }),
    ],
  ])("keeps its chart, Edit Rule and Duplicate %s", async (_, detail) => {
    show(detail);

    await waitFor(() =>
      expect(mocks.get).toHaveBeenCalledWith(
        `/tracer/user-alerts/${detail.id}/graph/`,
        expect.anything(),
      ),
    );
    expect(screen.getByTestId("alert-chart")).toBeInTheDocument();
    expect(screen.getByTestId("chart-range")).toBeInTheDocument();
    expect(action("duplicate")).toBeEnabled();
    fireEvent.click(action("edit"));
    expect(mocks.setOpenCreateAlerts).toHaveBeenCalledWith(true);
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(screen.queryByText(/watches a topic/)).toBeNull();
  });

  it("says that the chart could not be read", async () => {
    mocks.get.mockRejectedValue({ statusCode: 503 });
    show(ordinary());
    expect(
      await screen.findByText(
        "Monitor graph data is temporarily unavailable. Please retry.",
      ),
    ).toBeInTheDocument();
  });
});

// The sheet stays mounted from one alert to the next, and keeps the last chart
// while a new read of it runs.
describe("the chart when another alert is opened", () => {
  const FIRST = "b1f7c0de-0000-4000-8000-000000000001";
  const SECOND = "b1f7c0de-0000-4000-8000-000000000002";
  // GET /tracer/user-alerts/<id>/graph/, the envelope that
  // test_monitor_graph_response_contract.py pins for a static threshold.
  const graph = (...values) => ({
    data: {
      status: true,
      result: values.map((value, i) => ({
        timestamp: `2026-12-24T1${i}:00:00+00:00`,
        value,
      })),
    },
  });
  const tree = (client) => (
    <QueryClientProvider client={client}>
      <AlertsSheetView />
    </QueryClientProvider>
  );
  const chart = () => screen.queryByTestId("alert-chart");

  // Opens the first alert with its chart. The function it gives closes it and
  // opens the second one, whose chart is read by `read`.
  const openFirst = async () => {
    const client = new QueryClient();
    mocks.get.mockResolvedValue(graph(41, 42));
    mocks.sheet.alertRuleDetails = normalizeAlertDetail(ordinary());
    const { rerender } = render(tree(client));
    await waitFor(() => expect(chart()).toHaveTextContent("41 42"));
    return async (read) => {
      mocks.openSheetView = null;
      mocks.sheet.alertRuleDetails = null;
      rerender(tree(client));
      mocks.get.mockReset().mockImplementation(read);
      mocks.openSheetView = SECOND;
      rerender(tree(client));
      mocks.sheet.alertRuleDetails = normalizeAlertDetail(
        ordinary({ id: SECOND, name: "Slow answers" }),
      );
      rerender(tree(client));
      await waitFor(() =>
        expect(mocks.get).toHaveBeenCalledWith(
          `/tracer/user-alerts/${SECOND}/graph/`,
          expect.anything(),
        ),
      );
    };
  };

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.openSheetView = FIRST;
  });
  afterEach(() => {
    mocks.openSheetView = FIRST;
  });

  it("draws none of the first alert's points under the second one", async () => {
    const openSecond = await openFirst();
    let answer;
    await openSecond(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    expect(screen.getByText("Slow answers")).toBeInTheDocument();
    expect(chart()).toBeEmptyDOMElement();

    await act(async () => answer(graph(7, 8)));
    await waitFor(() => expect(chart()).toHaveTextContent("7 8"));
  });

  it("shows no chart when the second alert's cannot be read", async () => {
    const openSecond = await openFirst();
    await openSecond(() => Promise.reject({ statusCode: 503 }));
    expect(
      await screen.findByText(
        "Monitor graph data is temporarily unavailable. Please retry.",
      ),
    ).toBeInTheDocument();
    expect(chart()).toBeNull();
  });

  it("keeps an alert's own chart while another range is read, and when that fails", async () => {
    await openFirst();
    let fail;
    mocks.get.mockReset().mockImplementation(
      () =>
        new Promise((_, reject) => {
          fail = reject;
        }),
    );
    fireEvent.click(screen.getByTestId("chart-range"));
    await waitFor(() => expect(mocks.get).toHaveBeenCalled());
    expect(chart()).toHaveTextContent("41 42");

    await act(async () => fail({ statusCode: 503 }));
    expect(
      await screen.findByText(
        "Monitor graph data is temporarily unavailable. Please retry.",
      ),
    ).toBeInTheDocument();
    expect(chart()).toHaveTextContent("41 42");
  });
});

describe("what a topic alert's condition says", () => {
  const text = (overrides) =>
    formatConditionText(
      transformAlertToConditions(normalizeAlertDetail(details(overrides)))[0]
        .condition,
    );
  const rule = (kind, measure = "resolution_rate") => ({
    filters: { kind, measure, lens: "want" },
  });

  it.each([
    ["If Resolution rate drops below 85%", rule("measure_below")],
    [
      "If Error share goes back above 7%",
      {
        ...rule("measure_above", "error_share"),
        critical_threshold_value: 0.07,
      },
    ],
    [
      "If Resolution rate drops 10 points or more",
      { ...rule("measure_drop_points"), critical_threshold_value: 0.1 },
    ],
    [
      "If volume grows more than 50% in a day",
      { ...rule("volume_jump"), critical_threshold_value: 50 },
    ],
    [
      "If a new topic appears",
      { ...rule("new_topic"), critical_threshold_value: 0 },
    ],
  ])("%s", (expected, overrides) => {
    expect(text(overrides)).toBe(expected);
  });

  it("leaves other alerts' words and conditions as they were", () => {
    const [critical, warning] = transformAlertToConditions(
      normalizeAlertDetail(ordinary()),
    );
    expect(formatConditionText(critical.condition)).toBe(
      "If Count of errors > 20",
    );
    expect(formatConditionText(warning.condition)).toBe(
      "If Count of errors > 10",
    );
    expect(critical.condition).not.toHaveProperty("topicRule");
  });
});

describe("View trace on a topic alert", () => {
  const link = (overrides = {}) =>
    buildAlertTraceLink({
      projectId: PROJECT,
      metricType: "topic_measure",
      metric: TOPIC,
      monitorFilters: details().filters,
      windowStart: "2026-12-23T10:00:00.906630Z",
      windowEnd: "2026-12-24T10:00:00.906630Z",
      ...overrides,
    });

  it("opens the topic over the day it fired for, not every trace", () => {
    expect(link()).toBe(
      `/dashboard/insights/${PROJECT}/topics/want/${TOPIC}?source=live&measure=resolution_rate&start=2026-12-23T10%3A00%3A00.906Z&end=2026-12-24T10%3A00%3A00.906Z`,
    );
  });

  it("leaves the range to the page when it never fired or the fires span too long", () => {
    const own = `/dashboard/insights/${PROJECT}/topics/want/${TOPIC}?source=live&measure=resolution_rate`;
    expect(link({ windowStart: null, windowEnd: null })).toBe(own);
    expect(link({ windowStart: "2026-08-01T00:00:00Z" })).toBe(own);
  });

  it("keeps the trace list for an alert on all topics and for other alerts", () => {
    const list = `/dashboard/observe/${PROJECT}/llm-tracing`;
    expect(link({ metric: "" }).split("?")[0]).toBe(list);
    expect(link({ metricType: "evaluation_metrics" }).split("?")[0]).toBe(list);
  });
});
