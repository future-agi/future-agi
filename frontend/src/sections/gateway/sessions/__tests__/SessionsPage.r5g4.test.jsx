import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import SessionExplorerSection from "../SessionExplorerSection";
import { EVENT_TIME_CELL_STYLE } from "../../utils/eventTime";
import { grid } from "../../logs/__tests__/fakeAgGrid";

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ wsLevel: null }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: (...a) => mockGet(...a), post: vi.fn(), delete: vi.fn() },
  endpoints: {
    gateway: {
      sessions: {
        list: "/agentcc/sessions/",
        detail: (id) => `/agentcc/sessions/${id}/`,
        requests: (id) => `/agentcc/sessions/${id}/requests/`,
        close: (id) => `/agentcc/sessions/${id}/close/`,
        delete: (id) => `/agentcc/sessions/${id}/`,
      },
    },
  },
}));

const session = (n, over = {}) => ({
  id: `row-${n}`,
  session_id: `conv-${String(n).padStart(3, "0")}`,
  name: `Chat ${n}`,
  status: "active",
  metadata: {},
  created_at: "2026-10-20T09:38:16.807Z",
  first_request_at: "2026-10-20T09:38:16.807Z",
  last_request_at: "2026-10-20T09:41:05.120Z",
  closed_reason: "",
  idle_timeout_seconds: 1800,
  stats: {
    request_count: 3,
    total_tokens: 54,
    total_cost: 0.00027,
    avg_latency_ms: 1385,
  },
  ...over,
});
const LIST = {
  count: 2,
  results: [
    session(12),
    session(11, {
      status: "closed",
      closed_reason: "closed",
      stats: { request_count: 1, total_tokens: 9, total_cost: 0.5 },
    }),
  ],
};

let listAnswer;
function answer(url) {
  if (url === "/agentcc/sessions/") return listAnswer();
  if (url.endsWith("/requests/"))
    return Promise.resolve({ data: { result: [] } });
  return Promise.resolve({ data: { result: LIST.results[0] } });
}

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

function Probe() {
  const location = useLocation();
  return <output data-testid="loc">{location.search}</output>;
}
function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter initialEntries={["/dashboard/gateway/sessions"]}>
            <Probe />
            <SessionExplorerSection />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  mockGet.mockReset();
  mockGet.mockImplementation(answer);
  listAnswer = () => Promise.resolve({ data: LIST });
  setNarrow(true);
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Sessions words and layout (r5 g4)", () => {
  it("lets the Started and Last request cells wrap instead of clipping", async () => {
    setNarrow(false);
    renderPage();
    await within(await screen.findByTestId("ag-grid")).findByText("Chat 12");
    for (const id of ["created", "lastRequest"]) {
      const col = grid.props.columnDefs.find((c) => c.colId === id);
      expect(col.cellStyle).toEqual(EVENT_TIME_CELL_STYLE);
      expect(col.cellStyle.whiteSpace).toBe("normal");
    }
  });

  it("asks to close a session with an X and one consequence line", async () => {
    setNarrow(false);
    const user = userEvent.setup();
    renderPage();
    const table = await screen.findByTestId("ag-grid");
    await within(table).findByText("Chat 12");
    await user.click(
      within(table).getAllByRole("button", { name: /actions/i })[0],
    );
    await user.click(
      await screen.findByRole("menuitem", { name: /Close session/ }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("button", { name: "Close" }),
    ).toBeInTheDocument();
    expect(dialog).toHaveTextContent(
      "This is permanent. The session stays closed even if new requests use its id.",
    );
    expect(dialog).not.toHaveTextContent("Those requests are still logged");
  });

  it("offers Try again, not Retry, when the list fails", async () => {
    setNarrow(false);
    listAnswer = () => Promise.reject({ message: "down" });
    renderPage();
    expect(
      await screen.findByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });
});
