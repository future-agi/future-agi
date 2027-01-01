import React from "react";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import DashboardDetailView from "../DashboardDetailView";
import { DASHBOARD_QUERY_STALE_TIME_MS } from "../hooks/useDashboardWidgetQueryCache";
import {
  resolveGlobalDateRange,
  toTimeRangePayload,
} from "../dashboardDateRange";

// Keep the real dashboard, calendar, WidgetChart, React Query and Axios request
// path. MSW replaces only the server; metric cards render without a chart stub.
// Navigation is recorded rather than performed.
const navigateSpy = vi.hoisted(() => vi.fn());
vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useNavigate: () => navigateSpy,
  useParams: () => ({ dashboardId: "date-dashboard" }),
}));
vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => ({ canUpdate: true, isReadOnly: false }),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/sections/common/format/fmt", async (importOriginal) => ({
  ...(await importOriginal()),
  viewerTimeZone: () => "America/Los_Angeles",
}));

const server = setupServer();
let client;
let requests;
const widget = {
  id: "date-widget",
  name: "Synthetic latency",
  width: 12,
  position: 0,
  query_config: {
    metrics: [{ type: "system_metric", name: "latency", aggregation: "avg" }],
    time_range: { preset: "7D" },
  },
  chart_config: { chart_type: "metric" },
};

const savedWindow = {
  custom_start: "2026-10-25T23:00:00Z",
  custom_end: "2026-10-26T00:00:00Z",
};
const pinnedWidget = {
  ...widget,
  query_config: {
    metrics: [
      {
        type: "derived_metric",
        name: "Resolution",
        aggregation: "avg",
        derived_run_id: "50e51108-84cd-4485-8ec1-d81e15b1d070",
      },
    ],
    time_range: savedWindow,
  },
};

// Requests go through the real axios client, whose contract check would
// otherwise load the contract on the first request and delay it.
beforeAll(() => loadOpenApiContract());
beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterAll(() => server.close());
beforeEach(() => {
  window.history.replaceState({}, "", "/");
  requests = [];
  navigateSpy.mockClear();
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
  server.use(
    http.post("*/tracer/dashboard/query/", async ({ request }) => {
      const body = await request.json();
      const outsideSavedWindow =
        body.metrics[0].derived_run_id &&
        body.time_range.custom_end !== savedWindow.custom_end;
      requests.push({
        body,
        refresh: new URL(request.url).searchParams.get("refresh"),
      });
      return HttpResponse.json({
        result: {
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          query_completed_at: "2026-11-01T12:00:00Z",
          metrics: [
            {
              name: "Latency",
              aggregation: "avg",
              query_complete: true,
              query_status: "complete",
              query_sampled: false,
              series: [
                {
                  name: "total",
                  data: outsideSavedWindow
                    ? []
                    : [
                        {
                          timestamp:
                            body.time_range.custom_end ??
                            "2026-11-01T00:00:00Z",
                          value: 42,
                        },
                      ],
                },
              ],
            },
          ],
        },
      });
    }),
  );
});
afterEach(() => {
  cleanup();
  client.clear();
  server.resetHandlers();
  vi.useRealTimers();
  window.history.replaceState({}, "", "/");
});

async function openDashboard(dashboardWidget = widget, ...otherWidgets) {
  client.setQueryData(["dashboards", "detail", "date-dashboard"], {
    data: {
      result: {
        id: "date-dashboard",
        name: "Date selection",
        widgets: [dashboardWidget, ...otherWidgets],
      },
    },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <DashboardDetailView />
    </QueryClientProvider>,
  );
  await waitFor(() => {
    const error = client
      .getMutationCache()
      .getAll()
      .find((mutation) => mutation.state.error)?.state.error;
    if (error) throw error;
    expect(requests).toHaveLength(1);
  });
  await waitFor(() =>
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent("42"),
  );
  expect(requests).toHaveLength(1);
  vi.useFakeTimers();
  return view;
}

async function advance(ms) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function setCustomDay() {
  fireEvent.click(screen.getByText("Custom", { exact: true }));
  for (const label of ["Start Date", "End Date"]) {
    fireEvent.change(screen.getByLabelText(label), {
      target: { value: "2026-11-01" },
    });
  }
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
}

const customDay = {
  custom_start: new Date(2026, 10, 1).toISOString(),
  custom_end: new Date(2026, 10, 2).toISOString(),
};

// Path and query of the latest navigation (into the widget editor, here).
function lastNavigation() {
  expect(navigateSpy).toHaveBeenCalled();
  const [target] = navigateSpy.mock.calls.at(-1);
  const url = new URL(target, "http://localhost");
  return { path: url.pathname, query: Object.fromEntries(url.searchParams) };
}

describe("dashboard date request integration", () => {
  it("highlights each preset immediately and sends only the final range after 500 ms", async () => {
    await openDashboard();
    for (const label of ["Today", "7D", "30D"]) {
      fireEvent.click(screen.getByText(label, { exact: true }));
      expect(screen.getByText(label).closest(".MuiChip-root")).toHaveClass(
        "MuiChip-filled",
      );
      await advance(100);
      expect(requests).toHaveLength(1);
      expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent(
        /^42(?:\.0+)?$/,
      );
    }
    await advance(399);
    expect(requests).toHaveLength(1);
    await advance(1);
    expect(requests).toHaveLength(2);
    expect(requests[1].body.time_range).toEqual(
      toTimeRangePayload(resolveGlobalDateRange("30D", null)),
    );
    await advance(500);
    expect(requests).toHaveLength(2);
  });

  it.each([false, true])(
    "restores the saved query window (another preset pending: %s)",
    async (pending) => {
      await openDashboard(pinnedWidget);
      vi.setSystemTime(new Date("2026-11-21T12:00:00Z"));
      expect(requests[0].body.time_range).toEqual(savedWindow);
      fireEvent.click(screen.getByText("Today", { exact: true }));
      await advance(500);
      expect(requests[1].body.time_range).toEqual(
        toTimeRangePayload(resolveGlobalDateRange("today", null)),
      );
      await advance(10);
      const restore = screen.getByRole("button", {
        name: "Restore saved window",
      });
      if (pending) {
        fireEvent.click(screen.getByText("7D", { exact: true }));
        await advance(100);
        expect(requests).toHaveLength(2);
      }
      fireEvent.click(restore);
      await advance(pending ? 600 : 0);
      expect(requests.slice(2).map(({ body }) => body.time_range)).toEqual([
        savedWindow,
      ]);
      expect(screen.getByText("Default").closest(".MuiChip-root")).toHaveClass(
        "MuiChip-filled",
      );
    },
  );

  it("sends the viewer zone for a saved Today widget, and date-bar bounds without it", async () => {
    await openDashboard({
      ...widget,
      query_config: { ...widget.query_config, time_range: { preset: "today" } },
    });
    expect(requests[0].body.time_range).toEqual({
      preset: "today",
      timezone: "America/Los_Angeles",
    });
    const now = new Date();
    const nov21 = new Date("2026-11-21T12:00:00Z");
    const sameLocalDay =
      now.getFullYear() === nov21.getFullYear() &&
      now.getMonth() === nov21.getMonth() &&
      now.getDate() === nov21.getDate();
    vi.setSystemTime(sameLocalDay ? new Date("2026-11-22T12:00:00Z") : nov21);
    fireEvent.click(screen.getByText("Today", { exact: true }));
    await advance(500);
    // Advancing to another calendar day rolls the Today cache scope over,
    // refetching the saved Today widget before the debounced date-bar range commits.
    expect(requests).toHaveLength(3);
    expect(requests[1].body.time_range).toEqual({
      preset: "today",
      timezone: "America/Los_Angeles",
    });
    expect(requests[2].body.time_range).toEqual(
      toTimeRangePayload(resolveGlobalDateRange("today", null)),
    );
    expect(requests[2].body.time_range).not.toHaveProperty("timezone");
  });

  it("applies custom Done immediately and cancels a pending preset", async () => {
    await openDashboard();
    fireEvent.click(screen.getByText("30D", { exact: true }));
    await advance(100);
    expect(requests).toHaveLength(1);
    setCustomDay();
    await advance(0);
    expect(requests).toHaveLength(2);
    expect(requests[1].body.time_range).toEqual(customDay);
    await advance(500);
    expect(requests).toHaveLength(2);
    fireEvent.click(screen.getByText("Nov 01 - Nov 01", { exact: true }));
    expect(screen.getByLabelText("End Date")).toHaveValue("2026-11-01");
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await advance(0);
    // Exact unchanged custom bounds hit the 60s query cache instead of
    // re-issuing a duplicate POST immediately.
    expect(requests).toHaveLength(2);
    await advance(DASHBOARD_QUERY_STALE_TIME_MS);
    fireEvent.click(screen.getByText("Nov 01 - Nov 01", { exact: true }));
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await advance(0);
    expect(requests).toHaveLength(3);
    expect(requests[2].body.time_range).toEqual(customDay);
  });

  it("opens a widget's editor on the custom day picked on the dashboard", async () => {
    await openDashboard(widget);
    setCustomDay();
    await advance(0);
    fireEvent.click(screen.getByText("Synthetic latency"));
    expect(lastNavigation()).toEqual({
      path: "/dashboard/dashboards/date-dashboard/widget/date-widget",
      query: { timePreset: "custom", ...customDay },
    });
  });

  it("starts a widget from the dashboard menu on the picked custom day", async () => {
    await openDashboard(widget);
    setCustomDay();
    await advance(0);
    fireEvent.click(screen.getByRole("button", { name: "Dashboard options" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Add Widget" }));
    expect(lastNavigation()).toEqual({
      path: "/dashboard/dashboards/date-dashboard/widget/new",
      query: { timePreset: "custom", ...customDay },
    });
  });

  it("does not query an intermediate preset when the pending selection returns to Default", async () => {
    await openDashboard();
    fireEvent.click(screen.getByText("30D", { exact: true }));
    await advance(100);
    fireEvent.click(screen.getByText("Default", { exact: true }));
    await advance(500);
    expect(requests).toHaveLength(1);
  });

  it("refreshes immediately without committing a pending preset early", async () => {
    await openDashboard();
    fireEvent.click(screen.getByText("30D", { exact: true }));
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await advance(0);
    expect(requests).toHaveLength(2);
    expect(requests[1]).toMatchObject({
      body: { time_range: { preset: "7D" } },
      refresh: "true",
    });
    await advance(500);
    expect(requests).toHaveLength(3);
    expect(requests[2].body.time_range).toEqual(
      toTimeRangePayload(resolveGlobalDateRange("30D", null)),
    );
  });

  it.each(["30 mins", "custom"])(
    "refreshes the applied %s window for SQL and metric widgets",
    async (preset) => {
      const savedRequests = [];
      const spans = [];
      const savedQuery = {
        project_id: "00000000-0000-4000-8000-000000000001",
        saved_query_id: "00000000-0000-4000-8000-000000000002",
      };
      server.use(
        http.post("*/tracer/sql-query/run-saved/", async ({ request }) => {
          const body = await request.json();
          savedRequests.push(body);
          const count = spans.filter(
            (start) => start >= body.start && start < body.end,
          ).length;
          const now = new Date().toISOString();
          return HttpResponse.json(
            {
              id: "00000000-0000-4000-8000-000000000003",
              project_id: body.project_id,
              sql: "SELECT count() AS n FROM spans",
              state: "succeeded",
              created_at: now,
              finished_at: now,
              expires_at: new Date(Date.now() + 60000).toISOString(),
              expired: false,
              error: "",
              result: {
                columns: [{ name: "n", type: "UInt64" }],
                rows: [[count]],
                elapsed_ms: 1,
              },
            },
            { status: 202 },
          );
        }),
      );
      await openDashboard(widget, {
        id: "sql-widget",
        name: "Span count",
        position: 1,
        query_config: { source: "sql", ...savedQuery },
      });
      expect(savedRequests).toEqual([savedQuery]);

      const custom = preset === "custom";
      vi.setSystemTime(new Date("2026-11-21T11:59:59.500Z"));
      if (custom) setCustomDay();
      else fireEvent.click(screen.getByText(preset, { exact: true }));
      await advance(500);
      await advance(10);
      expect(screen.getByRole("cell", { name: "0" })).toBeInTheDocument();

      spans.push("2026-11-21T12:05:00.000Z");
      vi.setSystemTime(new Date("2026-11-21T12:10:00Z"));
      fireEvent.click(screen.getByText("7D", { exact: true }));
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      await advance(10);
      const fixed = {
        start: customDay.custom_start,
        end: customDay.custom_end,
      };
      const initial = custom
        ? fixed
        : {
            start: "2026-11-21T11:30:00.000Z",
            end: "2026-11-21T12:00:00.000Z",
          };
      const refreshed = custom
        ? fixed
        : {
            start: "2026-11-21T11:40:00.000Z",
            end: "2026-11-21T12:10:00.000Z",
          };
      expect(savedRequests.slice(1)).toEqual([
        { ...savedQuery, ...initial },
        { ...savedQuery, ...refreshed },
      ]);
      expect(requests[2]).toMatchObject({
        refresh: "true",
        body: { time_range: toTimeRangePayload(refreshed) },
      });
      expect(
        screen.getByRole("cell", { name: custom ? "0" : "1" }),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
    },
  );

  it("cancels pending presets on unmount and reopens using the saved range", async () => {
    const view = await openDashboard();
    fireEvent.click(screen.getByText("30D", { exact: true }));
    await advance(100);
    expect(requests).toHaveLength(1);
    view.unmount();
    await advance(500);
    expect(requests).toHaveLength(1);
    window.history.replaceState({}, "", "/");
    const reopened = render(
      <QueryClientProvider client={client}>
        <DashboardDetailView />
      </QueryClientProvider>,
    );
    await advance(0);
    // Reopening within the 60s stale window reuses the cached saved range
    // without re-sending the query or applying the cancelled 30D preset.
    expect(requests).toHaveLength(1);
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent("42");
    expect(screen.getByText("Default").closest(".MuiChip-root")).toHaveClass(
      "MuiChip-filled",
    );
    reopened.unmount();
    await advance(DASHBOARD_QUERY_STALE_TIME_MS);
    render(
      <QueryClientProvider client={client}>
        <DashboardDetailView />
      </QueryClientProvider>,
    );
    await advance(0);
    expect(requests).toHaveLength(2);
    expect(requests[1].body.time_range).toEqual({ preset: "7D" });
  });
});
