import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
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

const baseMetric = {
  id: "trace_count",
  name: "Trace count",
  display_name: "Trace count",
  type: "system_metric",
  source: "traces",
  aggregation: "count",
};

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
  it("shows inline guidance on an unconfigured breakdown row and links back from Display tab", async () => {
    h.dashboard = dashboardWith([{ name: "", display_name: "" }]);
    render(<WidgetEditorView />);

    expect(
      await screen.findByText(
        "Select a breakdown attribute to split the chart into separate series.",
      ),
    ).toBeInTheDocument();

    const tabs = screen.getAllByRole("tab");
    fireEvent.click(tabs[1]);

    expect(
      await screen.findByText(
        "Finish selecting a Breakdown attribute in the Query tab to split this chart into multiple series.",
      ),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Go to Query" }));
    expect(
      await screen.findByText(
        "Select a breakdown attribute to split the chart into separate series.",
      ),
    ).toBeInTheDocument();
  });

  it("shows single-series guidance when a configured breakdown returns only a combined total series", async () => {
    h.dashboard = dashboardWith([
      {
        name: "model_name",
        display_name: "Model",
        type: "custom_attribute",
        source: "traces",
      },
    ]);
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
              series: [
                {
                  name: "total",
                  data: [
                    { timestamp: "2026-12-19T00:00:00+00:00", value: 12 },
                  ],
                },
              ],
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

    render(<WidgetEditorView />);

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalled());
    expect(
      await screen.findByText(
        "No distinct breakdown values found for the current query; the chart shows a single combined series.",
      ),
    ).toBeInTheDocument();
  });

  it("omits single-series guidance once distinct breakdown series are returned", async () => {
    h.dashboard = dashboardWith([
      {
        name: "model_name",
        display_name: "Model",
        type: "custom_attribute",
        source: "traces",
      },
    ]);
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
              series: [
                {
                  name: "gpt-4o",
                  data: [
                    { timestamp: "2026-12-19T00:00:00+00:00", value: 8 },
                  ],
                },
                {
                  name: "claude-sonnet",
                  data: [
                    { timestamp: "2026-12-19T00:00:00+00:00", value: 4 },
                  ],
                },
              ],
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

    render(<WidgetEditorView />);

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalled());
    expect(
      screen.queryByText(
        "No distinct breakdown values found for the current query; the chart shows a single combined series.",
      ),
    ).not.toBeInTheDocument();
  });
});
