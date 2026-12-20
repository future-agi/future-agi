import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render } from "src/utils/test-utils";
import WidgetEditorView from "../WidgetEditorView";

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
});
