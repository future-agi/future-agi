import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, within } from "@testing-library/react";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import RunsSection from "./RunsSection";
import RunDetailSection from "./RunDetailSection";
import { CARD_QUERY } from "../components/useCardLayout";
import { grid } from "../logs/__tests__/fakeAgGrid";
import { minimumGridWidth } from "../logs/__tests__/gridFit";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: { gateway: { requestLogs: "/agentcc/request-logs/" } },
}));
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
  mockGet.mockResolvedValue({ data: { count: ROWS.length, results: ROWS } });
});

describe("Runs grid Agent column", () => {
  it("holds an agent name whole and the grid still fits at 1440 px", async () => {
    renderAt("/dashboard/gateway/runs");
    await within(screen.getByTestId("ag-grid")).findByRole("link", {
      name: "Open run",
    });
    const agent = grid.props.columnDefs.find((c) => c.colId === "agent");
    expect(agent.minWidth).toBeGreaterThanOrEqual(184);
    expect(minimumGridWidth(grid.props)).toBeLessThanOrEqual(1144 - 17);
  });
});

describe("Agent references on Runs", () => {
  const agentId = "a5ff75b3-f93d-4093-8897-66baf0048c39";

  afterEach(() => vi.unstubAllGlobals());

  it.each([
    ["the desktop list", false, false, undefined],
    ["the phone cards", true, false, undefined],
    ["desktop details", false, true, undefined],
    ["phone details", true, true, undefined],
    [
      "the desktop list with a reported name",
      false,
      false,
      "Checkout assistant",
    ],
    ["phone details with a reported name", true, true, "Checkout assistant"],
  ])(
    "shows a label and copies the exact reference on %s",
    async (_view, narrow, detail, name) => {
      vi.stubGlobal("matchMedia", (query) => ({
        matches: narrow && query === CARD_QUERY,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      }));
      const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText },
        configurable: true,
      });
      const results = ROWS.map((request) => ({
        ...request,
        agent_id: agentId,
        agent_name: name,
      }));
      mockGet.mockResolvedValue({ data: { count: results.length, results } });
      const { container } = renderAt(
        `/dashboard/gateway/runs${detail ? `/${RUN_ID}` : ""}`,
      );
      try {
        const region = detail
          ? // The agent leads the page description, by the title.
            (await screen.findByRole("group", { name: "Summary" })) &&
            screen.getByRole("heading", { level: 1 }).parentElement
          : narrow
            ? await screen.findByRole("list", { name: "Runs" })
            : await screen.findByTestId("ag-grid");
        if (!detail)
          await within(region).findByRole("link", { name: "Open run" });

        expect(container).not.toHaveTextContent(agentId);
        expect(
          container.querySelector(
            `[title*="${agentId}"], [aria-label*="${agentId}"]`,
          ),
        ).toBeNull();
        expect(
          within(region).getByText(name || "Unnamed agent"),
        ).toBeInTheDocument();
        fireEvent.click(
          within(region).getByRole("button", { name: "Copy agent reference" }),
        );
        expect(writeText).toHaveBeenCalledWith(agentId);
      } finally {
        if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
        else Reflect.deleteProperty(navigator, "clipboard");
      }
    },
  );
});
