import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, waitFor } from "src/utils/test-utils";
import WidgetChart from "../WidgetChart";
import WidgetEditorView from "../WidgetEditorView";

const h = vi.hoisted(() => ({
  dashboard: null,
  query: {
    data: null,
    isPending: false,
    isError: false,
    mutate: vi.fn(),
    reset: vi.fn(),
  },
  write: { mutate: vi.fn(), mutateAsync: vi.fn().mockResolvedValue({}) },
  catalog: {
    metrics: [],
    isLoading: false,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
  },
  agents: { data: [] },
  inventory: { filteredAttributes: [], inventoryControlProps: {} },
  apex: vi.fn(),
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
  useParams: () => ({ dashboardId: "dashboard-1", widgetId: "widget-1" }),
  useNavigate: () => vi.fn(),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));

vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => ({ canDelete: true, isReadOnly: false }),
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    h.apex(props);
    return <div data-testid={`apex-${props.type}`} />;
  },
}));

vi.mock("../ChartLegend", () => ({ default: () => null }));

vi.mock("src/components/filter-value-label", () => ({
  default: () => null,
  useResolvedFilterOptions: () => ({ options: [] }),
  shouldShowFilterValueContinuation: () => false,
}));

vi.mock("src/sections/projects/LLMTracing/useCursorAttributeInventory", () => ({
  useLegacyCursorAttributeInventory: () => h.inventory,
  attributeInventoryKey: ({ key, type }) => `${key}:${type}`,
}));

const RAW_LABEL = "<b data-x=\"1\">tier & 'gold'</b>";
const ESCAPED_LABEL =
  "&lt;b data-x=&quot;1&quot;&gt;tier &amp; &#039;gold&#039;&lt;/b&gt;";

const stackedQueryResult = {
  data: {
    result: {
      query_complete: true,
      query_status: "complete",
      query_sampled: false,
      query_completed_at: "2026-12-23T00:00:00Z",
      metrics: [
        {
          name: "trace_count",
          aggregation: "count",
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          series: [
            {
              name: RAW_LABEL,
              data: [{ timestamp: "2026-12-22T00:00:00Z", value: 12 }],
            },
            {
              name: "gold",
              data: [{ timestamp: "2026-12-22T00:00:00Z", value: 8 }],
            },
          ],
        },
      ],
    },
  },
};

beforeEach(() => {
  vi.clearAllMocks();
  h.dashboard = null;
  h.query.data = stackedQueryResult;
  h.query.isPending = false;
  h.query.isError = false;
});

afterEach(() => {
  cleanup();
});

describe("Stacked widget chart tooltips render breakdown labels as plain text", () => {
  it.each(["stacked_column", "stacked_line"])(
    "WidgetChart escapes series names in tooltip.y.title.formatter for %s",
    (chartType) => {
      render(
        <WidgetChart
          widget={{
            id: "widget-1",
            name: "Trace count by tier",
            query_config: {
              metrics: [{ name: "trace_count", aggregation: "count" }],
              breakdowns: [{ name: "customer.tier", type: "custom_attribute" }],
            },
            chart_config: { chart_type: chartType },
          }}
        />,
      );

      expect(h.apex).toHaveBeenCalled();
      const options = h.apex.mock.calls.at(-1)?.[0]?.options;
      const titleFormatter = options?.tooltip?.y?.title?.formatter;
      expect(typeof titleFormatter).toBe("function");
      expect(titleFormatter(RAW_LABEL)).toBe(`${ESCAPED_LABEL}: `);
      expect(titleFormatter(null)).toBe("");
    },
  );

  it("WidgetEditorView escapes series names in stacked preview tooltip.y.title.formatter", async () => {
    h.query.mutate.mockImplementation((_vars, callbacks) => {
      callbacks?.onSuccess?.(stackedQueryResult);
    });
    h.dashboard = {
      id: "dashboard-1",
      name: "Observe",
      widgets: [
        {
          id: "widget-1",
          name: "Trace count by tier",
          query_config: {
            project_ids: [],
            time_range: { preset: "7D" },
            granularity: "day",
            metrics: [
              {
                name: "trace_count",
                type: "system_metric",
                aggregation: "count",
              },
            ],
            filters: [],
            breakdowns: [
              {
                name: "customer.tier",
                type: "custom_attribute",
                attribute_key: "customer.tier",
                attribute_type: "string",
                source: "traces",
              },
            ],
          },
          chart_config: { chart_type: "stacked_column" },
        },
      ],
    };

    render(<WidgetEditorView />);

    await waitFor(
      () => {
        expect(h.apex).toHaveBeenCalled();
      },
      { timeout: 3000 },
    );

    const options = h.apex.mock.calls.at(-1)?.[0]?.options;
    const titleFormatter = options?.tooltip?.y?.title?.formatter;
    expect(typeof titleFormatter).toBe("function");
    expect(titleFormatter(RAW_LABEL)).toBe(`${ESCAPED_LABEL}: `);
    expect(titleFormatter(undefined)).toBe("");
  });
});
