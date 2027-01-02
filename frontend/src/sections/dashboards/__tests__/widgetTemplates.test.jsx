/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import WIDGET_TEMPLATES from "../widgetTemplates";
import WidgetEditorView from "../WidgetEditorView";

const h = vi.hoisted(() => ({
  routeParams: { dashboardId: "dash-1", widgetId: "new" },
  dashboard: { id: "dash-1", name: "Overview", workspace: "ws-1", widgets: [] },
  query: { mutate: vi.fn(), reset: vi.fn() },
  create: { mutateAsync: vi.fn(), mutate: vi.fn(), isPending: false },
  update: { mutateAsync: vi.fn(), mutate: vi.fn(), isPending: false },
  del: { mutate: vi.fn(), isPending: false },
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
  useCreateWidget: () => h.create,
  useUpdateWidget: () => h.update,
  useDeleteWidget: () => h.del,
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
  useParams: () => h.routeParams,
  useNavigate: () => vi.fn(),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ isReady: true, currentWorkspaceId: "ws-1" }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ isReady: true, currentOrganizationId: "org-1" }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ authenticated: true, user: { id: "u-1" } }),
}));

vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => ({ canDelete: true, isReadOnly: false }),
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("react-apexcharts", () => ({
  default: () => <div data-testid="preview-chart" />,
}));

vi.mock("../ChartLegend", () => ({
  default: () => <div data-testid="preview-legend" />,
}));

vi.mock("src/components/filter-value-label", () => ({
  default: () => null,
  useResolvedFilterOptions: () => ({ options: [] }),
  shouldShowFilterValueContinuation: () => false,
}));

vi.mock("src/sections/projects/LLMTracing/useCursorAttributeInventory", () => ({
  useLegacyCursorAttributeInventory: () => h.inventory,
  attributeInventoryKey: ({ key, type }) => `${key}:${type}`,
}));

const renderEditor = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <WidgetEditorView />
    </QueryClientProvider>,
  );
};

describe("WIDGET_TEMPLATES", () => {
  it("defines canonical trace-based starter templates with no template flags", () => {
    expect(WIDGET_TEMPLATES.map((t) => t.id)).toEqual([
      "daily-traces",
      "p95-latency",
      "cost-by-model",
      "error-rate",
    ]);
    WIDGET_TEMPLATES.forEach((tpl) => {
      expect(tpl.queryConfig.metrics.length).toBeGreaterThan(0);
      expect(tpl.chartConfig.chartType).toBeTruthy();
      expect(tpl.queryConfig.templateId).toBeUndefined();
      expect(tpl.chartConfig.templateId).toBeUndefined();
    });
  });
});

describe("WidgetEditorView starter template picker", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.routeParams = { dashboardId: "dash-1", widgetId: "new" };
    h.dashboard = {
      id: "dash-1",
      name: "Overview",
      workspace: "ws-1",
      widgets: [],
    };
    h.create.mutateAsync.mockResolvedValue({ id: "w-new" });
  });

  afterEach(() => {
    cleanup();
  });

  it("shows Start from template on new widgets and prefills query and chart config", async () => {
    renderEditor();

    const trigger = screen.getByRole("button", { name: "Start from template" });
    fireEvent.click(trigger);

    fireEvent.click(screen.getByText("Cost by Model"));

    await waitFor(() => {
      expect(screen.getByText("Cost by Model")).toBeInTheDocument();
    });
    expect(screen.getByText("Cost")).toBeInTheDocument();
    expect(screen.getByText("Model")).toBeInTheDocument();
  });

  it("hides Start from template when editing an existing saved widget", () => {
    h.routeParams = { dashboardId: "dash-1", widgetId: "saved-1" };
    h.dashboard = {
      id: "dash-1",
      name: "Overview",
      workspace: "ws-1",
      widgets: [
        {
          id: "saved-1",
          name: "Saved Widget",
          query_config: {
            metrics: [
              {
                name: "latency",
                type: "system_metric",
                source: "traces",
                aggregation: "p95",
              },
            ],
            filters: [],
            breakdowns: [],
            time_range: { preset: "7D" },
            granularity: "day",
          },
          chart_config: { chart_type: "line" },
        },
      ],
    };

    renderEditor();

    expect(
      screen.queryByRole("button", { name: "Start from template" }),
    ).toBeNull();
  });
});
