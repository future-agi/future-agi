import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import { grid } from "../../logs/__tests__/fakeAgGrid";
import RunDetailSection from "../RunDetailSection";
import RunCards from "../RunCards";
import { runsApi } from "../testing/runsApi";

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }));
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
vi.mock("../../logs/RequestDetailDrawer", () => ({ default: () => null }));
vi.mock("../../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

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
  agent_run_id: "run-1",
  started_at: new Date(2026, 10, 24, 6, 41, 30).toISOString(),
  ...over,
});
const ROWS = [
  row({ id: "a", agent_step: "plan" }),
  row({ id: "b", agent_step: "final", model: "gpt-4o" }),
];

function renderDetail() {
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
          <MemoryRouter initialEntries={["/runs/run-1"]}>
            <Routes>
              <Route path="/runs/:runId" element={<RunDetailSection />} />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  mockGet.mockReset();
  setNarrow(true);
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Run reference in the detail header", () => {
  it.each([
    ["phone", true],
    ["desktop", false],
  ])("uses a readable heading and a copy action on %s", async (_, narrow) => {
    setNarrow(narrow);
    mockGet.mockImplementation(runsApi(ROWS));
    renderDetail();
    await screen.findByRole("list", { name: "Run timeline" });
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      /^Run details$/,
    );
    expect(
      screen.getByRole("button", { name: "Copy run reference" }),
    ).toBeInTheDocument();
  });

  it("names the missing run state and offers a way back", async () => {
    mockGet.mockImplementation(runsApi([]));
    renderDetail();
    expect(
      await screen.findByRole("button", { name: "All runs" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      /^Run not found$/,
    );
  });
});

describe("Run detail on a phone (g24d)", () => {
  it("Steps and Models are cards with every column, not grids", async () => {
    mockGet.mockImplementation(runsApi(ROWS));
    renderDetail();
    const steps = await screen.findByRole("list", { name: "Steps" });
    const step = within(within(steps).getAllByRole("listitem")[0]);
    expect(step.getByText(/plan|final/)).toBeInTheDocument();
    expect(step.getByText(/Requests/)).toBeInTheDocument();
    expect(step.getByText(/Errors/)).toBeInTheDocument();
    expect(step.getByText(/Time in calls/)).toBeInTheDocument();
    expect(step.getByText(/Tokens/)).toBeInTheDocument();
    expect(step.getByText(/Cost/)).toBeInTheDocument();
    const models = screen.getByRole("list", { name: "Models" });
    expect(within(models).getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
  });

  it("keeps the grids on a desktop", async () => {
    setNarrow(false);
    mockGet.mockImplementation(runsApi(ROWS));
    renderDetail();
    await screen.findByRole("heading", { name: "Steps" }).catch(() => null);
    expect((await screen.findAllByTestId("ag-grid")).length).toBe(2);
  });

  // At 1680 px the page is 1460 px wide: two tables of 720 px each cut off
  // their Cost column.
  it("puts Steps and Models side by side only where both show every column", async () => {
    setNarrow(false);
    mockGet.mockImplementation(runsApi(ROWS));
    renderDetail();
    const heading = await screen.findByRole("heading", { name: "Steps" });
    const layout = heading.parentElement.parentElement;
    expect(
      within(layout).getByRole("heading", { name: "Models" }),
    ).toBeInTheDocument();
    const needed = grid.props.columnDefs.reduce(
      (sum, { minWidth }) => sum + minWidth,
      0,
    );
    expect(needed).toBeGreaterThan(720);
    expect(getComputedStyle(layout).gridTemplateColumns).toBe(
      `repeat(auto-fit, minmax(min(100%, ${needed}px), 1fr))`,
    );
  });

  it("run cards read the duration the way the table does", () => {
    render(
      <ThemeProvider
        theme={createTheme({ palette: palette("light"), typography })}
      >
        <MemoryRouter>
          <RunCards
            onOpen={() => {}}
            rows={[
              {
                runId: "r1",
                agentId: "a",
                requests: 2,
                errors: 0,
                cost: 0.12000000000000001,
                durationMs: 173580300,
                lastAt: Date.now(),
              },
            ]}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const text = screen.getByRole("list", { name: "Runs" }).textContent;
    expect(text).toMatch(/48 h 13 m/);
    expect(text).not.toMatch(/173580\.30 s/);
  });
});
