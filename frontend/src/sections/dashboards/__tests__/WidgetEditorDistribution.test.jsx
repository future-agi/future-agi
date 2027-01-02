import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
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
  resolveWorkspace: {
    data: undefined,
    isFetching: false,
    error: null,
    refetch: vi.fn(),
  },
  enqueueSnackbar: vi.fn(),
  apex: vi.fn(),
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
  useSnackbar: () => ({ enqueueSnackbar: h.enqueueSnackbar }),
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

const EVAL = "11111111-1111-4111-8111-111111111111";
// A numeric trace eval exactly as the editor saves it.
const QUALITY = {
  id: EVAL,
  name: EVAL,
  display_name: "Quality",
  property_id: `eval_template:${EVAL}`,
  type: "eval_metric",
  source: "traces",
  aggregation: "avg",
  output_type: "SCORE",
  config_id: EVAL,
};

const savedQuery = (overrides = {}) => ({
  project_ids: [],
  time_range: { preset: "7D" },
  granularity: "day",
  metrics: [QUALITY],
  filters: [],
  breakdowns: [],
  ...overrides,
});

// The request a distribution widget sends: same query, counted, in
// distribution mode, and with no granularity since a histogram is not split
// over time.
const { granularity: _granularity, ...DISTRIBUTION_QUERY } = savedQuery({
  query_mode: "distribution",
  metrics: [{ ...QUALITY, aggregation: "count" }],
});

function openSavedWidget(queryConfig, chartType) {
  h.dashboard = {
    id: "dashboard",
    name: "Eval scores",
    widgets: [
      {
        id: "saved-widget",
        name: "Quality scores",
        query_config: queryConfig,
        chart_config: { chart_type: chartType },
      },
    ],
  };
  render(<WidgetEditorView />);
}

const previewRequest = (index) => h.query.mutate.mock.calls[index][0];

// The header's more-actions button shows only an icon; it sits just before
// Close.
async function duplicateFromMoreMenu() {
  fireEvent.click(
    screen.getByRole("button", { name: "Close" }).previousElementSibling,
  );
  fireEvent.click(await screen.findByRole("menuitem", { name: "Duplicate" }));
}

beforeEach(() => {
  vi.clearAllMocks();
  h.write.mutateAsync.mockResolvedValue({});
  window.history.replaceState(
    {},
    "",
    "/dashboard/dashboards/dashboard/widgets/saved-widget",
  );
  // Any unmocked browser request is a test error, never a service fallback.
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

describe("WidgetEditor eval score distribution", () => {
  it("offers Distribution and saves the widget with a counted distribution query", async () => {
    openSavedWidget(savedQuery(), "column");
    await waitFor(() => expect(h.query.mutate).toHaveBeenCalledOnce(), {
      timeout: 2500,
    });
    // Other chart types keep their query exactly as saved.
    expect(previewRequest(0).queryConfig).toEqual(savedQuery());

    // The chart type select shows the current type as its value.
    const chartTypeSelect = Array.from(
      document.querySelectorAll('[aria-haspopup="listbox"]'),
    ).find((element) => element.textContent === "Column");
    expect(chartTypeSelect).toBeDefined();
    fireEvent.mouseDown(chartTypeSelect);
    fireEvent.click(
      within(screen.getByRole("listbox")).getByRole("option", {
        name: "Distribution",
      }),
    );

    await waitFor(() => expect(h.query.mutate).toHaveBeenCalledTimes(2), {
      timeout: 2500,
    });
    expect(previewRequest(1).queryConfig).toEqual(DISTRIBUTION_QUERY);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.write.mutateAsync).toHaveBeenCalledOnce());
    const [{ widgetId, data }] = h.write.mutateAsync.mock.calls[0];
    expect(widgetId).toBe("saved-widget");
    expect(data.query_config).toEqual(DISTRIBUTION_QUERY);
    expect(data.chart_config.chart_type).toBe("distribution");
  });

  it("reopens a saved distribution and previews its score buckets", async () => {
    openSavedWidget(DISTRIBUTION_QUERY, "distribution");
    await waitFor(() => expect(h.query.mutate).toHaveBeenCalledOnce(), {
      timeout: 2500,
    });
    expect(previewRequest(0).queryConfig).toEqual(DISTRIBUTION_QUERY);

    act(() =>
      h.query.mutate.mock.calls[0][1].onSuccess({
        data: {
          result: {
            query_complete: true,
            query_status: "complete",
            query_sampled: false,
            query_completed_at: "2026-07-09T01:00:00Z",
            metrics: [
              {
                id: EVAL,
                name: "Quality",
                aggregation: "count",
                unit: "",
                unscored_count: 0,
                query_complete: true,
                query_status: "complete",
                query_sampled: false,
                series: [
                  {
                    name: "total",
                    data: [
                      { bucket_start: 0, bucket_end: 0.5, value: 4 },
                      { bucket_start: 0.5, bucket_end: 1, value: 9 },
                    ],
                  },
                ],
              },
            ],
          },
        },
      }),
    );

    expect(await screen.findByTestId("apex-bar")).toBeInTheDocument();
    const { options, series } = h.apex.mock.calls.at(-1)[0];
    expect(options.xaxis.categories).toEqual(["0–0.5", "0.5–1"]);
    expect(series[0].data).toEqual([4, 9]);
  });

  it("explains, and neither previews nor saves, a distribution the backend would refuse", async () => {
    const second = { ...QUALITY, id: "m1", name: "relevance" };
    openSavedWidget(
      { ...DISTRIBUTION_QUERY, metrics: [...DISTRIBUTION_QUERY.metrics, second] },
      "distribution",
    );

    expect(
      await screen.findByText(
        "A score distribution needs exactly one eval metric.",
      ),
    ).toBeInTheDocument();
    // Past the preview debounce: nothing was sent.
    await act(() => new Promise((resolve) => setTimeout(resolve, 600)));
    expect(h.query.mutate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.enqueueSnackbar).toHaveBeenCalledWith(
      "A score distribution needs exactly one eval metric.",
      { variant: "warning" },
    );
    expect(h.write.mutateAsync).not.toHaveBeenCalled();
  });

  it("warns instead of duplicating a distribution the backend would refuse", async () => {
    const second = { ...QUALITY, id: "m1", name: "relevance" };
    openSavedWidget(
      { ...DISTRIBUTION_QUERY, metrics: [...DISTRIBUTION_QUERY.metrics, second] },
      "distribution",
    );
    expect(
      await screen.findByText(
        "A score distribution needs exactly one eval metric.",
      ),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Close" }).previousElementSibling,
    );
    const duplicate = await screen.findByRole("menuitem", {
      name: "Duplicate",
    });
    // The blocked query disables Duplicate, as it blocks Save.
    expect(duplicate).toHaveAttribute("aria-disabled", "true");
    // The handler still refuses if the item is reached anyway.
    fireEvent.click(duplicate);

    expect(h.enqueueSnackbar).toHaveBeenCalledWith(
      "A score distribution needs exactly one eval metric.",
      { variant: "warning" },
    );
    expect(h.write.mutateAsync).not.toHaveBeenCalled();
  });

  it("reports a duplicate the server rejects", async () => {
    h.write.mutateAsync.mockRejectedValueOnce(new Error("write failed"));
    openSavedWidget(DISTRIBUTION_QUERY, "distribution");
    await waitFor(() => expect(h.query.mutate).toHaveBeenCalledOnce(), {
      timeout: 2500,
    });

    await duplicateFromMoreMenu();

    await waitFor(() =>
      expect(h.enqueueSnackbar).toHaveBeenCalledWith(
        "Failed to duplicate widget",
        { variant: "error" },
      ),
    );
    expect(h.write.mutateAsync).toHaveBeenCalledOnce();
    expect(h.enqueueSnackbar).not.toHaveBeenCalledWith("Widget duplicated", {
      variant: "success",
    });
  });
});
