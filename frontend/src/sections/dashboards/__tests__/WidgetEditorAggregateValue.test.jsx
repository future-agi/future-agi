import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import WidgetEditorView from "../WidgetEditorView";

// The editor preview shows the API's whole-window aggregate_value, as the
// saved widget does, not the mean of its buckets. Harness mirrors
// WidgetEditorBreakdownTypePreview.test.jsx: only the data hooks are mocked.
const h = vi.hoisted(() => ({
  dashboard: null,
  query: { mutate: vi.fn(), reset: vi.fn() },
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
  useResolveDashboardWorkspace: () => ({
    data: undefined,
    isFetching: false,
    error: null,
    refetch: vi.fn(),
  }),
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

const complete = {
  query_complete: true,
  query_status: "complete",
  query_sampled: false,
};

const buckets = (value) =>
  ["2026-07-09", "2026-07-10", "2026-07-11"].map((day) => ({
    timestamp: `${day}T00:00:00Z`,
    value,
  }));

async function openWithPreview(chartType, series) {
  h.dashboard = {
    id: "dashboard",
    name: "Traces",
    widgets: [
      {
        id: "saved-widget",
        name: "Unique traces",
        query_config: {
          project_ids: [],
          time_range: { preset: "7D" },
          granularity: "day",
          metrics: [
            {
              id: "trace_id",
              name: "trace_id",
              display_name: "Traces",
              type: "system_metric",
              source: "traces",
              aggregation: "count_distinct",
            },
          ],
          filters: [],
          breakdowns: [],
        },
        chart_config: { chart_type: chartType },
      },
    ],
  };
  render(<WidgetEditorView />);
  await waitFor(() => expect(h.query.mutate).toHaveBeenCalledOnce(), {
    timeout: 2500,
  });
  act(() =>
    h.query.mutate.mock.calls[0][1].onSuccess({
      data: {
        result: {
          ...complete,
          metrics: [
            {
              ...complete,
              name: "trace_id",
              aggregation: "count_distinct",
              series,
            },
          ],
        },
      },
    }),
  );
}

const rowFor = (name) =>
  screen.getAllByRole("row").find((row) => within(row).queryByText(name));

beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState(
    {},
    "",
    "/dashboard/dashboards/dashboard/widgets/saved-widget",
  );
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      throw new Error("Unexpected network request");
    }),
  );
  vi.spyOn(XMLHttpRequest.prototype, "open").mockImplementation(() => {
    throw new Error("Unexpected XMLHttpRequest");
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("WidgetEditor preview reads aggregate_value", () => {
  it("shows the whole-window value on the preview metric card", async () => {
    // Bucket mean 2, whole-window distinct count 6.
    await openWithPreview("metric", [
      { name: "total", data: buckets(2), aggregate_value: 6 },
    ]);

    expect(
      screen.getByRole("heading", { name: /^6(\.0+)?$/ }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: /^2(\.0+)?$/ }),
    ).not.toBeInTheDocument();
  });

  it("previews small and zero bars at their true widths", async () => {
    await openWithPreview("bar", [
      { name: "large", data: buckets(100), aggregate_value: 200 },
      { name: "small", data: buckets(1), aggregate_value: 1 },
      { name: "empty", data: buckets(0), aggregate_value: 0 },
    ]);

    const bars = screen.getAllByTestId("horizontal-bar-segment");
    expect(bars.map((bar) => getComputedStyle(bar).width)).toEqual([
      "100%",
      "0.5%",
      "0%",
    ]);
  });

  it("shows and sorts the series table by the whole-window value", async () => {
    // Bucket means put claude (2) above gpt (1); the window values put gpt
    // (7) above claude (5).
    await openWithPreview("line", [
      { name: "claude", data: buckets(2), aggregate_value: 5 },
      { name: "gpt", data: buckets(1), aggregate_value: 7 },
    ]);

    const gpt = rowFor("gpt");
    const claude = rowFor("claude");
    expect(within(gpt).getAllByRole("cell")[1]).toHaveTextContent(/^7(\.0+)?$/);
    expect(within(claude).getAllByRole("cell")[1]).toHaveTextContent(
      /^5(\.0+)?$/,
    );
    const rows = screen.getAllByRole("row");
    expect(rows.indexOf(gpt)).toBeLessThan(rows.indexOf(claude));
  });
});
