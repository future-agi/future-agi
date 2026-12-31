import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, waitFor, within } from "@testing-library/react";
import { enqueueSnackbar } from "notistack";
import userEvent from "@testing-library/user-event";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import SessionExplorerSection from "./SessionExplorerSection";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));

const { mockGet, mockPost } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
}));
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
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
  },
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
const UNNAMED_ID = "support-chat-7f3a21";
const BLANK_ID = "checkout-bot-55e0d9";
const IDLE_ID = "idle-chat-0a1b2c";
const CLOSED_ID = "closed-chat-3d4e5f";
// A row as the sessions API answers it (agentcc/serializers/session.py, with
// the activity and stats that views/session.py _enrich_session_row adds).
const session = (id, over = {}) => ({
  id: `row-${id}`,
  organization: "org-1",
  session_id: id,
  name: id,
  status: "active",
  closed_reason: "",
  idle_timeout_seconds: 1800,
  metadata: {},
  created_at: "2026-11-24T03:50:12.000Z",
  updated_at: "2026-11-24T03:50:12.000Z",
  first_request_at: "2026-11-24T03:50:12.000Z",
  last_request_at: "2026-11-24T03:55:12.000Z",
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
// An auto-created session carries its id as its name; another has no name.
const ROWS = [
  session(NAMED_ID, { name: "Refund flow test" }),
  session(UNNAMED_ID),
  session(BLANK_ID, { name: "" }),
  session(IDLE_ID, {
    name: "Idle chat",
    status: "closed",
    closed_reason: "idle",
  }),
  session(CLOSED_ID, {
    name: "Closed chat",
    status: "closed",
    closed_reason: "closed",
  }),
];
const byRowId = Object.fromEntries(ROWS.map((s) => [s.id, s]));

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

function renderPage(entry = "/dashboard/gateway/sessions") {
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
          <MemoryRouter initialEntries={[entry]}>
            <SessionExplorerSection />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

// userEvent.setup() puts its own clipboard on navigator, so the spy goes on
// after it.
let writeText;
function setupUser() {
  const user = userEvent.setup();
  writeText = vi.fn().mockResolvedValue();
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
  return user;
}

beforeEach(() => {
  setNarrow(false);
  vi.mocked(enqueueSnackbar).mockClear();
  mockPost.mockReset();
  mockPost.mockResolvedValue({ data: { result: { status: "closed" } } });
  mockGet.mockReset();
  mockGet.mockImplementation((url) => {
    if (url === "/agentcc/sessions/") {
      return Promise.resolve({ data: { count: ROWS.length, results: ROWS } });
    }
    const detail = url.match(/^\/agentcc\/sessions\/([^/]+)\/$/);
    if (detail)
      return Promise.resolve({ data: { result: byRowId[detail[1]] } });
    return Promise.resolve({ data: { result: [] } });
  });
});
afterEach(() => {
  window.matchMedia = original;
});

const shown = (el) => el.textContent;

describe("Sessions grid: an unnamed session", () => {
  it("reads Unnamed session, with its id only behind Copy session reference", async () => {
    const user = setupUser();
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await table.findByText("Refund flow test");
    const unnamed = table.getAllByText("Unnamed session");
    expect(unnamed).toHaveLength(2);
    const grid = screen.getByTestId("ag-grid");
    expect(shown(grid)).not.toContain(UNNAMED_ID);
    expect(shown(grid)).not.toContain(BLANK_ID);
    expect(shown(grid)).not.toContain(NAMED_ID);

    // Its short reference says the whole id on hover, the button in its label.
    const row = unnamed[0].closest("tr");
    expect(within(row).getByText("support-…7f3a21")).toHaveAttribute(
      "title",
      UNNAMED_ID,
    );
    await user.click(
      within(row).getByRole("button", {
        name: `Copy session reference ${UNNAMED_ID}`,
      }),
    );
    expect(writeText).toHaveBeenCalledWith(UNNAMED_ID);
  });

  // Ingestion names a session by its id and stores a batch at one time, so
  // these two rows differ in nothing but their id.
  it("tells unnamed sessions apart by the ends of their id", async () => {
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    const rows = (await table.findAllByText("Unnamed session")).map((el) =>
      within(el.closest("tr")),
    );
    expect(rows[0].getByText("support-…7f3a21")).toBeInTheDocument();
    expect(rows[1].getByText("checkout…55e0d9")).toBeInTheDocument();
    const named = table.getByText("Refund flow test").closest("tr");
    expect(shown(named)).not.toContain("…");
  });

  it("keeps a named session by its name", async () => {
    const user = setupUser();
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    const row = (await table.findByText("Refund flow test")).closest("tr");
    expect(row).not.toHaveTextContent(NAMED_ID);
    await user.click(
      within(row).getByRole("button", { name: "Copy session reference" }),
    );
    expect(writeText).toHaveBeenCalledWith(NAMED_ID);
  });
});

describe("Sessions cards at 390 px: an unnamed session", () => {
  it("leads with Unnamed session, with its id only behind Copy session reference", async () => {
    setNarrow(true);
    const user = setupUser();
    renderPage();
    const list = await screen.findByRole("list", { name: "Sessions" });
    const [named, unnamed, blank] = within(list).getAllByRole("listitem");
    expect(shown(named).indexOf("Refund flow test")).toBe(0);
    expect(shown(unnamed).indexOf("Unnamed session")).toBe(0);
    expect(shown(blank).indexOf("Unnamed session")).toBe(0);
    expect(within(unnamed).getByText("support-…7f3a21")).toHaveAttribute(
      "title",
      UNNAMED_ID,
    );
    expect(within(blank).getByText("checkout…55e0d9")).toBeInTheDocument();
    expect(shown(named)).not.toContain("…");
    expect(shown(list)).not.toContain(UNNAMED_ID);
    expect(shown(list)).not.toContain(BLANK_ID);
    expect(shown(list)).not.toContain(NAMED_ID);

    await user.click(
      within(unnamed).getByRole("button", {
        name: `Copy session reference ${UNNAMED_ID}`,
      }),
    );
    expect(writeText).toHaveBeenCalledWith(UNNAMED_ID);
    await user.click(
      within(named).getByRole("button", { name: "Copy session reference" }),
    );
    expect(writeText).toHaveBeenLastCalledWith(NAMED_ID);
  });

  it("copies without opening the session", async () => {
    setNarrow(true);
    const user = setupUser();
    renderPage();
    const list = await screen.findByRole("list", { name: "Sessions" });
    const [, unnamed] = within(list).getAllByRole("listitem");
    await user.click(
      within(unnamed).getByRole("button", { name: /^Copy session reference/ }),
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});

describe("Session drawer: an unnamed session", () => {
  it("is titled Unnamed session, with its id only behind Copy session reference", async () => {
    const user = setupUser();
    renderPage(`/dashboard/gateway/sessions?session=row-${UNNAMED_ID}`);
    const drawer = within(await screen.findByRole("dialog"));
    expect(
      await drawer.findByRole("heading", { name: "Unnamed session" }),
    ).toBeInTheDocument();
    expect(shown(screen.getByRole("dialog"))).not.toContain(UNNAMED_ID);
    await user.click(
      drawer.getByRole("button", { name: "Copy session reference" }),
    );
    expect(writeText).toHaveBeenCalledWith(UNNAMED_ID);
  });

  it("keeps a named session's title, with its id behind Copy session reference", async () => {
    const user = setupUser();
    renderPage(`/dashboard/gateway/sessions?session=row-${NAMED_ID}`);
    const drawer = within(await screen.findByRole("dialog"));
    expect(
      await drawer.findByRole("heading", { name: "Refund flow test" }),
    ).toBeInTheDocument();
    expect(shown(screen.getByRole("dialog"))).not.toContain(NAMED_ID);
    await user.click(
      drawer.getByRole("button", { name: "Copy session reference" }),
    );
    expect(writeText).toHaveBeenCalledWith(NAMED_ID);
  });
});

// Closing names the session by its name, never its id (A6), and asks
// "<Verb> <thing>?" (D4).
describe("Close session: named by its name, not its id", () => {
  async function openClose(user, id) {
    await user.click(
      await screen.findByRole("button", { name: `Actions for session ${id}` }),
    );
    await user.click(await screen.findByRole("menuitem", { name: /^Close/ }));
    return screen.findByRole("dialog");
  }

  it("asks to close a named session by its name and says it closed", async () => {
    const user = setupUser();
    renderPage();
    const dialog = await openClose(user, NAMED_ID);
    expect(
      within(dialog).getByRole("heading", {
        name: 'Close session "Refund flow test"?',
      }),
    ).toBeInTheDocument();
    expect(shown(dialog)).not.toContain(NAMED_ID);
    expect(within(dialog).queryByText(/Started/)).toBeNull();
    await user.click(
      within(dialog).getByRole("button", { name: "Close session" }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Session "Refund flow test" closed',
        { variant: "success" },
      ),
    );
  });

  it("asks to close an unnamed session without its id", async () => {
    const user = setupUser();
    renderPage();
    const dialog = await openClose(user, UNNAMED_ID);
    expect(
      within(dialog).getByRole("heading", {
        name: "Close this unnamed session?",
      }),
    ).toBeInTheDocument();
    // It says which one, as the row does.
    expect(
      within(dialog).getByText(
        /^support-…7f3a21 · Started Nov 2[34], .* · 3 requests$/,
      ),
    ).toBeInTheDocument();
    expect(shown(dialog)).not.toContain(UNNAMED_ID);
    await user.click(
      within(dialog).getByRole("button", {
        name: `Copy session reference ${UNNAMED_ID}`,
      }),
    );
    expect(writeText).toHaveBeenCalledWith(UNNAMED_ID);
    await user.click(
      within(dialog).getByRole("button", { name: "Close session" }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Session closed", {
        variant: "success",
      }),
    );
  });

  it("asks to close an idle session for good by its name", async () => {
    const user = setupUser();
    renderPage();
    const dialog = await openClose(user, IDLE_ID);
    expect(
      within(dialog).getByRole("heading", {
        name: 'Close session "Idle chat" for good?',
      }),
    ).toBeInTheDocument();
    expect(shown(dialog)).not.toContain(IDLE_ID);
  });

  it("offers no close on a session a user closed", async () => {
    const user = setupUser();
    renderPage();
    await user.click(
      await screen.findByRole("button", {
        name: `Actions for session ${CLOSED_ID}`,
      }),
    );
    expect(
      await screen.findByRole("menuitem", { name: /^Close/ }),
    ).toHaveAttribute("aria-disabled", "true");
  });

  it("says an unnamed session could not be closed, without its id", async () => {
    mockPost.mockRejectedValue(new Error(""));
    const user = setupUser();
    renderPage();
    const dialog = await openClose(user, BLANK_ID);
    await user.click(
      within(dialog).getByRole("button", { name: "Close session" }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "The session could not be closed. Try again.",
        { variant: "error" },
      ),
    );
    for (const [message] of vi.mocked(enqueueSnackbar).mock.calls) {
      expect(message).not.toContain(BLANK_ID);
    }
  });
});
