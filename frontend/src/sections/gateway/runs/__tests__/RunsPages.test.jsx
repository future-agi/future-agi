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
import { NO_AGENT_IN_LOG } from "../../logs/explorerLabels";
import { RUNS_URL, runsPage, serveRequests } from "./runsApi";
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
vi.mock("src/utils/axios", async () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: (await import("./runsApi")).RUN_ENDPOINTS,
}));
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
// setup's matchMedia, which the time range control reads.
beforeEach(() => {
  mockGet.mockReset();
});

describe("Runs list", () => {
  it("lists the API's runs of a time range and says which range it read", async () => {
    mockGet.mockImplementation(serveRequests(ROWS, { page: { count: 1234 } }));
    renderAt("/dashboard/gateway/runs");
    expect(
      screen.getByRole("heading", { level: 1, name: "Runs" }),
    ).toBeInTheDocument();
    await screen.findAllByRole("link", { name: "Open run" });
    const [url, { params }] = mockGet.mock.calls[0];
    expect(url).toBe(RUNS_URL);
    expect(params).toEqual({
      start: expect.any(String),
      end: expect.any(String),
      limit: 50,
      page: 1,
    });
    expect(Date.parse(params.end) - Date.parse(params.start)).toBe(86400000);
    expect(
      screen.getByText(/2 of 1,234 runs with a request in the last 24 hours\./),
    ).toBeInTheDocument();
    const rows = within(screen.getByTestId("ag-grid"))
      .getAllByRole("row")
      .slice(1);
    expect(rows).toHaveLength(2);
    expect(
      within(rows[0]).getByRole("link", { name: "Open run" }),
    ).toHaveAttribute("href", "/dashboard/gateway/runs/run-2");
    expect(rows[0]).toHaveTextContent("support-agent");
    expect(rows[0]).toHaveTextContent("plan → final");
    expect(grid.props.getRowId({ data: { runId: "run-2" } })).toBe("run-2");
  });

  it("asks the API for another range, a search and the next page", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(serveRequests(ROWS, { page: { count: 120 } }));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    const asked = () => mockGet.mock.calls.at(-1)[1].params;

    expect(screen.getByText("Page 1 of 3")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Previous" })).toBeDisabled();
    const { end } = asked();
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Page 2 of 3")).toBeInTheDocument();
    // The same end, so no run moves between the pages.
    expect(asked()).toMatchObject({ page: 2, end });
    expect(screen.getByTestId("where")).toHaveTextContent("?page=2");

    await user.click(screen.getByRole("button", { name: "Last 7 days" }));
    expect(
      await screen.findByText(/runs with a request in the last 7 days\./),
    ).toBeInTheDocument();
    expect(asked().page).toBe(1);
    expect(Date.parse(asked().end) - Date.parse(asked().start)).toBe(
      7 * 86400000,
    );

    await user.type(
      screen.getByPlaceholderText(/^Search by run/),
      " checkout ",
    );
    await waitFor(() => expect(asked().q).toBe("checkout"));
    expect(asked().page).toBe(1);
    expect(mockGet.mock.calls.length).toBeLessThan(8);
  });

  it("opens on the range, search and page of its URL", async () => {
    mockGet.mockImplementation(serveRequests(ROWS, { page: { count: 120 } }));
    renderAt("/dashboard/gateway/runs?range=30d&search=plan&page=2");
    await screen.findAllByRole("link", { name: "Open run" });
    expect(mockGet).toHaveBeenCalledTimes(1);
    const { params } = mockGet.mock.calls[0][1];
    expect(params).toMatchObject({ q: "plan", page: 2 });
    expect(Date.parse(params.end) - Date.parse(params.start)).toBe(
      30 * 86400000,
    );
  });

  it("never shows one range's runs under another while it loads", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementationOnce(serveRequests(ROWS));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    mockGet.mockReturnValue(new Promise(() => {}));
    await user.click(screen.getByRole("button", { name: "Last 7 days" }));
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("link", { name: "Open run" })).toBeNull();
    expect(screen.queryByText(/runs with a request in/)).toBeNull();
  });

  it("says how many agent requests have no run id recorded", async () => {
    mockGet.mockResolvedValue({
      data: runsPage([], { unrecorded_request_count: 1200 }),
    });
    renderAt("/dashboard/gateway/runs");
    expect(
      await screen.findByText(
        /1,200 agent requests in this time range were stored before run ids were recorded/,
      ),
    ).toBeInTheDocument();
  });

  it("opens any run by its id, also one older than the window", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(serveRequests(ROWS));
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
    mockGet.mockImplementation(serveRequests([ROWS[2]]));
    renderAt("/dashboard/gateway/runs");
    expect(
      await screen.findByText("No agent runs in the last 24 hours"),
    ).toBeInTheDocument();
    // An agent on an API whose log keeps no run already sends the header: the
    // page names the requests it lists, and those it cannot.
    const hint = screen.getByText(/x-agentcc-run-id/);
    expect(hint).toHaveTextContent(
      /^Chat completion, embedding and rerank requests that send an x-agentcc-run-id header/,
    );
    expect(hint).toHaveTextContent(NO_AGENT_IN_LOG);
  });

  it("shows an error with Try again", async () => {
    const user = userEvent.setup();
    mockGet.mockRejectedValueOnce({ message: "Gateway API unreachable" });
    renderAt("/dashboard/gateway/runs");
    expect(
      await screen.findByText("Runs could not be loaded"),
    ).toBeInTheDocument();
    mockGet.mockImplementation(serveRequests(ROWS));
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(
      (await screen.findAllByRole("link", { name: "Open run" }))[0],
    ).toBeInTheDocument();
  });

  it("leads from a page past the last one to the first, with its range and search", async () => {
    const user = userEvent.setup();
    mockGet.mockRejectedValueOnce({ statusCode: 404, detail: "Invalid page." });
    renderAt("/dashboard/gateway/runs?range=7d&search=plan&page=3");
    expect(
      await screen.findByText("This time range now has fewer pages of runs."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    mockGet.mockImplementation(serveRequests(ROWS));
    await user.click(
      screen.getByRole("button", { name: "Open the first page" }),
    );
    await screen.findAllByRole("link", { name: "Open run" });
    expect(mockGet.mock.calls.at(-1)[1].params).toMatchObject({
      q: "plan",
      page: 1,
    });
    expect(screen.getByTestId("where").textContent).toBe(
      "/dashboard/gateway/runs?range=7d&search=plan",
    );
  });

  it("tries the same page again when it failed for another reason", async () => {
    const user = userEvent.setup();
    mockGet.mockRejectedValueOnce({ statusCode: 500, message: "Down" });
    renderAt("/dashboard/gateway/runs?page=2");
    expect(await screen.findByText("Down")).toBeInTheDocument();
    mockGet.mockImplementation(serveRequests(ROWS, { page: { count: 120 } }));
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Page 2 of 3")).toBeInTheDocument();
    expect(mockGet.mock.calls.at(-1)[1].params.page).toBe(2);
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
    mockGet.mockResolvedValue({ data: { count: 2, results: RUN } });
    renderAt("/dashboard/gateway/runs/run-1");
    expect(
      await screen.findByRole("heading", { level: 1, name: "Run details" }),
    ).toBeInTheDocument();
    const [url, { params }] = mockGet.mock.calls[0];
    expect(url).toBe("/agentcc/request-logs/");
    expect(params).toMatchObject({
      run_id: "run-1",
      limit: 500,
      ordering: "started_at",
    });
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
    mockGet.mockResolvedValue({ data: { count: 2, results: RUN } });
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
    mockGet.mockResolvedValue({ data: { count: 2, results: RUN } });
    renderAt("/dashboard/gateway/runs/run-1");
    expect(
      await screen.findByRole("heading", { name: "Steps" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Models" })).toBeInTheDocument();
    const summary = within(screen.getByRole("list", { name: "Summary" }));
    expect(summary.getByText("2")).toBeInTheDocument();
    expect(summary.getByText("support-agent")).toBeInTheDocument();
  });

  it("says so when no request carries the run id", async () => {
    mockGet.mockResolvedValue({ data: { count: 0, results: [] } });
    renderAt("/dashboard/gateway/runs/nope");
    expect(
      await screen.findByText("No requests carry this run id"),
    ).toBeInTheDocument();
    expect(screen.getByText(/^Check the id/)).toHaveTextContent(
      NO_AGENT_IN_LOG,
    );
  });

  it("never asks for several runs as one: an id with a comma names no run", async () => {
    mockGet.mockImplementation(serveRequests(RUN));
    renderAt("/dashboard/gateway/runs/run-1%2Crun-2");
    expect(
      await screen.findByText("No requests carry this run id"),
    ).toBeInTheDocument();
    expect(mockGet).not.toHaveBeenCalled();
  });

  it("puts the partial-run notice before the summary and labels loaded totals and observed time", async () => {
    mockGet.mockResolvedValue({ data: { count: 700, results: calls(500) } });
    renderAt("/dashboard/gateway/runs/run-1");
    const notice = await screen.findByText("Partial run: 500 of 700 calls");
    const summaryElement = screen.getByRole("list", { name: "Summary" });
    expect(
      notice.compareDocumentPosition(summaryElement) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Summary, timeline and breakdowns cover only the loaded calls. Open in Logs to investigate all calls.",
    );
    const summary = within(summaryElement);
    expect(summary.getByText("Loaded calls").closest("li")).toHaveTextContent(
      "500",
    );
    expect(
      summary.getByText("Errors in loaded calls").closest("li"),
    ).toHaveTextContent("1");
    expect(summary.getByText("Cost of loaded calls")).toBeInTheDocument();
    expect(
      summary.getByText("Observed duration").closest("li"),
    ).toHaveTextContent("8 m 19 s");
    expect(summary.getByText("Earliest loaded call")).toBeInTheDocument();
    ["Requests", "Errors", "Cost", "Duration", "Started"].forEach((label) => {
      expect(
        summary.queryByText(label, { exact: true }),
      ).not.toBeInTheDocument();
    });
    expect(
      screen.getByText("500 loaded calls · Observed duration: 8 m 19 s"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Offsets are relative to the earliest loaded call, not the full run's start.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Loaded requests that carried this run id."),
    ).toBeInTheDocument();
    expect(mockGet).toHaveBeenCalledTimes(1);
    expect(mockGet).toHaveBeenCalledWith("/agentcc/request-logs/", {
      params: { run_id: "run-1", page: 1, limit: 500, ordering: "started_at" },
    });
  });

  it.each([
    { count: 2, duration: "1.01 s" },
    { count: 500, duration: "8 m 19 s" },
  ])(
    "keeps normal labels when all $count calls are loaded",
    async ({ count, duration }) => {
      mockGet.mockResolvedValue({ data: { count, results: calls(count) } });
      renderAt("/dashboard/gateway/runs/run-1");
      const summary = within(
        await screen.findByRole("list", { name: "Summary" }),
      );
      ["Requests", "Errors", "Cost", "Duration", "Started"].forEach((label) => {
        expect(summary.getByText(label, { exact: true })).toBeInTheDocument();
      });
      expect(screen.queryByText(/Partial run:/)).not.toBeInTheDocument();
      expect(summary.queryByText("Observed duration")).not.toBeInTheDocument();
      expect(
        screen.queryByText(/Offsets are relative/),
      ).not.toBeInTheDocument();
      expect(
        screen.getByText(`${count} calls over ${duration}`),
      ).toBeInTheDocument();
      expect(
        screen.getByText("Every request that carried this run id."),
      ).toBeInTheDocument();
      expect(mockGet).toHaveBeenCalledTimes(1);
    },
  );

  it("opens Logs with the encoded run id without another request for partial-run labeling", async () => {
    const user = userEvent.setup();
    const runId = "run/old 7&branch=2?#";
    mockGet.mockResolvedValue({
      data: {
        count: 700,
        results: RUN.map((call) => ({ ...call, agent_run_id: runId })),
      },
    });
    renderAt(`/dashboard/gateway/runs/${encodeURIComponent(runId)}`);
    expect(
      await screen.findByText("Partial run: 2 of 700 calls"),
    ).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "Open in Logs" });
    const href =
      "/dashboard/gateway/logs?run_id=run%2Fold+7%26branch%3D2%3F%23";
    expect(link).toHaveAttribute("href", href);
    expect(mockGet).toHaveBeenCalledWith("/agentcc/request-logs/", {
      params: { run_id: runId, page: 1, limit: 500, ordering: "started_at" },
    });
    await user.click(link);
    expect(screen.getByTestId("where")).toHaveTextContent(href);
    expect(mockGet).toHaveBeenCalledTimes(1);
  });
});

describe("Runs grid widths", () => {
  const renderRuns = async (rows = ROWS) => {
    mockGet.mockImplementation(serveRequests(rows));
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
    mockGet.mockResolvedValue({
      data: {
        count: 2,
        results: ROWS.filter((r) => r.agent_run_id === "run-1"),
      },
    });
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
    mockGet.mockImplementation(serveRequests([...ALL_UNPRICED, ...MIXED]));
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

  it.each([2, 700])(
    "reads the run's Cost, breakdowns and each unpriced call honestly with total count %i",
    async (count) => {
      mockGet.mockResolvedValue({ data: { count, results: MIXED } });
      renderAt("/dashboard/gateway/runs/run-m");
      const summary = within(
        await screen.findByRole("list", { name: "Summary" }),
      );
      expect(
        summary.getByText(count > 2 ? "Cost of loaded calls" : "Cost"),
      ).toBeInTheDocument();
      const cost = summary.getByText(/^≥\s\$0\.0042$/);
      expect(cost.closest("[title]")).toHaveAttribute(
        "title",
        expect.stringContaining("1 of 2 requests had no price found"),
      );
      const timeline = within(
        screen.getByRole("list", { name: "Run timeline" }),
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
    },
  );

  it.each([2, 700])(
    "reads an em dash for a run whose calls all had no price with total count %i",
    async (count) => {
      mockGet.mockResolvedValue({ data: { count, results: ALL_UNPRICED } });
      renderAt("/dashboard/gateway/runs/run-u");
      const summary = within(
        await screen.findByRole("list", { name: "Summary" }),
      );
      expect(
        summary.getByText(count > 2 ? "Cost of loaded calls" : "Cost"),
      ).toBeInTheDocument();
      expect(summary.getByTitle("No price found")).toHaveTextContent("—");
      expect(summary.queryByText("$0.00")).toBeNull();
    },
  );

  it("opens a run by id with a 32 px field and an Open button", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation(serveRequests(ROWS));
    renderAt("/dashboard/gateway/runs");
    await screen.findAllByRole("link", { name: "Open run" });
    const field = screen.getByLabelText("Open a run by id");
    expect(field.closest(".MuiOutlinedInput-root")).toBeInTheDocument();
    expect(
      getComputedStyle(field.closest(".MuiOutlinedInput-root")).height,
    ).toBe("32px");
    await user.type(field, "run-9");
    await user.click(screen.getByRole("button", { name: "Open" }));
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/gateway/runs/run-9",
    );
  });
});
