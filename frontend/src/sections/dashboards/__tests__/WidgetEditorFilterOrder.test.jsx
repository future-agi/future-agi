import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import WidgetEditorView, {
  isWidgetCatalogOptionAllowed,
} from "../WidgetEditorView";

const h = vi.hoisted(() => ({
  dashboard: null,
  query: { mutate: vi.fn(), reset: vi.fn() },
  write: { mutate: vi.fn(), mutateAsync: vi.fn() },
  catalog: {
    metrics: [],
    isLoading: false,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
  },
  agents: { data: [] },
  inventory: { filteredAttributes: [], inventoryControlProps: {} },
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardDetail: () => ({ data: h.dashboard, isLoading: false }),
  useDashboardQuery: () => h.query,
  useCreateWidget: () => h.write,
  useUpdateWidget: () => h.write,
  useDeleteWidget: () => h.write,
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
  useSnackbar: () => ({ enqueueSnackbar: h.enqueueSnackbar }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({
  default: (props) => <div data-testid={`apex-${props.type}`} />,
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

describe("WidgetEditorView Query tab section order", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.catalog = {
      metrics: [],
      isLoading: false,
      hasNextPage: false,
      fetchNextPage: vi.fn(),
    };
    h.dashboard = {
      id: "dashboard",
      name: "Dashboard",
      widgets: [
        {
          id: "saved-widget",
          name: "Saved widget",
          widget_type: "line",
          query_config: {
            project_ids: [],
            time_range: { preset: "7D" },
            granularity: "day",
            metrics: [],
            filters: [],
            breakdowns: [],
          },
          display_config: {},
        },
      ],
    };
  });

  afterEach(() => {
    cleanup();
  });

  it("renders the Filter section before the Metric section in the Query tab", () => {
    const { container } = render(<WidgetEditorView />);

    const filterTitle = container.querySelector(".filter-section-title");
    const metricTitle = container.querySelector(".metric-section-title");

    expect(filterTitle).not.toBeNull();
    expect(metricTitle).not.toBeNull();
    expect(
      filterTitle.compareDocumentPosition(metricTitle) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("shows trace filter attributes when opening the Filter picker before any metric is added", () => {
    h.catalog = {
      metrics: [
        {
          name: "service.name",
          displayName: "Service Name",
          propertyId: "attr:service.name",
          category: "system",
          source: "traces",
          dataType: "string",
        },
      ],
      isLoading: false,
      hasNextPage: false,
      fetchNextPage: vi.fn(),
    };

    const { container } = render(<WidgetEditorView />);
    const filterTitle = container.querySelector(".filter-section-title");
    fireEvent.click(filterTitle);

    expect(screen.getByText("Service Name")).toBeInTheDocument();
    expect(screen.queryByText("No attributes found")).toBeNull();
  });

  it("defaults empty selectedMetricSources to traces in filter mode only", () => {
    const traceFilter = {
      name: "service.name",
      category: "system",
      source: "traces",
    };
    expect(
      isWidgetCatalogOptionAllowed(traceFilter, "filter", {
        selectedMetricSources: [],
      }),
    ).toBe(true);
    expect(
      isWidgetCatalogOptionAllowed(traceFilter, "filter", {
        selectedMetricSources: ["datasets"],
      }),
    ).toBe(false);
  });

  it("blocks incompatible dataset metrics when a trace filter is already selected", () => {
    const traceFilter = {
      id: "service.name",
      name: "service.name",
      category: "system",
      source: "traces",
    };
    const datasetMetric = {
      id: "row_count",
      name: "row_count",
      category: "system",
      source: "datasets",
    };
    const traceMetric = {
      id: "latency",
      name: "latency",
      category: "system",
      source: "traces",
    };

    expect(
      isWidgetCatalogOptionAllowed(datasetMetric, "metric", {
        selectedMetrics: [],
        selectedFilters: [traceFilter],
      }),
    ).toBe(false);
    expect(
      isWidgetCatalogOptionAllowed(traceMetric, "metric", {
        selectedMetrics: [],
        selectedFilters: [traceFilter],
      }),
    ).toBe(true);
  });

  it("hides incompatible dataset metrics in the Metric picker after adding a trace filter", () => {
    h.catalog = {
      metrics: [
        {
          name: "service.name",
          displayName: "Service Name",
          propertyId: "attr:service.name",
          category: "system",
          source: "traces",
          dataType: "string",
        },
        {
          name: "latency",
          displayName: "Latency",
          propertyId: "attr:latency",
          category: "system",
          source: "traces",
          dataType: "number",
        },
        {
          name: "row_count",
          displayName: "Dataset Row Count",
          propertyId: "attr:row_count",
          category: "system",
          source: "datasets",
          dataType: "number",
        },
      ],
      isLoading: false,
      hasNextPage: false,
      fetchNextPage: vi.fn(),
    };

    const { container } = render(<WidgetEditorView />);

    const filterTitle = container.querySelector(".filter-section-title");
    fireEvent.click(filterTitle);
    fireEvent.click(screen.getByText("Service Name"));

    const metricTitle = container.querySelector(".metric-section-title");
    fireEvent.click(metricTitle);

    expect(screen.getByText("Latency")).toBeInTheDocument();
    expect(screen.queryByText("Dataset Row Count")).toBeNull();
  });
});
