import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import RunsSection from "../RunsSection";
import { runsApi } from "../testing/runsApi";

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const { mockGet, mockNavigate } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockNavigate: vi.fn(),
}));
vi.mock("react-router-dom", async (orig) => ({
  ...(await orig()),
  useNavigate: () => mockNavigate,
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
  agent_step: "plan",
  started_at: new Date(2026, 10, 24, 6, 41, 30).toISOString(),
  ...over,
});
const ROWS = [
  row({ id: "a" }),
  row({
    id: "b",
    agent_run_id: "run-2",
    agent_id: "triage-agent",
    is_error: true,
    status_code: 500,
  }),
];

function renderPage() {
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
          <MemoryRouter initialEntries={["/runs"]}>
            <Routes>
              <Route path="/runs" element={<RunsSection />} />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  mockGet.mockReset();
  mockNavigate.mockReset();
  setNarrow(true);
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Runs as stacked cards below 640px (g24c)", () => {
  it("renders a card per run, not the grid", async () => {
    mockGet.mockImplementation(runsApi(ROWS));
    renderPage();
    const list = await screen.findByRole("list", { name: /runs/i });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
  });

  it("leads with the run, then agent, requests and last call", async () => {
    mockGet.mockImplementation(runsApi(ROWS));
    renderPage();
    const list = await screen.findByRole("list", { name: /runs/i });
    const card = within(within(list).getAllByRole("listitem")[0]);
    expect(card.getByRole("link", { name: "Open run" })).toHaveAttribute(
      "href",
      expect.stringMatching(/\/runs\/run-[12]$/),
    );
    expect(card.queryByText(/run-[12]/)).toBeNull();
    expect(card.getByText(/agent/)).toBeInTheDocument();
    expect(card.getByText(/1 request/)).toBeInTheDocument();
    expect(card.getByText(/06:41 AM/)).toBeInTheDocument();
  });

  it("shows an error pill for a run with errors", async () => {
    mockGet.mockImplementation(runsApi(ROWS));
    renderPage();
    const list = await screen.findByRole("list", { name: /runs/i });
    expect(within(list).getByText(/1 error/)).toBeInTheDocument();
  });

  it("opens the run from the card's Open run link; the card is not a button", async () => {
    mockGet.mockImplementation(runsApi(ROWS));
    renderPage();
    const list = await screen.findByRole("list", { name: /runs/i });
    const [link] = within(list).getAllByRole("link", { name: "Open run" });
    expect(link.getAttribute("href")).toMatch(/^\/dashboard\/gateway\/runs\//);
    expect(link.closest('[role="button"]')).toBeNull();
  });

  it("cold load does not crash", () => {
    mockGet.mockReturnValue(new Promise(() => {}));
    renderPage();
    expect(screen.getByText("Runs")).toBeInTheDocument();
    expect(
      screen.queryByRole("list", { name: /runs/i }),
    ).not.toBeInTheDocument();
  });

  it("desktop keeps the grid", async () => {
    setNarrow(false);
    mockGet.mockImplementation(runsApi(ROWS));
    renderPage();
    await screen.findByTestId("ag-grid");
    expect(screen.queryByTestId("stacked-row-cards")).not.toBeInTheDocument();
  });
});
