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
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import { palette } from "src/theme/palette";
import DashboardDetailView from "../DashboardDetailView";

vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => ({ canUpdate: true, isReadOnly: false }),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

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
    time_range: { preset: "30D" },
  },
  chart_config: { chart_type: "metric" },
};

function LocationProbe({ onLocation }) {
  const location = useLocation();
  onLocation(location);
  return null;
}

function MockWidgetEditor() {
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <div>
      <div data-testid="editor-search">{location.search}</div>
      <button type="button" onClick={() => navigate(-1)}>
        Browser Back
      </button>
    </div>
  );
}

beforeAll(() => loadOpenApiContract());
beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterAll(() => server.close());

beforeEach(() => {
  requests = [];
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
  client.setQueryData(["dashboards", "detail", "date-dashboard"], {
    data: {
      result: {
        id: "date-dashboard",
        name: "Date URL sync",
        widgets: [widget],
      },
    },
  });
  server.use(
    http.post("*/tracer/dashboard/query/", async ({ request }) => {
      const body = await request.json();
      requests.push(body);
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
                  data: [
                    {
                      timestamp:
                        body.time_range.custom_end ?? "2026-11-01T00:00:00Z",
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
});

function renderWithRouter(initialEntry) {
  let latestLocation = null;
  const view = render(
    <ThemeProvider theme={testTheme}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[initialEntry]}>
          <LocationProbe
            onLocation={(loc) => {
              latestLocation = loc;
            }}
          />
          <Routes>
            <Route
              path="/dashboard/dashboards/:dashboardId"
              element={<DashboardDetailView />}
            />
            <Route
              path="/dashboard/dashboards/:dashboardId/widget/:widgetId"
              element={<MockWidgetEditor />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { view, getLocation: () => latestLocation };
}

describe("DashboardDetailView date filter URL sync", () => {
  it("syncs preset to URL so navigating to editor and pressing Back keeps 7D", async () => {
    const { getLocation } = renderWithRouter(
      "/dashboard/dashboards/date-dashboard",
    );

    await waitFor(() =>
      expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent("42"),
    );

    fireEvent.click(screen.getByText("7D", { exact: true }));
    expect(getLocation().search).toBe("?timePreset=7D");
    expect(screen.getByText("7D").closest(".MuiChip-root")).toHaveClass(
      "MuiChip-filled",
    );

    // Open widget editor (pushes a new history entry carrying ?timePreset=7D).
    fireEvent.click(screen.getByText("Synthetic latency"));
    await waitFor(() =>
      expect(screen.getByTestId("editor-search")).toHaveTextContent(
        "?timePreset=7D",
      ),
    );

    // Browser Back remounts DashboardDetailView on the replaced history entry.
    fireEvent.click(screen.getByRole("button", { name: "Browser Back" }));
    await waitFor(() =>
      expect(screen.getByText("7D").closest(".MuiChip-root")).toHaveClass(
        "MuiChip-filled",
      ),
    );
    expect(getLocation().search).toBe("?timePreset=7D");
  });

  it("clears stale timePreset from URL when switching back to Default and preserves other params", async () => {
    const { getLocation } = renderWithRouter(
      "/dashboard/dashboards/date-dashboard?foo=bar&timePreset=7D",
    );

    await waitFor(() =>
      expect(screen.getByText("7D").closest(".MuiChip-root")).toHaveClass(
        "MuiChip-filled",
      ),
    );

    fireEvent.click(screen.getByText("Default", { exact: true }));
    expect(getLocation().search).toBe("?foo=bar");
    expect(screen.getByText("Default").closest(".MuiChip-root")).toHaveClass(
      "MuiChip-filled",
    );
  });

  it("writes custom_start and custom_end to the URL when applying a custom date range", async () => {
    const { getLocation } = renderWithRouter(
      "/dashboard/dashboards/date-dashboard",
    );

    await waitFor(() =>
      expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent("42"),
    );

    fireEvent.click(screen.getByText("Custom", { exact: true }));
    for (const label of ["Start Date", "End Date"]) {
      fireEvent.change(screen.getByLabelText(label), {
        target: { value: "2026-11-01" },
      });
    }
    fireEvent.click(screen.getByRole("button", { name: "Done" }));

    const params = new URLSearchParams(getLocation().search);
    expect(params.get("timePreset")).toBe("custom");
    expect(params.get("custom_start")).toBe(
      new Date(2026, 10, 1).toISOString(),
    );
    expect(params.get("custom_end")).toBe(new Date(2026, 10, 2).toISOString());
  });
});
