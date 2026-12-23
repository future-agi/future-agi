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

// A row as the sessions API answers it (agentcc/serializers/session.py, with
// the stats of views/session.py _get_session_stats).
const session = (n, over = {}) => ({
  id: `row-${n}`,
  organization: "org-1",
  session_id: `conv-${String(n).padStart(3, "0")}`,
  name: `Chat ${n}`,
  status: "active",
  metadata: {},
  created_at: "2026-10-20T09:38:16.807Z",
  updated_at: "2026-10-20T09:38:16.807Z",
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
    session(12),
    session(11, {
      status: "closed",
      stats: {
        request_count: 4,
        priced_request_count: 1,
        unpriced_request_count: 3,
        total_tokens: 9,
        total_cost: "0.500000",
        avg_latency_ms: 12,
      },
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

describe("Sessions stacked cards below 640px (G-4)", () => {
  it("renders each session as a card, not the grid", async () => {
    renderPage();
    const list = await screen.findByRole("list", { name: /sessions/i });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
  });

  it("leads with the session, then status, created, requests and spend", async () => {
    renderPage();
    const list = await screen.findByRole("list", { name: /sessions/i });
    const [first, second] = within(list).getAllByRole("listitem");
    const card = within(first);
    expect(first.textContent.indexOf("Chat 12")).toBe(0);
    expect(card.getByText("Active")).toBeInTheDocument();
    expect(first).toHaveTextContent(/created/i);
    expect(first).toHaveTextContent(/3 requests/i);
    expect(first).toHaveTextContent("$0.00027");
    // One time only: the API sends no last request time.
    expect(first).not.toHaveTextContent(/last request/i);
    expect(first.querySelectorAll("time").length).toBe(1);
    expect(within(second).getByText("Closed")).toBeInTheDocument();
    // Three of its four requests had no price: the cost is a floor.
    expect(second).toHaveTextContent(/≥\s\$0\.50/);
  });

  it("opens the same detail as a row click", async () => {
    const user = userEvent.setup();
    renderPage();
    const list = await screen.findByRole("list", { name: /sessions/i });
    await user.click(within(list).getByText("Chat 12"));
    expect(screen.getByTestId("loc")).toHaveTextContent("session=row-12");
  });

  it("keeps the close action reachable on the card", async () => {
    const user = userEvent.setup();
    renderPage();
    const list = await screen.findByRole("list", { name: /sessions/i });
    await user.click(
      within(list).getByRole("button", {
        name: "Actions for session conv-012",
      }),
    );
    expect(
      await screen.findByRole("menuitem", { name: /close session/i }),
    ).toBeInTheDocument();
    // a session closed by a user has no action
    expect(
      within(list).queryByRole("button", {
        name: "Actions for session conv-011",
      }),
    ).toBeNull();
  });

  it("does not crash on a cold load and keeps the loading state", () => {
    listAnswer = () => new Promise(() => {});
    renderPage();
    expect(screen.getByRole("heading", { name: "Sessions" })).toBeVisible();
    expect(screen.queryByRole("list", { name: /sessions/i })).toBeNull();
  });

  it("keeps the empty state", async () => {
    listAnswer = () => Promise.resolve({ data: { count: 0, results: [] } });
    renderPage();
    expect(await screen.findByText("No sessions yet")).toBeInTheDocument();
  });

  it("keeps the error state", async () => {
    listAnswer = () => Promise.reject(new Error("boom"));
    renderPage();
    expect(
      await screen.findByText("Sessions could not be loaded"),
    ).toBeInTheDocument();
  });

  it("keeps the grid at 640px and wider", async () => {
    setNarrow(false);
    renderPage();
    expect(await screen.findByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: /sessions/i })).toBeNull();
  });
});
