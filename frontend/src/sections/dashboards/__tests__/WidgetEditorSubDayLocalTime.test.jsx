import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "src/utils/test-utils";
import WidgetEditorView from "../WidgetEditorView";

const h = vi.hoisted(() => ({
  dashboard: null,
  apex: vi.fn(),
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
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    h.apex(props);
    return null;
  },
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

const complete = {
  query_complete: true,
  query_status: "complete",
  query_sampled: false,
};

async function openEditorPreview({
  chartType,
  preset,
  granularity,
  responseGranularity = granularity,
  timestamps,
}) {
  h.dashboard = {
    id: "dashboard",
    name: "Traces",
    widgets: [
      {
        id: "saved-widget",
        name: "Trace count",
        query_config: {
          project_ids: [],
          time_range: { preset },
          granularity,
          metrics: [
            {
              id: "trace_count",
              name: "trace_count",
              display_name: "Trace Count",
              type: "system_metric",
              source: "traces",
              aggregation: "count",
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
          granularity: responseGranularity,
          metrics: [
            {
              ...complete,
              name: "trace_count",
              aggregation: "count",
              series: [
                {
                  name: "Trace Count",
                  data: timestamps.map((timestamp, index) => ({
                    timestamp,
                    value: index + 1,
                  })),
                },
              ],
            },
          ],
        },
      },
    }),
  );
}

describe("WidgetEditorView sub-day local timezone formatting", () => {
  let xhrSpy = null;

  beforeEach(() => {
    h.apex.mockClear();
    h.query.mutate.mockReset();
    h.query.reset.mockReset();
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
    xhrSpy = vi
      .spyOn(XMLHttpRequest.prototype, "open")
      .mockImplementation(() => {
        throw new Error("Unexpected XMLHttpRequest");
      });
  });

  afterEach(() => {
    cleanup();
    xhrSpy?.mockRestore();
    xhrSpy = null;
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it("uses local time for hourly editor preview in Asia/Kolkata", async () => {
    vi.stubEnv("TZ", "Asia/Kolkata");
    const t0 = Date.parse("2026-12-23T09:00:00Z");
    const t1 = Date.parse("2026-12-23T10:00:00Z");

    await openEditorPreview({
      chartType: "line",
      preset: "today",
      granularity: "hour",
      timestamps: ["2026-12-23T09:00:00Z", "2026-12-23T10:00:00Z"],
    });

    await waitFor(() => expect(h.apex).toHaveBeenCalled());
    const opts = h.apex.mock.calls.at(-1)[0].options;
    expect(opts.xaxis.labels.datetimeUTC).toBe(false);
    const html = opts.tooltip.custom({
      series: [[1, 2]],
      seriesIndex: 0,
      dataPointIndex: 0,
      w: {
        globals: {
          seriesNames: ["Trace Count"],
          colors: ["rgb(37, 99, 235)"],
          seriesX: [[t0, t1]],
        },
      },
    });
    expect(html).toContain("Dec 23, 2026 14:30");
    expect(html).not.toContain("09:00");
    expect(screen.getAllByText("Dec 23, 14:30").length).toBeGreaterThan(0);
    expect(screen.queryByText("Dec 23, 09:00")).not.toBeInTheDocument();
  });

  it("uses local time for minute editor table in Asia/Kolkata", async () => {
    vi.stubEnv("TZ", "Asia/Kolkata");

    await openEditorPreview({
      chartType: "table",
      preset: "6h",
      granularity: "minute",
      timestamps: ["2026-12-23T09:15:00Z", "2026-12-23T09:16:00Z"],
    });

    expect(screen.getAllByText("14:45").length).toBeGreaterThan(0);
    expect(screen.queryByText("09:15")).not.toBeInTheDocument();
  });

  it("keeps UTC day buckets in editor preview (Los Angeles)", async () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    const dayTs = Date.parse("2026-12-15T00:00:00Z");

    await openEditorPreview({
      chartType: "stacked_line",
      preset: "7D",
      granularity: "day",
      timestamps: ["2026-12-15T00:00:00Z"],
    });

    await waitFor(() => expect(h.apex).toHaveBeenCalled());
    const opts = h.apex.mock.calls.at(-1)[0].options;
    expect(opts.xaxis.labels.datetimeUTC).toBe(true);
    expect(opts.tooltip.x.formatter(dayTs)).toBe("Dec 15, 2026");
    expect(screen.getAllByText("Dec 15").length).toBeGreaterThan(0);
    expect(screen.queryByText("Dec 14")).not.toBeInTheDocument();
  });

  it("wires beforeMount midnight tick fix on editor preview", async () => {
    vi.stubEnv("TZ", "Asia/Calcutta");

    await openEditorPreview({
      chartType: "line",
      preset: "today",
      granularity: "hour",
      timestamps: ["2026-12-31T18:00:00Z", "2026-12-31T19:00:00Z"],
    });

    await waitFor(() => expect(h.apex).toHaveBeenCalled());
    const opts = h.apex.mock.calls.at(-1)[0].options;
    expect(opts.xaxis.labels.datetimeUTC).toBe(false);
    expect(typeof opts.chart.events.beforeMount).toBe("function");

    const ctx = {};
    opts.chart.events.beforeMount(ctx);
    ctx.timeScale = {
      timeScaleArray: [],
      generateHourScale() {
        this.timeScaleArray.push({
          position: 30,
          value: 24,
          unit: "day",
          day: 1,
          hour: 0,
          year: 2026,
          month: 0,
        });
      },
    };
    ctx.timeScale.generateHourScale({
      firstVal: { minHour: 23, minMinute: 30, minSecond: 0 },
      currentDate: 31,
      currentMonth: 11,
      currentYear: 2026,
    });
    expect(ctx.timeScale.timeScaleArray[0]).toMatchObject({
      value: 1,
      day: 1,
      month: 0,
      year: 2027,
    });
  });
});
