import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import SessionExplorerSection from "./SessionExplorerSection";
import { grid } from "../logs/__tests__/fakeAgGrid";
import { cutHeaders, minimumGridWidth } from "../logs/__tests__/gridFit";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ wsLevel: null }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args), post: vi.fn() },
  endpoints: {
    gateway: {
      sessions: {
        list: "/agentcc/sessions/",
        detail: (id) => `/agentcc/sessions/${id}/`,
        requests: (id) => `/agentcc/sessions/${id}/requests/`,
        close: (id) => `/agentcc/sessions/${id}/close/`,
      },
    },
  },
}));

const NAMED_ID = "onboarding-assistant-b91c04";
// A row as the sessions API answers it (agentcc/serializers/session.py, with
// the stats of views/session.py _get_session_stats).
const session = (id, over = {}) => ({
  id: `row-${id}`,
  organization: "org-1",
  session_id: id,
  name: id,
  status: "active",
  metadata: {},
  created_at: "2026-11-24T03:50:12.000Z",
  updated_at: "2026-11-24T03:50:12.000Z",
  stats: {
    request_count: 3,
    priced_request_count: 3,
    unpriced_request_count: 0,
    total_tokens: 54,
    total_cost: "0.000270",
    avg_latency_ms: 1385,
  },
  ...over,
});
const LIST = {
  count: 2,
  results: [
    session(NAMED_ID, { name: "Refund flow test" }),
    session("support-chat-7f3a21", { status: "closed" }),
  ],
};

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
          <MemoryRouter initialEntries={["/dashboard/gateway/sessions"]}>
            <SessionExplorerSection />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  mockGet.mockReset();
  mockGet.mockImplementation((url) =>
    url === "/agentcc/sessions/"
      ? Promise.resolve({ data: LIST })
      : Promise.resolve({ data: { result: [] } }),
  );
});

// The 1440 px page leaves the grid 1,144 px; less a 17 px scrollbar.
const PANE_1440 = 1144 - 17;

describe("Sessions grid at 1440 px", () => {
  it("fits whole with a named session, so Created is never clipped", async () => {
    renderPage();
    await within(await screen.findByTestId("ag-grid")).findByText(
      "Refund flow test",
    );
    expect(minimumGridWidth(grid.props)).toBeLessThanOrEqual(PANE_1440);
    expect(cutHeaders(grid.props)).toEqual([]);
  });

  it("pins no column over the others", async () => {
    renderPage();
    await within(await screen.findByTestId("ag-grid")).findByText(
      "Refund flow test",
    );
    expect(grid.props.columnDefs.filter((c) => c.pinned)).toEqual([]);
  });

  it("shows a named session by its name with its id behind Copy session reference", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    const name = await table.findByText("Refund flow test");
    const row = name.closest("tr");
    expect(row).not.toHaveTextContent(NAMED_ID);
    await user.click(
      within(row).getByRole("button", { name: "Copy session reference" }),
    );
    expect(writeText).toHaveBeenCalledWith(NAMED_ID);
  });
});
