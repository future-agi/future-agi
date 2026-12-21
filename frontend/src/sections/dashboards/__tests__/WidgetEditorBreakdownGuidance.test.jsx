import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import WidgetEditorView from "../WidgetEditorView";

const h = vi.hoisted(() => ({
  dashboard: null,
  query: { mutate: vi.fn(), reset: vi.fn(), isPending: false },
  write: { mutate: vi.fn(), mutateAsync: vi.fn().mockResolvedValue({}) },
  catalog: {
    metrics: [],
    isLoading: false,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
  },
  agents: { data: [] },
  inventory: { filteredAttributes: [], inventoryControlProps: {} },
  resolveWorkspace: {
    data: undefined,
    isFetching: false,
    error: null,
    refetch: vi.fn(),
  },
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardDetail: () => ({ data: h.dashboard, isLoading: false }),
  useDashboardQuery: () => h.query,
  useCreateWidget: () => h.write,
  useUpdateWidget: () => h.write,
  useDeleteWidget: () => h.write,
  useReorderWidgets: () => h.write,
  useSimulationAgents: () => h.agents,
  usePropertyCatalog: () => h.catalog,
  useLegacyDashboardMetricsPaginated: () => h.catalog,
  isPropertyCatalogNotReadyError: () => false,
  useResolveDashboardWorkspace: () => h.resolveWorkspace,
}));
vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useParams: () => ({ dashboardId: "dashboard", widgetId: "saved-widget" }),
  useNavigate: () => vi.fn(),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace" }),
}));
vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => ({ canDelete: true, isReadOnly: false }),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("src/components/filter-value-label", () => ({
  default: () => null,
  useResolvedFilterOptions: () => ({ options: [] }),
  shouldShowFilterValueContinuation: () => false,
}));
vi.mock("src/sections/projects/LLMTracing/useCursorAttributeInventory", () => ({
  useLegacyCursorAttributeInventory: () => h.inventory,
  attributeInventoryKey: ({ key, type }) => `${key}:${type}`,
}));

const GUIDANCE_TEXT =
  "No distinct breakdown values found for the current query; the chart shows a single combined series.";

const baseMetric = {
  id: "trace_count",
  name: "Trace count",
  display_name: "Trace count",
  type: "system_metric",
  source: "traces",
  aggregation: "count",
};

const configuredBreakdown = [
  {
    name: "model_name",
    display_name: "Model",
    type: "custom_attribute",
    source: "traces",
  },
];

const dashboardWith = (breakdowns) => ({
  id: "dashboard",
  name: "Guidance dashboard",
  widgets: [
    {
      id: "saved-widget",
      name: "Breakdown guidance widget",
      query_config: {
        project_ids: [],
        time_range: { preset: "7D" },
        granularity: "day",
        metrics: [baseMetric],
        filters: [],
        breakdowns,
      },
      chart_config: { chart_type: "line" },
    },
  ],
});

const mockExactSeries = (series) => {
  h.query.mutate.mockImplementation((_req, opts) => {
    opts?.onSuccess?.({
      status: true,
      result: {
        metrics: [
          {
            id: "trace_count",
            name: "Trace count",
            aggregation: "count",
            unit: "",
            series,
            query_complete: true,
            query_status: "complete",
            query_exact: true,
            query_sampled: false,
          },
        ],
        query_complete: true,
        query_status: "complete",
        query_exact: true,
        query_sampled: false,
      },
    });
  });
};

beforeEach(() => {
  vi.clearAllMocks();
  h.query.isPending = false;
  h.catalog.metrics = [];
  window.history.replaceState(
    {},
    "",
    "/dashboard/dashboards/dashboard/widgets/saved-widget",
  );
});

afterEach(() => {
  cleanup();
});

describe("WidgetEditorView breakdown inline guidance", () => {
  it("shows single-series guidance when a configured breakdown returns a non-null combined total series", async () => {
    h.dashboard = dashboardWith(configuredBreakdown);
    mockExactSeries([
      {
        name: "total",
        data: [{ timestamp: "2026-12-19T00:00:00+00:00", value: 12 }],
      },
    ]);

    render(<WidgetEditorView />);

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalled());
    const callout = await screen.findByText(GUIDANCE_TEXT);
    expect(callout).toBeInTheDocument();
    expect(callout.closest('[role="note"]')).toHaveAttribute(
      "aria-live",
      "polite",
    );
  });

  it("omits single-series guidance when the combined total series has only null points", async () => {
    h.dashboard = dashboardWith(configuredBreakdown);
    mockExactSeries([
      {
        name: "total",
        data: [{ timestamp: "2026-12-19T00:00:00+00:00", value: null }],
      },
    ]);

    render(<WidgetEditorView />);

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.getAllByText(/Trace count/i).length).toBeGreaterThan(0),
    );
    expect(screen.queryByText(GUIDANCE_TEXT)).not.toBeInTheDocument();
  });

  it("omits single-series guidance when no breakdown is configured", async () => {
    h.dashboard = dashboardWith([]);
    mockExactSeries([
      {
        name: "total",
        data: [{ timestamp: "2026-12-19T00:00:00+00:00", value: 12 }],
      },
    ]);

    render(<WidgetEditorView />);

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.getAllByText(/Trace count/i).length).toBeGreaterThan(0),
    );
    expect(screen.queryByText(GUIDANCE_TEXT)).not.toBeInTheDocument();
  });

  it("omits single-series guidance while the preview query is pending", async () => {
    h.dashboard = dashboardWith(configuredBreakdown);
    h.query.isPending = true;
    mockExactSeries([
      {
        name: "total",
        data: [{ timestamp: "2026-12-19T00:00:00+00:00", value: 12 }],
      },
    ]);

    render(<WidgetEditorView />);

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalled());
    expect(screen.queryByText(GUIDANCE_TEXT)).not.toBeInTheDocument();
  });

  it("omits single-series guidance once distinct breakdown series are rendered", async () => {
    h.dashboard = dashboardWith(configuredBreakdown);
    mockExactSeries([
      {
        name: "gpt-4o",
        data: [{ timestamp: "2026-12-19T00:00:00+00:00", value: 8 }],
      },
      {
        name: "claude-sonnet",
        data: [{ timestamp: "2026-12-19T00:00:00+00:00", value: 4 }],
      },
    ]);

    render(<WidgetEditorView />);

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalled());
    expect((await screen.findAllByText(/gpt-4o/)).length).toBeGreaterThan(0);
    expect(screen.queryByText(GUIDANCE_TEXT)).not.toBeInTheDocument();
  });
});
