import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useLocation } from "react-router-dom";

import { render } from "src/utils/test-utils";
import { registerOfflineIcon } from "src/components/iconify/registry";
import bundled from "src/components/iconify/offline-icons.json";
import { MONITOR_GRAPH_ERROR_MESSAGE } from "../../monitor_graph_read";
import { normalizeAlertDetail } from "../common";
import { topicAlert } from "../topicAlert";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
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
    default: () => <div data-testid="date-range" />,
  }),
);
vi.mock("../components/AlertsChart", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => <div data-testid="alerts-chart-stub" />,
}));
vi.mock("../components/DuplicateALert", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/Issues", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("../useMuteAlerMutation", async (importOriginal) => ({
  ...(await importOriginal()),
  useMuteAlertsMutation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../store/useAlertStore", async (importOriginal) => ({
  ...(await importOriginal()),
  useAlertStore: () => ({
    openCreateAlerts: false,
    openSheetView: "alert-t",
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

registerOfflineIcon(
  "solar:arrow-left-linear",
  bundled["solar:arrow-left-linear"],
);

const TOPIC = "/dashboard/insights/p1/topics/want/t1";
// As the details response sends it.
const detail = (overrides = {}) =>
  normalizeAlertDetail({
    id: "alert-t",
    name: "Topic · Refund status · resolution rate back above 60%",
    project: "p1",
    metric: "t1",
    metric_type: "topic_measure",
    critical_threshold_value: 0.6,
    threshold_operator: "greater_than",
    filters: {
      kind: "measure_above",
      lens: "want",
      measure: "resolution_rate",
    },
    notification_emails: ["ops@example.com"],
    ...overrides,
  });

function Where() {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{`${pathname}${search}`}</output>;
}

const show = (alert) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const ui = () => (
    <QueryClientProvider client={client}>
      <AlertsSheetView />
      <Where />
    </QueryClientProvider>
  );
  // The sheet opens before the alert's details are read.
  mocks.sheet.alertRuleDetails = null;
  const { rerender } = render(ui());
  mocks.sheet.alertRuleDetails = alert;
  rerender(ui());
};
const where = () => screen.getByTestId("where").textContent;

describe("an alert on an Insights topic, in Alerts", () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.get.mockRejectedValue(new Error("Topic alerts are drawn elsewhere"));
  });

  it("says its condition, reads no graph and leads to its topic", async () => {
    show(detail());
    expect(
      await screen.findByText(
        /^It tells you when: Refund status · resolution rate back above 60%/,
      ),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("Refund status · resolution rate back above 60%"),
    ).toBeInTheDocument();
    expect(mocks.get).not.toHaveBeenCalled();
    expect(screen.queryByText(MONITOR_GRAPH_ERROR_MESSAGE)).toBeNull();
    expect(screen.queryByTestId("date-range")).toBeNull();
    expect(screen.queryByRole("button", { name: "View Trace" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Open topic" }));
    await waitFor(() => expect(where()).toBe(TOPIC));
  });

  it("is changed by the topic's Track step", async () => {
    show(detail());
    fireEvent.click(await screen.findByRole("button", { name: "Edit Rule" }));
    // It names the alert: the topic can have others.
    await waitFor(() =>
      expect(where()).toBe(`${TOPIC}?action=watch&alert=alert-t`),
    );
  });

  it("offers no edit of a condition Track does not set", async () => {
    show(
      detail({ metric_type: "topic_volume", filters: { kind: "volume_jump" } }),
    );
    expect(
      await screen.findByRole("button", { name: "Open topic" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit Rule" })).toBeNull();
  });

  it("leads to all Topics when it watches the whole project", () => {
    expect(
      topicAlert(detail({ metric_type: "topic_new", metric: null })),
    ).toMatchObject({
      page: "/dashboard/insights/p1/topics",
      edit: null,
      label: "Open Topics",
    });
  });

  it("leaves every other alert as it is", async () => {
    mocks.get.mockResolvedValue({ data: { result: [] } });
    show(detail({ metric_type: "llm_response_time", filters: {} }));
    expect(
      await screen.findByRole("button", { name: "View Trace" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open topic" })).toBeNull();
    await waitFor(() => expect(mocks.get).toHaveBeenCalled());
  });
});
