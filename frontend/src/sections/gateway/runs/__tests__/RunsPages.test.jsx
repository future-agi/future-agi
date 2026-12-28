import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import RunsSection from "../RunsSection";
import RunDetailSection from "../RunDetailSection";
import { runsApi } from "../testing/runsApi";
import { grid, mountedGrids } from "../../logs/__tests__/fakeAgGrid";
import {
  CELL_PADDING_PX,
  CELL_TEXT_PX,
  GRID_WIDTH_1440,
  SCROLLBAR_PX,
  columnOf,
  cutHeaders,
  flexWidths,
  gridBudget1440,
  headerNeeds,
  minimumGridWidth,
  minimumWidth,
} from "../../logs/__tests__/gridFit";

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const { mockGet, drawer } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  drawer: { props: null },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    gateway: {
      requestLogs: "/agentcc/request-logs/",
      agentRuns: "/agentcc/agent-runs/",
      agentRunSummary: "/agentcc/agent-runs/summary/",
    },
  },
}));
vi.mock("../RunsLoggingNotice", () => ({ default: () => null }));
vi.mock("../../logs/RequestDetailDrawer", () => ({
  default: (props) => {
    drawer.props = props;
    return props.open ? <div role="dialog">drawer {props.logId}</div> : null;
  },
}));

const row = (over) => ({
  request_id: `req-${over.id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  is_error: false,
  latency_ms: 10,
  cost: "0.000042",
  total_tokens: 14,
  agent_id: "support-agent",
  ...over,
});

const ROWS = [
  row({
    id: "a5",
    agent_run_id: "run-2",
    agent_step: "final",
    started_at: "2026-10-20T09:32:45.000Z",
  }),
  row({
    id: "a4",
    agent_run_id: "run-2",
    agent_step: "plan",
    started_at: "2026-10-20T09:32:44.000Z",
    status_code: 502,
    is_error: true,
  }),
  row({ id: "x1", agent_run_id: null, started_at: "2026-10-20T09:32:43.500Z" }),
  row({
    id: "a2",
    agent_run_id: "run-1",
    agent_step: "final",
    started_at: "2026-10-20T09:32:42.000Z",
    agent_parent_run_id: "root-run",
  }),
  row({
    id: "a1",
    agent_run_id: "run-1",
    agent_step: "plan",
    started_at: "2026-10-20T09:32:41.000Z",
    agent_parent_run_id: "root-run",
  }),
];

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.pathname + location.search}</div>;
}

function renderAt(url) {
  return render(
    <HelmetProvider>
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter initialEntries={[url]}>
            <Routes>
              <Route path="/dashboard/gateway/runs" element={<RunsSection />} />
              <Route
                path="/dashboard/gateway/runs/:runId"
                element={<RunDetailSection />}
              />
              <Route path="*" element={null} />
            </Routes>
            <Where />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

// Only this file's own mock: restoring them all would also drop the test
// setup's matchMedia, which the page reads for its layout.
beforeEach(() => {
  mockGet.mockReset();
});

describe("Runs list", () => {
  it("asks the server for the last 7 days, newest run first", async () => {
    mockGet.mockImplementation(runsApi(ROWS));
    renderAt("/dashboard/gateway/runs");
    expect(
      screen.getByRole("heading", { level: 1, name: "Runs" }),
    ).toBeInTheDocument();
    await screen.findAllByRole("link", { name: "Open run" });
    expect(mockGet).toHaveBeenCalledTimes(1);
    const [url, { params }] = mockGet.mock.calls[0];
    expect(url).toBe("/agentcc/agent-runs/");
    expect(params).toEqual({
      page: 1,
      limit: 50,
      ordering: "-last_request_at",
      days: 7,
    });
    expect(screen.getByText(/^2 runs in the last 7 days\./)).toHaveTextContent(
      "Counts cover the requests in this period; open a run for all of its requests.",
    );
    const rows = within(screen.getByTestId("ag-grid"))
      .getAllByRole("row")
      .slice(1);
    expect(rows).toHaveLength(2);
    expect(
      within(rows[0]).getByRole("link", { name: "Open run" }),
    ).toHaveAttribute("href", "/dashboard/gateway/runs/run-2");
    expect(rows[0]).toHaveTextContent("support-agent");
    expect(rows[0]).toHaveTextContent("plan · final");
    expect(grid.props.getRowId({ data: { runId: "run-2" } })).toBe("run-2");
  });

  it("opens any run by its id, also one older than the period", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(ROWS));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    await user.type(
      screen.getByLabelText("Open a run by id"),
      "run/old 7{Enter}",
    );
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/gateway/runs/run%2Fold%207",
    );
  });

  it("explains how runs appear when there are none", async () => {
    mockGet.mockImplementation(runsApi([ROWS[2]]));
    renderAt("/dashboard/gateway/runs");
    expect(
      await screen.findByText("No agent runs in the last 7 days"),
    ).toBeInTheDocument();
    expect(screen.getByText(/x-agentcc-run-id/)).toHaveTextContent(
      "Requests stored before run ids were recorded belong to no run.",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Show all stored runs" }),
    );
    expect(
      await screen.findByText("No agent runs in all stored requests"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent("?range=all");
    expect(
      screen.queryByRole("button", { name: "Show all stored runs" }),
    ).toBeNull();
  });

  it("lists the runs of all stored requests, however old", async () => {
    mockGet.mockImplementation(runsApi(ROWS));
    renderAt("/dashboard/gateway/runs?range=all");
    expect(
      await screen.findByText("2 runs in all stored requests."),
    ).toBeInTheDocument();
    const { params } = mockGet.mock.calls[0][1];
    expect(params).not.toHaveProperty("days");
    expect(new Date(params.started_after).getUTCFullYear()).toBe(2000);
  });

  it("shows no count of the old period while a new one loads", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(ROWS));
    renderAt("/dashboard/gateway/runs");
    await screen.findByText(/^2 runs in the last 7 days/);
    let answer;
    mockGet.mockImplementation(
      (...call) =>
        new Promise((resolve) => {
          answer = () => resolve(runsApi(ROWS.slice(3))(...call));
        }),
    );
    await user.click(screen.getByRole("button", { name: "90 days" }));
    await waitFor(() => expect(grid.props.loading).toBe(true));
    expect(screen.queryByText(/runs? in the last/)).toBeNull();
    answer();
    expect(
      await screen.findByText(/^1 run in the last 90 days/),
    ).toBeInTheDocument();
    expect(grid.props.loading).toBe(false);
  });

  const manyRuns = Array.from({ length: 120 }, (_, i) =>
    row({
      id: `m-${i}`,
      agent_run_id: `run-${i}`,
      agent_id: `agent-${i}`,
      started_at: new Date(Date.UTC(2026, 9, 20, 9) - i * 60000).toISOString(),
    }),
  );
  const lastParams = () => mockGet.mock.calls.at(-1)[1].params;
  const agents = () =>
    within(screen.getByTestId("ag-grid"))
      .getAllByRole("row")
      .slice(1)
      .map((r) => r.textContent.match(/agent-\d+/)[0]);

  it("pages through every run and keeps the page in the address", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(manyRuns));
    renderAt("/dashboard/gateway/runs?page=2");
    await screen.findByText(/^120 runs in/);
    expect(agents()).toHaveLength(50);
    expect(agents()[0]).toBe("agent-50");
    await user.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(agents()[0]).toBe("agent-100"));
    expect(agents()).toHaveLength(20);
    expect(screen.getByTestId("where")).toHaveTextContent("?page=3");
  });

  it("shows a run on its page also when it makes a request in between", async () => {
    const user = userEvent.setup();
    const runs = [...manyRuns];
    mockGet.mockImplementation((...call) => runsApi(runs)(...call));
    renderAt("/dashboard/gateway/runs");
    await screen.findByText(/^120 runs in the last 7 days\./);
    const seen = agents();
    // Two runs of later pages go on working while page 1 is read.
    const worked = (agent) =>
      row({
        id: `again-${agent}`,
        agent_run_id: `run-${agent}`,
        agent_id: `agent-${agent}`,
        started_at: new Date(Date.UTC(2026, 9, 20, 10)).toISOString(),
        stored_at: new Date(Date.now() + 60000).toISOString(),
      });
    runs.push(worked(55), worked(110));
    for (const first of ["agent-50", "agent-100"]) {
      await user.click(screen.getByRole("button", { name: /next page/i }));
      await waitFor(() => expect(agents()[0]).toBe(first));
      seen.push(...agents());
    }
    expect(seen).toHaveLength(120);
    expect(new Set(seen).size).toBe(120);
    const [one, two, three] = mockGet.mock.calls.map(([, call]) => call.params);
    expect(one).not.toHaveProperty("as_of");
    expect(two.as_of).toEqual(expect.any(String));
    expect(three.as_of).toBe(two.as_of);
    expect(screen.getByTestId("where")).toHaveTextContent(
      `?page=3&as_of=${encodeURIComponent(two.as_of)}`,
    );
    expect(screen.getByText(/runs in the last 7 days, as of/)).toBeVisible();

    // Page 1 is always the list as it is now.
    await user.click(screen.getByRole("button", { name: /previous page/i }));
    await user.click(screen.getByRole("button", { name: /previous page/i }));
    await waitFor(() => expect(agents()[0]).toBe("agent-0"));
    expect(screen.getByTestId("where")).toHaveTextContent(
      /^\/dashboard\/gateway\/runs$/,
    );
  });

  it("reads a page as of now when its address has no readable time", async () => {
    mockGet.mockImplementation(runsApi(manyRuns));
    renderAt("/dashboard/gateway/runs?page=2&as_of=yesterday");
    await screen.findByText(/^120 runs in the last 7 days\./);
    expect(lastParams()).not.toHaveProperty("as_of");
  });

  it("goes to the last page when the address names one past the end", async () => {
    mockGet.mockImplementation(runsApi(manyRuns));
    renderAt("/dashboard/gateway/runs?page=9");
    await waitFor(() =>
      expect(screen.getByTestId("where")).toHaveTextContent("?page=3"),
    );
    await waitFor(() => expect(agents()[0]).toBe("agent-100"));
  });

  it("searches on the server, from the first page, after a pause in typing", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(manyRuns));
    renderAt("/dashboard/gateway/runs?page=2");
    await screen.findByText(/^120 runs in/);
    await user.type(
      screen.getByLabelText("Search by run, agent, step or model"),
      "agent-7",
    );
    await waitFor(() =>
      expect(lastParams()).toMatchObject({ search: "agent-7", page: 1 }),
    );
    expect(
      mockGet.mock.calls.filter(([, { params }]) => params.search),
    ).toHaveLength(1);
    expect(await screen.findByText(/^120 matching runs in/)).toBeVisible();
    expect(screen.getByTestId("where")).toHaveTextContent("?search=agent-7");
  });

  it("sorts on the server and keeps its order in the grid", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(manyRuns));
    renderAt("/dashboard/gateway/runs?page=2");
    await screen.findByText(/^120 runs in/);
    expect(columnOf(grid.props, "last").sort).toBe("desc");
    await user.click(screen.getByRole("button", { name: "Sort by Cost" }));
    await waitFor(() =>
      expect(lastParams()).toMatchObject({ ordering: "-total_cost", page: 1 }),
    );
    expect(columnOf(grid.props, "cost").sort).toBe("desc");
    expect(columnOf(grid.props, "last").sort).toBeUndefined();
    expect(grid.props.defaultColDef.comparator(1, 2)).toBe(0);
  });

  it("shows an error with Try again", async () => {
    const user = userEvent.setup();
    mockGet.mockRejectedValueOnce({ message: "Gateway API unreachable" });
    renderAt("/dashboard/gateway/runs");
    expect(
      await screen.findByText("Runs could not be loaded"),
    ).toBeInTheDocument();
    mockGet.mockImplementation(runsApi(ROWS));
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(
      (await screen.findAllByRole("link", { name: "Open run" }))[0],
    ).toBeInTheDocument();
  });

  it("keeps its period and search when it goes to the last page", async () => {
    mockGet.mockImplementation(runsApi(manyRuns));
    renderAt("/dashboard/gateway/runs?range=30d&search=agent&page=9");
    await waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(
        "/dashboard/gateway/runs?range=30d&search=agent&page=3",
      ),
    );
    await waitFor(() =>
      expect(lastParams()).toMatchObject({
        days: 30,
        search: "agent",
        page: 3,
      }),
    );
  });

  it("tries the same page again when it failed", async () => {
    const user = userEvent.setup();
    mockGet.mockRejectedValueOnce({ statusCode: 500, message: "Down" });
    renderAt("/dashboard/gateway/runs?page=2");
    expect(await screen.findByText("Down")).toBeInTheDocument();
    mockGet.mockImplementation(runsApi(manyRuns));
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByText(/^120 runs in/);
    expect(agents()[0]).toBe("agent-50");
    expect(lastParams().page).toBe(2);
  });

  it("asks the server for another period, from its first page", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(manyRuns));
    renderAt("/dashboard/gateway/runs?page=2");
    await screen.findByText(/^120 runs in the last 7 days/);
    await user.click(screen.getByRole("button", { name: "30 days" }));
    expect(
      await screen.findByText(/^120 runs in the last 30 days/),
    ).toBeInTheDocument();
    expect(lastParams()).toMatchObject({ days: 30, page: 1 });
    expect(lastParams()).not.toHaveProperty("as_of");
    expect(screen.getByTestId("where").textContent).toBe(
      "/dashboard/gateway/runs?range=30d",
    );
  });

  it("opens on the period, search and page of its address", async () => {
    mockGet.mockImplementation(runsApi(manyRuns));
    renderAt("/dashboard/gateway/runs?range=30d&search=plan&page=2");
    await screen.findAllByRole("link", { name: "Open run" });
    expect(mockGet).toHaveBeenCalledTimes(1);
    expect(lastParams()).toMatchObject({ days: 30, search: "plan", page: 2 });
  });

  it("never shows one period's runs under another while it loads", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementationOnce(runsApi(ROWS));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    mockGet.mockReturnValue(new Promise(() => {}));
    await user.click(screen.getByRole("button", { name: "30 days" }));
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("link", { name: "Open run" })).toBeNull();
    expect(screen.queryByText(/runs in the last/)).toBeNull();
  });

  it("refreshes to the list as it is now, from its first page", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(manyRuns));
    renderAt("/dashboard/gateway/runs");
    await screen.findByText(/^120 runs in/);
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));
    expect(lastParams()).toMatchObject({ page: 1 });

    await user.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(agents()[0]).toBe("agent-50"));
    expect(lastParams()).toHaveProperty("as_of");
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(4));
    expect(lastParams()).toMatchObject({ page: 1 });
    expect(lastParams()).not.toHaveProperty("as_of");
    expect(screen.getByTestId("where").textContent).toBe(
      "/dashboard/gateway/runs",
    );
  });
});

describe("Run detail", () => {
  const RUN = ROWS.filter((r) => r.agent_run_id === "run-1");
  const calls = (count) =>
    Array.from({ length: count }, (_, i) =>
      row({
        id: `call-${i}`,
        agent_run_id: "run-1",
        agent_id: null,
        started_at: new Date(
          Date.UTC(2026, 9, 20, 9, 32, 41) + i * 1000,
        ).toISOString(),
        is_error: i === count - 1,
        status_code: i === count - 1 ? 502 : 200,
      }),
    );

  it("reads every request of the run through the run_id filter", async () => {
    mockGet.mockImplementation(runsApi(RUN));
    renderAt("/dashboard/gateway/runs/run-1");
    expect(
      await screen.findByRole("heading", { level: 1, name: "Run details" }),
    ).toBeInTheDocument();
    await screen.findByRole("list", { name: "Run timeline" });
    expect(mockGet.mock.calls).toEqual([
      ["/agentcc/agent-runs/summary/", { params: { run_id: "run-1" } }],
      [
        "/agentcc/request-logs/",
        {
          params: {
            run_id: "run-1",
            page: 1,
            limit: 200,
            ordering: "started_at",
          },
        },
      ],
    ]);
    expect(screen.getByRole("link", { name: /Runs/ })).toHaveAttribute(
      "href",
      "/dashboard/gateway/runs",
    );
    expect(screen.getByRole("link", { name: "Open in Logs" })).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?run_id=run-1",
    );
    expect(
      await screen.findByRole("link", { name: "Open parent run" }),
    ).toHaveAttribute("href", "/dashboard/gateway/runs/root-run");
  });

  it("shows the run's calls on one axis and opens a call's request", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(RUN));
    renderAt("/dashboard/gateway/runs/run-1");
    const timeline = within(
      await screen.findByRole("list", { name: "Run timeline" }),
    );
    const calls = timeline.getAllByRole("listitem");
    expect(calls).toHaveLength(2);
    expect(calls[0]).toHaveTextContent("plan");
    expect(calls[1]).toHaveTextContent("+1.00 s");
    await user.click(within(calls[1]).getByRole("button"));
    expect(screen.getByRole("dialog")).toHaveTextContent("drawer a2");
  });

  it("breaks the run down by step and by model", async () => {
    mockGet.mockImplementation(runsApi(RUN));
    renderAt("/dashboard/gateway/runs/run-1");
    expect(
      await screen.findByRole("heading", { name: "Steps" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Models" })).toBeInTheDocument();
    const summary = within(screen.getByRole("group", { name: "Summary" }));
    expect(summary.getByText("2")).toBeInTheDocument();
    expect(summary.getByText("support-agent")).toBeInTheDocument();
  });

  it("says so when no request carries the run id", async () => {
    mockGet.mockImplementation(runsApi([]));
    renderAt("/dashboard/gateway/runs/nope");
    expect(
      await screen.findByText("No requests carry this run id"),
    ).toBeInTheDocument();
    expect(screen.getByText(/^Check the id/)).toHaveTextContent(
      "requests stored before run ids were recorded belong to no run.",
    );
  });

  it("never asks for several runs as one: an id with a comma names no run", async () => {
    mockGet.mockImplementation(runsApi(RUN));
    renderAt("/dashboard/gateway/runs/run-1%2Crun-2");
    expect(
      await screen.findByText("No requests carry this run id"),
    ).toBeInTheDocument();
    // The summary takes the id whole; without a run no requests are read.
    expect(mockGet.mock.calls).toEqual([
      ["/agentcc/agent-runs/summary/", { params: { run_id: "run-1,run-2" } }],
    ]);
  });

  it("adds up every call of a long run and pages its timeline", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(calls(450)));
    renderAt("/dashboard/gateway/runs/run-1");
    const summary = within(
      await screen.findByRole("group", { name: "Summary" }),
    );
    expect(summary.getByText("Requests").parentElement).toHaveTextContent(
      "450",
    );
    // The only failed call is the last one, on the last page.
    expect(summary.getByText("Errors").parentElement).toHaveTextContent("1");
    expect(summary.getByText("Duration").parentElement).toHaveTextContent(
      "7 m 29 s",
    );
    expect(
      screen.getByText("Every request that carried this run id."),
    ).toBeInTheDocument();
    const [steps] = mountedGrids();
    expect(steps.rowData[0]).toMatchObject({ requests: 450, errors: 1 });

    const timeline = () =>
      within(screen.getByRole("list", { name: "Run timeline" })).getAllByRole(
        "listitem",
      );
    await screen.findByRole("list", { name: "Run timeline" });
    expect(timeline()).toHaveLength(200);
    await user.click(screen.getByRole("button", { name: /next page/i }));
    // Offsets stay on the run's own axis.
    await waitFor(() => expect(timeline()[0]).toHaveTextContent("+3 m 20 s"));
    await user.click(screen.getByRole("button", { name: /next page/i }));
    await waitFor(() => expect(timeline()).toHaveLength(50));
    expect(timeline()[49]).toHaveTextContent("502");
  });

  it("keeps the run's totals when its requests cannot be loaded", async () => {
    const api = runsApi(RUN);
    mockGet.mockImplementation((url, config) =>
      url === "/agentcc/request-logs/"
        ? Promise.reject(new Error("Logs unreachable"))
        : api(url, config),
    );
    renderAt("/dashboard/gateway/runs/run-1");
    expect(
      await screen.findByText("The run's requests could not be loaded"),
    ).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Summary" })).toBeInTheDocument();
  });

  it("says so when the run cannot be loaded", async () => {
    mockGet.mockRejectedValue({ message: "Gateway API unreachable" });
    renderAt("/dashboard/gateway/runs/run-1");
    expect(
      await screen.findByText("This run could not be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No requests carry this run id")).toBeNull();
  });

  it("opens Logs with the encoded run id", async () => {
    const user = userEvent.setup();
    const runId = "run/old 7&branch=2?#";
    mockGet.mockImplementation(
      runsApi(RUN.map((call) => ({ ...call, agent_run_id: runId }))),
    );
    renderAt(`/dashboard/gateway/runs/${encodeURIComponent(runId)}`);
    await screen.findByRole("group", { name: "Summary" });
    const link = screen.getByRole("link", { name: "Open in Logs" });
    const href =
      "/dashboard/gateway/logs?run_id=run%2Fold+7%26branch%3D2%3F%23";
    expect(link).toHaveAttribute("href", href);
    await user.click(link);
    expect(screen.getByTestId("where")).toHaveTextContent(href);
  });
});

describe("Runs grid widths", () => {
  const renderRuns = async (rows = ROWS) => {
    mockGet.mockImplementation(runsApi(rows));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    return grid.props;
  };
  // A run id as an SDK makes one, and its short steps.
  const UUID_RUN = "3f2a9c1d-7b4e-4a6f-9d2c-8e1f0a5b7c3d";
  const runRows = (runId) => [
    row({
      id: "u2",
      agent_run_id: runId,
      agent_step: "final",
      started_at: "2026-11-12T09:32:45.000Z",
    }),
    row({
      id: "u1",
      agent_run_id: runId,
      agent_step: "plan",
      started_at: "2026-11-12T09:32:44.000Z",
    }),
  ];

  it("keeps Last call's time whole in its widest form: a set width that does not flex", async () => {
    const last = columnOf(await renderRuns(), "last");
    expect(last.flex).toBeFalsy();
    expect(minimumWidth(last)).toBeGreaterThanOrEqual(
      CELL_TEXT_PX["Nov 30, 2025, 11:59 PM"] + CELL_PADDING_PX,
    );
  });

  it("gives Run one set width whatever the run id, and Steps the rest", async () => {
    const props = await renderRuns(runRows(UUID_RUN));
    expect(minimumGridWidth(props)).toBeLessThanOrEqual(gridBudget1440());
    const widths = flexWidths(props, GRID_WIDTH_1440.page - SCROLLBAR_PX);
    expect(widths.steps).toBeGreaterThanOrEqual(
      headerNeeds(columnOf(props, "steps")),
    );
    const runWidth = minimumWidth(columnOf(props, "run"));
    expect(minimumWidth(columnOf(await renderRuns(), "run"))).toBe(runWidth);
  });

  it("never scrolls sideways at 1440 px for a run id of any length", async () => {
    const longId = `run-${"x".repeat(96)}`;
    const props = await renderRuns(runRows(longId));
    expect(minimumGridWidth(props)).toBeLessThanOrEqual(gridBudget1440());
  });

  it("cuts off no header at its minimum width, the hidden ones included", async () => {
    expect(cutHeaders(await renderRuns())).toEqual([]);
  });

  it("fits at 1440 px without scrolling sideways, and Steps takes the spare room", async () => {
    const props = await renderRuns();
    expect(minimumGridWidth(props)).toBeLessThanOrEqual(gridBudget1440());
    const widths = flexWidths(props, GRID_WIDTH_1440.page - SCROLLBAR_PX);
    expect(widths.steps).toBeGreaterThanOrEqual(
      CELL_TEXT_PX["demo steps, widest"] + CELL_PADDING_PX,
    );
  });

  it("keeps Tokens and Models one choice away: hidden by default, in the grid's column chooser", async () => {
    const props = await renderRuns();
    expect(columnOf(props, "tokens")).toMatchObject({ hide: true });
    expect(columnOf(props, "models")).toMatchObject({ hide: true });
    expect(screen.getByTestId("ag-grid")).not.toHaveTextContent("Models");
  });

  it("shows the run links in the grid's own type like the other cells, not monospace", async () => {
    await renderRuns();
    const [link] = within(screen.getByTestId("ag-grid")).getAllByRole("link", {
      name: "Open run",
    });
    expect(link).toHaveClass("MuiTypography-inherit");
    expect(getComputedStyle(link).fontFamily).not.toMatch(/monospace/);
  });

  it("cuts off no header in the run's step and model grids", async () => {
    mockGet.mockImplementation(
      runsApi(ROWS.filter((r) => r.agent_run_id === "run-1")),
    );
    renderAt("/dashboard/gateway/runs/run-1");
    await screen.findByRole("heading", { name: "Steps" });
    const grids = mountedGrids();
    expect(grids).toHaveLength(2);
    grids.forEach((props) => expect(cutHeaders(props)).toEqual([]));
  });
});

// A run whose calls had no price never reads
// as free. totals() counts the unpriced calls; the run's Cost, the Runs
// grid's Cost, the Step and Model breakdowns read a floor or an em dash as
// Logs and Analytics do, and an unpriced call's line reads "No price found".
describe("Runs and run detail over unpriced calls", () => {
  const unpriced = (over) =>
    row({ ...over, cost: "0", cost_source: "unpriced", model: "o1-mini" });
  const MIXED = [
    row({
      id: "m1",
      agent_run_id: "run-m",
      agent_step: "plan",
      started_at: "2026-10-20T09:32:41.000Z",
      cost: "0.0042",
    }),
    unpriced({
      id: "m2",
      agent_run_id: "run-m",
      agent_step: "final",
      started_at: "2026-10-20T09:32:42.000Z",
    }),
  ];
  const ALL_UNPRICED = [
    unpriced({
      id: "u1",
      agent_run_id: "run-u",
      agent_step: "plan",
      started_at: "2026-10-20T09:32:43.000Z",
    }),
    unpriced({
      id: "u2",
      agent_run_id: "run-u",
      agent_step: "final",
      started_at: "2026-10-20T09:32:44.000Z",
    }),
  ];

  const costCell = (rowEl) => {
    const headers = within(screen.getByTestId("ag-grid"))
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    return within(rowEl).getAllByRole("cell")[headers.indexOf("Cost")];
  };

  it("reads a floor for a run with some unpriced calls and an em dash for one with none priced", async () => {
    mockGet.mockImplementation(runsApi([...ALL_UNPRICED, ...MIXED]));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    const rows = within(screen.getByTestId("ag-grid"))
      .getAllByRole("row")
      .slice(1);
    const byRun = (id) =>
      rows.find(
        (r) =>
          within(r).queryByRole("link", { name: "Open run" })?.pathname ===
          `/dashboard/gateway/runs/${id}`,
      );
    const mixed = costCell(byRun("run-m"));
    expect(mixed).toHaveTextContent(/^≥\s\$0\.0042$/);
    expect(mixed.querySelector("[title]")).toHaveAttribute(
      "title",
      expect.stringContaining("1 of 2 requests had no price found"),
    );
    const none = costCell(byRun("run-u"));
    expect(none).toHaveTextContent("—");
    expect(none).not.toHaveTextContent("$0.00");
    // An unknown cost sorts as missing, not as 0.
    const cost = grid.props.columnDefs.find((c) => c.colId === "cost");
    expect(
      cost.valueGetter({
        data: { cost: 0, unpriced: 2, requests: 2 },
      }),
    ).toBeNull();
  });

  it("reads the run's Cost, breakdowns and each unpriced call honestly", async () => {
    mockGet.mockImplementation(runsApi(MIXED));
    renderAt("/dashboard/gateway/runs/run-m");
    const summary = within(
      await screen.findByRole("group", { name: "Summary" }),
    );
    expect(summary.getByText("Cost")).toBeInTheDocument();
    const cost = summary.getByText(/^≥\s\$0\.0042$/);
    expect(cost.closest("[title]")).toHaveAttribute(
      "title",
      expect.stringContaining("1 of 2 requests had no price found"),
    );
    const timeline = within(
      await screen.findByRole("list", { name: "Run timeline" }),
    );
    const calls = timeline.getAllByRole("listitem");
    expect(calls[1]).not.toHaveTextContent("$0.00");
    expect(within(calls[1]).getByTitle("No price found")).toHaveTextContent(
      "—",
    );
    // The Step and Model breakdowns: the unpriced step reads an em dash.
    const grids = mountedGrids().filter((props) =>
      props.columnDefs.some((c) => c.headerName === "Cost"),
    );
    const stepGrid = grids.find((props) =>
      props.columnDefs.some((c) => c.headerName === "Step"),
    );
    const costCol = stepGrid.columnDefs.find((c) => c.headerName === "Cost");
    const finalStep = stepGrid.rowData.find((r) => r.key === "final");
    expect(
      costCol.valueFormatter({ data: finalStep, value: finalStep.cost }),
    ).toBe("—");
    expect(costCol.valueGetter({ data: finalStep })).toBeNull();
  });

  it("reads an em dash titled Cost not known yet for a call that waits for its cost", async () => {
    const metadata = { cost_source: "unpriced", cost_pending: true };
    mockGet.mockImplementation(runsApi([MIXED[0], { ...MIXED[1], metadata }]));
    renderAt("/dashboard/gateway/runs/run-m");
    const timeline = within(
      await screen.findByRole("list", { name: "Run timeline" }),
    );
    expect(timeline.getByTitle("Cost not known yet")).toHaveTextContent("—");
    expect(timeline.queryByTitle("No price found")).toBeNull();
  });

  it("reads an em dash for a run whose calls all had no price", async () => {
    mockGet.mockImplementation(runsApi(ALL_UNPRICED));
    renderAt("/dashboard/gateway/runs/run-u");
    const summary = within(
      await screen.findByRole("group", { name: "Summary" }),
    );
    expect(summary.getByText("Cost")).toBeInTheDocument();
    expect(summary.getByTitle("No price found")).toHaveTextContent("—");
    expect(summary.queryByText("$0.00")).toBeNull();
  });

  it("opens a run by id with a labelled field and an Open button", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(runsApi(ROWS));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    const field = screen.getByLabelText("Open a run by id");
    expect(field.closest(".MuiOutlinedInput-root")).toBeInTheDocument();
    expect(screen.getByText("Run id", { selector: "label" })).toBeVisible();
    await user.type(field, "run-9");
    await user.click(screen.getByRole("button", { name: "Open" }));
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/gateway/runs/run-9",
    );
  });
});
