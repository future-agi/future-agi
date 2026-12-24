import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import ObserveGraphWhy from "../ObserveGraphWhy";
import ProjectChangesLink from "../ProjectChangesLink";
import { observeGraphScope } from "../observeGraphScope";

const state = vi.hoisted(() => ({
  start: vi.fn(),
  enabled: true,
  hub: true,
  licensed: true,
  canRun: true,
  project: null,
}));
vi.mock("src/sections/insights-hub/insightsHubFlag", () => ({
  useInsightsHubEnabled: () => state.hub,
}));
vi.mock("../whyExplainerFlag", () => ({
  useWhyExplainerFlag: () => ({ enabled: state.enabled }),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSIGHTS: "insights" },
  useFeatureAllowed: () => ({ allowed: state.licensed }),
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: state.project }),
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => state.canRun,
}));
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyMarkers: () => ({
    data: [
      { id: "m1", name: "Routed model traffic", at: "2026-07-03T12:00:00Z" },
      { id: "m2", name: "Old release", at: "2026-06-01T00:00:00Z" },
    ],
  }),
  recentMarkers: (rows) => rows,
}));
vi.mock("../whyList", () => ({
  startExplanation: state.start,
  whyListKeys: { list: (id) => ["why", id] },
}));

const span = {
  projectId: "p1",
  metric: { id: "error_rate", apiType: "SYSTEM_METRIC", label: "Error rate" },
  interval: "day",
  trafficLabel: "spans",
};
const config = "e299b3a9-47d2-4ef1-86a6-17be7a52b91e";
const evaluation = {
  ...span,
  metric: {
    id: config,
    apiType: "EVAL",
    outputType: "SCORE",
    label: "Quality",
  },
};
const windowFilter = {
  column_id: "created_at",
  filter_config: {
    filter_op: "between",
    filter_type: "datetime",
    filter_value: ["2026-07-01T00:00:00.000Z", "2026-07-08T00:00:00.000Z"],
  },
};
const tenant = {
  column_id: "customer.segment",
  filter_config: {
    col_type: "SPAN_ATTRIBUTE",
    filter_type: "text",
    filter_op: "equals",
    filter_value: "private segment",
  },
};

function CurrentRoute() {
  const { pathname, state } = useLocation();
  return (
    <div data-testid="location">
      {pathname} {JSON.stringify(state)}
    </div>
  );
}

function mount(content) {
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/dashboard/observe/p1/llm-tracing"]}>
          {content}
          <CurrentRoute />
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  state.start.mockReset().mockResolvedValue({ id: "solution" });
  state.project = { id: "p1", source: "observe" };
  state.enabled = true;
  state.hub = true;
  state.canRun = true;
  state.licensed = true;
});

describe("Observe and Error Feed change analysis", () => {
  it("sends the exact span filters in the body only, including service and attribute equality", async () => {
    const service = {
      column_id: "service_name",
      filter_config: {
        ...tenant.filter_config,
        col_type: "SYSTEM_METRIC",
        filter_value: "agent",
      },
    };
    mount(
      <ObserveGraphWhy {...span} filters={[windowFilter, service, tenant]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Explain change" }));
    expect(screen.getByText(/2 active filters/)).toBeVisible();
    expect(state.start).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Start analysis" }));
    expect(state.start).toHaveBeenCalledWith({
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      start: "2026-07-01T00:00:00.000Z",
      end: "2026-07-08T00:00:00.000Z",
      bucket: "day",
      scope: {
        filters: [
          { key: "service_name", op: "eq", value: "agent" },
          { key: "attr:customer.segment", op: "eq", value: "private segment" },
        ],
      },
    });
    const route = screen.getByTestId("location");
    await waitFor(() =>
      expect(route).toHaveTextContent(
        "/dashboard/insights/p1/reports/why/solution",
      ),
    );
    expect(route).toHaveTextContent("observe-graph");
    expect(route).not.toHaveTextContent("private segment");
  });

  it("starts a scalar eval comparison around a selected release only after confirmation", async () => {
    mount(<ObserveGraphWhy {...evaluation} filters={[windowFilter]} />);
    fireEvent.click(screen.getByRole("button", { name: "Explain change" }));
    fireEvent.mouseDown(screen.getByRole("combobox"));
    expect(screen.queryByText(/Old release/)).toBeNull();
    fireEvent.click(
      screen.getByRole("option", { name: /Routed model traffic/ }),
    );
    expect(state.start).not.toHaveBeenCalled();
    fireEvent.click(
      await screen.findByRole("button", { name: "Start analysis" }),
    );
    expect(state.start).toHaveBeenCalledWith(
      expect.objectContaining({
        metric: { type: "eval_metric", id: config },
        compare: "before_marker",
        marker_id: "m1",
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent("solution"),
    );
  });

  it.each([
    { ...span, filters: [] },
    { ...span, filters: [windowFilter, tenant, tenant, tenant, tenant] },
    {
      ...span,
      filters: [
        windowFilter,
        {
          ...tenant,
          filter_config: { ...tenant.filter_config, filter_op: "contains" },
        },
      ],
    },
    { ...span, filters: [windowFilter, windowFilter] },
    { ...span, filters: [windowFilter], trafficLabel: "traces" },
    {
      ...span,
      filters: [windowFilter],
      metric: { id: "latency", apiType: "SYSTEM_METRIC" },
    },
    { ...evaluation, filters: [windowFilter, tenant] },
    {
      ...evaluation,
      filters: [windowFilter],
      metric: { ...evaluation.metric, outputType: "CHOICES" },
    },
    // A graph of one topic: the analysis would be of the whole project.
    { ...evaluation, filters: [windowFilter], topic: "want:t1" },
    { ...span, filters: [windowFilter], topic: "want:t1;outcome=unresolved" },
  ])("refuses unsupported scope or measure %#", (props) => {
    expect(observeGraphScope(props)).toBeNull();
  });

  it.each([
    { licensed: false },
    { enabled: false },
    { hub: false },
    { project: { id: "other" } },
    { project: { id: "p1", source: "simulator" } },
    { project: null },
  ])("hides unavailable project handoffs %#", (override) => {
    Object.assign(state, override);
    mount(<ProjectChangesLink origin="observe" projectId="p1" />);
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("viewers may open project context, but cannot start a graph analysis", () => {
    state.canRun = false;
    mount(
      <>
        <ProjectChangesLink origin="error-feed" projectId="p1" />
        <ObserveGraphWhy {...span} filters={[windowFilter]} />
      </>,
    );
    const link = screen.getByRole("link", { name: "Project changes" });
    expect(link).toHaveAttribute("href", "/dashboard/insights/p1/reports/why");
    expect(screen.queryByRole("button")).toBeNull();
    fireEvent.click(link);
    expect(screen.getByTestId("location")).toHaveTextContent("error-feed");
    expect(state.start).not.toHaveBeenCalled();
  });
});
