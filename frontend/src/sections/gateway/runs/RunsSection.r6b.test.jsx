import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import RunsSection from "./RunsSection";
import RunDetailSection from "./RunDetailSection";
import { runsApi } from "./testing/runsApi";

vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));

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
vi.mock("./RunsLoggingNotice", () => ({ default: () => null }));
vi.mock("../logs/RequestDetailDrawer", () => ({ default: () => null }));
vi.mock("../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

const RUN_ID = "3f2a9c1d-7b4e-4a6f-9d2c-8e1f0a5b7c3d";
const PARENT_ID = "9d2c8e1f-0a5b-4c3d-8f2a-3f2a9c1d7b4e";
const ROOT_ID = "0a5b7c3d-9d2c-4e1f-8b4e-7b4e4a6f9d2c";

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
  agent_run_id: RUN_ID,
  agent_parent_run_id: PARENT_ID,
  agent_root_run_id: ROOT_ID,
  ...over,
});

const ROWS = [
  row({ id: "b", agent_step: "final", started_at: "2026-10-20T09:32:45.000Z" }),
  row({ id: "a", agent_step: "plan", started_at: "2026-10-20T09:32:44.000Z" }),
];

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
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  mockGet.mockReset();
  mockGet.mockImplementation(runsApi(ROWS));
});

// Raw ids (A6): a run id is never content; it sits behind Copy reference.
describe("Runs grid Run column", () => {
  it("shows an Open run link and a Copy run reference button, not the id", async () => {
    renderAt("/dashboard/gateway/runs");
    const grid = screen.getByTestId("ag-grid");
    const link = await within(grid).findByRole("link", { name: "Open run" });
    expect(link).toHaveAttribute("href", `/dashboard/gateway/runs/${RUN_ID}`);
    expect(link).not.toHaveAttribute("title");
    expect(
      within(grid).getByRole("button", { name: "Copy run reference" }),
    ).toBeInTheDocument();
    expect(grid.textContent).not.toContain(RUN_ID);
  });
});

describe("Run detail parent and root run", () => {
  it("links the parent and root run without printing their ids", async () => {
    renderAt(`/dashboard/gateway/runs/${RUN_ID}`);
    const parent = await screen.findByRole("link", { name: "Open parent run" });
    expect(parent).toHaveAttribute(
      "href",
      `/dashboard/gateway/runs/${PARENT_ID}`,
    );
    expect(screen.getByRole("link", { name: "Open root run" })).toHaveAttribute(
      "href",
      `/dashboard/gateway/runs/${ROOT_ID}`,
    );
    expect(
      screen.getByRole("button", { name: "Copy parent run reference" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy root run reference" }),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(PARENT_ID);
    expect(document.body.textContent).not.toContain(ROOT_ID);
  });
});

describe("Open a run by id", () => {
  it("has a 32px Open button, the same height as the run id field", async () => {
    renderAt("/dashboard/gateway/runs");
    const open = await screen.findByRole("button", { name: "Open" });
    expect(open).not.toHaveClass("MuiButton-sizeSmall");
    expect(open).toHaveClass("MuiButton-sizeMedium");
  });
});
