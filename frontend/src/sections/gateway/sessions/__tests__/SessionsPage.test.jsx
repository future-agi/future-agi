import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import SessionExplorerSection from "../SessionExplorerSection";
import { sessionStatus } from "../sessionStatus";
import { WORKSPACE_WRITE_ONLY } from "../../constants/gatewayAdmin";
import { formatEventTime as formatLogTime } from "../../utils/eventTime";
import { grid } from "../../logs/__tests__/fakeAgGrid";
import {
  cutHeaders,
  gridBudget1440,
  minimumGridWidth,
} from "../../logs/__tests__/gridFit";

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const { mockGet, mockPost, snack } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  snack: vi.fn(),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => snack(...args),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
// Closing a session writes to the workspace: an org Owner or Admin writes to
// every workspace, anyone else where their role is Member or above
// (User.can_write_to_workspace). Levels: Viewer 1, Member 3, Admin 8, Owner 15.
// Every test reads as an Owner unless it sets the levels itself.
const access = vi.hoisted(() => ({ orgLevel: 15, wsLevel: null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: access.orgLevel }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ wsLevel: access.wsLevel }),
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    delete: vi.fn(),
  },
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

// A session's stats as the API answers them: agentcc/views/session.py
// _get_session_stats (a cost is a decimal string, or null when no request had
// a price).
const statsOf = (over = {}) => ({
  request_count: 3,
  priced_request_count: 3,
  unpriced_request_count: 0,
  total_tokens: 54,
  total_cost: "0.000270",
  avg_latency_ms: 1385.0,
  ...over,
});
// A row: the fields of agentcc/serializers/session.py, plus its stats.
const session = (n, over = {}) => ({
  id: `row-${n}`,
  organization: "org-1",
  session_id: `conv-${String(n).padStart(3, "0")}`,
  name: `Chat ${n}`,
  status: "active",
  metadata: {},
  created_at: "2026-10-20T09:38:16.807Z",
  updated_at: "2026-10-20T09:40:16.807Z",
  stats: statsOf(),
  ...over,
});

const LIST = {
  count: 52,
  results: [
    session(12),
    session(11, {
      status: "closed",
      stats: statsOf({
        request_count: 1,
        priced_request_count: 1,
        total_tokens: 9,
        total_cost: "0.000000",
        avg_latency_ms: 4,
      }),
    }),
  ],
};
const REQUESTS = [
  {
    id: "log-1",
    request_id: "01M5CA",
    model: "gpt-4o",
    provider: "flaky-upstream",
    latency_ms: 1385,
    started_at: "2026-10-20T09:38:12.452Z",
    total_tokens: 54,
    cost: "0.000270",
    status_code: 200,
    is_error: false,
  },
  {
    id: "log-2",
    request_id: "01M5CB",
    model: "gpt-4o",
    provider: "flaky-upstream",
    latency_ms: 12,
    started_at: "2026-10-20T09:38:14.000Z",
    total_tokens: 0,
    cost: "0",
    status_code: 502,
    is_error: true,
  },
];

function answer(url) {
  if (url === "/agentcc/sessions/") return Promise.resolve({ data: LIST });
  if (url === "/agentcc/sessions/row-12/")
    return Promise.resolve({ data: { result: LIST.results[0] } });
  if (url === "/agentcc/sessions/row-12/requests/")
    return Promise.resolve({ data: { result: REQUESTS } });
  return Promise.reject(new Error(`unexpected ${url}`));
}

let navigate;
function RouteProbe() {
  const location = useLocation();
  navigate = useNavigate();
  return (
    <output data-testid="session-location">
      {location.pathname}
      {location.search}
    </output>
  );
}

function renderPage(entry = "/dashboard/gateway/sessions") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter initialEntries={[entry]}>
            <RouteProbe />
            <SessionExplorerSection />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
  return { ...view, client };
}

const listCalls = () =>
  mockGet.mock.calls
    .filter(([u]) => u === "/agentcc/sessions/")
    .map(([, cfg]) => cfg?.params || {});

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
  snack.mockReset();
  mockGet.mockImplementation(answer);
  access.orgLevel = 15;
  access.wsLevel = null;
});

describe("Sessions page", () => {
  it("lists every session with its numbers, not only the API's first 10", async () => {
    renderPage();
    expect(
      screen.getByRole("heading", { level: 1, name: "Sessions" }),
    ).toBeInTheDocument();
    const table = within(await screen.findByTestId("ag-grid"));
    await table.findByText("Chat 12");
    expect(listCalls()[0]).toMatchObject({ limit: 100, page: 1 });
    const rows = table.getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("Active");
    expect(rows[0]).toHaveTextContent("3");
    // Tokens starts hidden (one choice away in Choose Columns) so the grid
    // fits at 1440 px.
    expect(grid.props.columnDefs.find((c) => c.colId === "tokens").hide).toBe(
      true,
    );
    expect(rows[0]).toHaveTextContent("$0.00027");
    expect(rows[0]).toHaveTextContent("1.39 s");
    expect(rows[1]).toHaveTextContent("Closed");
    expect(screen.getByText("2 of 52 sessions")).toBeInTheDocument();
  });

  it("filters by status and search on the server", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("Chat 12");
    await user.click(screen.getByRole("button", { name: "Closed" }));
    await waitFor(() =>
      expect(listCalls().at(-1)).toMatchObject({ status: "closed" }),
    );
    await user.type(
      screen.getByRole("textbox", { name: /Search sessions/ }),
      "conv-01",
    );
    await waitFor(() =>
      expect(listCalls().at(-1)).toMatchObject({
        status: "closed",
        search: "conv-01",
      }),
    );
  });

  it("closes an active session from its row menu and says so", async () => {
    const user = userEvent.setup();
    mockPost.mockResolvedValue({ data: { result: { status: "closed" } } });
    renderPage();
    await screen.findByText("Chat 12");
    await user.click(
      screen.getByRole("button", { name: "Actions for session conv-012" }),
    );
    const item = await screen.findByRole("menuitem", {
      name: /Close session/,
    });
    // What closing does, said where it is done: a session a user closes
    // stays closed.
    expect(item).toHaveTextContent(
      "It stays closed when a request with this session id arrives. Those requests are still logged under it.",
    );
    await user.click(item);
    // It asks first, naming the session; Cancel closes nothing.
    let dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent('Close session "Chat 12"?');
    expect(dialog).toHaveTextContent(/permanent/);
    expect(mockPost).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(mockPost).not.toHaveBeenCalled();
    await user.click(
      screen.getByRole("button", { name: "Actions for session conv-012" }),
    );
    await user.click(
      await screen.findByRole("menuitem", { name: /Close session/ }),
    );
    dialog = screen.getByRole("dialog");
    await user.click(
      within(dialog).getByRole("button", { name: "Close session" }),
    );
    expect(mockPost).toHaveBeenCalledWith("/agentcc/sessions/row-12/close/");
    await waitFor(() =>
      expect(snack).toHaveBeenCalledWith('Session "Chat 12" closed', {
        variant: "success",
      }),
    );
  });

  // A session a user closed stays closed, so it has nothing to close.
  it("has no row menu on a closed session", async () => {
    renderPage();
    await screen.findByText("Chat 11");
    expect(
      screen.queryByRole("button", {
        name: "Actions for session conv-011",
      }),
    ).not.toBeInTheDocument();
    const rows = within(screen.getByTestId("ag-grid"))
      .getAllByRole("row")
      .slice(1);
    expect(rows[1]).toHaveTextContent("Closed");
    expect(rows[0]).not.toHaveTextContent("Closed");
    expect(
      screen.getByRole("button", { name: "Actions for session conv-012" }),
    ).toBeInTheDocument();
  });

  it("opens a session's requests in a drawer that links into Logs", async () => {
    const user = userEvent.setup();
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await user.click(await table.findByText("Chat 12"));
    const drawer = within(await screen.findByRole("dialog"));
    expect(
      drawer.getByRole("heading", { name: "Chat 12" }),
    ).toBeInTheDocument();
    expect(drawer.getByRole("link", { name: "Open in Logs" })).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?session_id=conv-012",
    );
    const calls = within(
      await drawer.findByRole("list", { name: "Requests in this session" }),
    );
    const items = calls.getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items[1]).toHaveTextContent("502");
    expect(within(items[0]).getByRole("link")).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?log=log-1",
    );
  });

  // The Falcon button covered the last rows' "..." menu.
  // The frame's room box (108 px after a 12 px gap) follows the grid.
  it("ends the grid clear of the Falcon button", async () => {
    renderPage();
    const page = await screen.findByTestId("gateway-sessions");
    const room = page.querySelector('[data-clearance="floating-button"]');
    expect(room).toHaveStyle({ height: "108px", flexShrink: "0" });
    expect(room.parentElement.lastElementChild).toBe(room);
  });

  it("shows an error with Try again", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation((url) =>
      url === "/agentcc/sessions/"
        ? Promise.reject({ message: "Gateway API unreachable" })
        : answer(url),
    );
    renderPage();
    expect(
      await screen.findByText("Sessions could not be loaded"),
    ).toBeInTheDocument();
    mockGet.mockImplementation(answer);
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Chat 12")).toBeInTheDocument();
  });

  it("explains how sessions appear when there are none", async () => {
    mockGet.mockImplementation((url) =>
      url === "/agentcc/sessions/"
        ? Promise.resolve({ data: { count: 0, results: [] } })
        : answer(url),
    );
    renderPage();
    expect(await screen.findByText("No sessions yet")).toBeInTheDocument();
    expect(screen.getByText(/x-agentcc-session-id/)).toBeInTheDocument();
  });
});

describe("Sessions shareable investigations", () => {
  const currentQuery = () =>
    new URLSearchParams(
      screen.getByTestId("session-location").textContent.split("?")[1],
    );

  it("copies and restores the database id and list context even when the row is off page", async () => {
    const user = userEvent.setup();
    const copy = vi.spyOn(navigator.clipboard, "writeText");
    const view = renderPage(
      "/dashboard/gateway/sessions?status=active&search=conv&page=2&gateway=west",
    );
    await user.click(
      await within(await screen.findByTestId("ag-grid")).findByText("Chat 12"),
    );
    await screen.findByRole("list", { name: "Session summary" });
    await user.click(screen.getByRole("button", { name: "Copy session link" }));
    await waitFor(() => expect(copy).toHaveBeenCalledTimes(1));
    const copied = new URL(copy.mock.calls[0][0]);
    expect(copied.searchParams.get("session")).toBe("row-12");
    expect(copied.searchParams.get("status")).toBe("active");
    expect(copied.searchParams.get("search")).toBe("conv");
    expect(copied.searchParams.get("page")).toBe("2");
    expect(copied.searchParams.get("gateway")).toBe("west");
    view.unmount();
    mockGet.mockClear();
    mockGet.mockImplementation((url) =>
      url === "/agentcc/sessions/"
        ? Promise.resolve({ data: { count: 250, results: [session(11)] } })
        : answer(url),
    );
    renderPage(`${copied.pathname}${copied.search}`);
    expect(
      await screen.findByRole("heading", { name: "Chat 12" }),
    ).toBeInTheDocument();
    expect(listCalls()[0]).toMatchObject({
      status: "active",
      search: "conv",
      page: 2,
    });
    expect(screen.getByRole("link", { name: "Open in Logs" })).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?session_id=conv-012",
    );
    expect(mockGet).toHaveBeenCalledWith("/agentcc/sessions/row-12/");
    expect(mockGet).toHaveBeenCalledWith("/agentcc/sessions/row-12/requests/");
    expect(
      within(screen.getByTestId("ag-grid")).queryByText("Chat 12"),
    ).not.toBeInTheDocument();
  });

  it("Back closes only the drawer and Forward reopens it without losing list context", async () => {
    const user = userEvent.setup();
    renderPage(
      "/dashboard/gateway/sessions?status=active&search=conv&page=2&gateway=west",
    );
    await user.click(
      await within(await screen.findByTestId("ag-grid")).findByText("Chat 12"),
    );
    await screen.findByRole("heading", { name: "Chat 12" });
    act(() => navigate(-1));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(currentQuery().has("session")).toBe(false);
    expect(currentQuery().get("page")).toBe("2");
    expect(currentQuery().get("status")).toBe("active");
    expect(currentQuery().get("search")).toBe("conv");
    act(() => navigate(1));
    await screen.findByRole("heading", { name: "Chat 12" });
    expect(currentQuery().get("session")).toBe("row-12");
    await user.click(
      screen.getByRole("button", { name: "Close", exact: true }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(currentQuery().has("session")).toBe(false);
    expect(currentQuery().get("gateway")).toBe("west");
    expect(currentQuery().get("page")).toBe("2");
    expect(mockPost).not.toHaveBeenCalled();
  });

  it("rejects malformed URL fields before GETs and resets pagination when filters change", async () => {
    const user = userEvent.setup();
    mockGet.mockImplementation((url) =>
      url === "/agentcc/sessions/"
        ? Promise.resolve({ data: { ...LIST, count: 250 } })
        : answer(url),
    );
    renderPage(
      "/dashboard/gateway/sessions?session=..%2Fbad&status=deleted&page=2oops&gateway=west",
    );
    await screen.findByText("Chat 12");
    expect(listCalls()[0]).toEqual({ limit: 100, page: 1 });
    expect(
      mockGet.mock.calls.every(([url]) => url === "/agentcc/sessions/"),
    ).toBe(true);
    await user.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(listCalls().at(-1).page).toBe(2));
    await user.click(
      screen.getByRole("button", { name: "Closed", exact: true }),
    );
    await waitFor(() =>
      expect(listCalls().at(-1)).toMatchObject({
        page: 1,
        status: "closed",
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Next" })).toBeEnabled(),
    );
    await user.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(listCalls().at(-1).page).toBe(2));
    await user.type(
      screen.getByRole("textbox", { name: /Search sessions/ }),
      "orders",
    );
    await waitFor(() =>
      expect(listCalls().at(-1)).toMatchObject({
        page: 1,
        status: "closed",
        search: "orders",
      }),
    );
    expect(currentQuery().get("gateway")).toBe("west");
    expect(currentQuery().has("session")).toBe(false);
  });

  it("reports clipboard failure without claiming the link was copied", async () => {
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(
      new Error("Clipboard denied"),
    );
    renderPage("/dashboard/gateway/sessions?session=row-12");
    await user.click(
      await screen.findByRole("button", { name: "Copy session link" }),
    );
    await waitFor(() =>
      expect(snack).toHaveBeenCalledWith("Session link could not be copied", {
        variant: "error",
      }),
    );
    expect(snack).not.toHaveBeenCalledWith("Session link copied", {
      variant: "success",
    });
  });

  it.each([
    [
      "details",
      "/agentcc/sessions/row-12/",
      "/agentcc/sessions/row-12/requests/",
    ],
    [
      "requests",
      "/agentcc/sessions/row-12/requests/",
      "/agentcc/sessions/row-12/",
    ],
  ])(
    "retries only failed %s and disables its Try again while that GET is pending",
    async (part, failedUrl, otherUrl) => {
      const user = userEvent.setup();
      mockGet.mockImplementation((url) =>
        url === failedUrl
          ? Promise.reject(new Error("Temporarily unavailable"))
          : answer(url),
      );
      renderPage("/dashboard/gateway/sessions?session=row-12");
      const retry = await screen.findByRole("button", {
        name: `Try ${part} again`,
      });
      if (part === "details") {
        expect(
          await screen.findByRole("list", {
            name: "Requests in this session",
          }),
        ).toBeInTheDocument();
      } else {
        expect(
          await screen.findByRole("list", { name: "Session summary" }),
        ).toBeInTheDocument();
      }
      expect(
        screen.queryByText(
          /may have been deleted|No requests in this session yet/,
        ),
      ).not.toBeInTheDocument();
      const beforeOther = mockGet.mock.calls.filter(
        ([url]) => url === otherUrl,
      ).length;
      const beforeFailed = mockGet.mock.calls.filter(
        ([url]) => url === failedUrl,
      ).length;
      let resolve;
      const pending = new Promise((done) => {
        resolve = done;
      });
      mockGet.mockImplementation((url) =>
        url === failedUrl ? pending : answer(url),
      );
      await user.click(retry);
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: `Try ${part} again` }),
        ).toBeDisabled(),
      );
      expect(
        screen.getByRole("button", { name: `Try ${part} again` }),
      ).toHaveAttribute("aria-busy", "true");
      expect(
        mockGet.mock.calls.filter(([url]) => url === failedUrl),
      ).toHaveLength(beforeFailed + 1);
      expect(
        mockGet.mock.calls.filter(([url]) => url === otherUrl),
      ).toHaveLength(beforeOther);
      await act(async () => resolve(await answer(failedUrl)));
      await waitFor(() =>
        expect(
          screen.queryByRole("button", { name: `Try ${part} again` }),
        ).not.toBeInTheDocument(),
      );
      expect(
        screen.getByRole("list", { name: "Session summary" }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("list", { name: "Requests in this session" }),
      ).toBeInTheDocument();
    },
  );

  it("keeps successful detail and requests visible with separate stale warnings after refresh failure", async () => {
    const { client } = renderPage("/dashboard/gateway/sessions?session=row-12");
    await screen.findByRole("list", { name: "Requests in this session" });
    await screen.findByRole("list", { name: "Session summary" });
    mockGet.mockImplementation(() => Promise.reject(new Error("Offline")));
    await act(async () => {
      await client.invalidateQueries({
        queryKey: ["agentcc-sessions", "detail", "row-12"],
      });
      await client.invalidateQueries({
        queryKey: ["agentcc-sessions", "requests", "row-12"],
      });
    });
    expect(
      await screen.findByText(/Session details may be stale/),
    ).toBeInTheDocument();
    expect(
      await screen.findByText(/Requests may be stale/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("list", { name: "Session summary" }),
    ).toBeInTheDocument();
    expect(
      within(
        screen.getByRole("list", { name: "Requests in this session" }),
      ).getAllByRole("listitem"),
    ).toHaveLength(2);
    expect(
      screen.getByRole("button", { name: "Try details again" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Try requests again" }),
    ).toBeEnabled();
  });
});

// Close session writes to the workspace, so the row menu offers it to an
// Owner, an Admin and a Member. A Viewer, or a Member with view-only access to
// this workspace, still reads what closing does, sees the item disabled with
// the role it needs, and nothing is sent.
describe("Sessions close by role", () => {
  const openRowMenu = async (user, id) => {
    await user.click(
      await screen.findByRole("button", { name: `Actions for session ${id}` }),
    );
  };

  it.each([
    ["a Viewer", "Close session", "conv-012", 1, null],
    [
      "a Member with view-only access to this workspace",
      "Close session",
      "conv-012",
      3,
      1,
    ],
  ])(
    "%s sees %s on %s disabled with the role it needs",
    async (_who, label, id, orgLevel, wsLevel) => {
      access.orgLevel = orgLevel;
      access.wsLevel = wsLevel;
      const user = userEvent.setup();
      renderPage();
      await openRowMenu(user, id);
      const item = await screen.findByRole("menuitem", {
        name: new RegExp(`^${label}`),
      });
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(
        item.closest(`[aria-label="${WORKSPACE_WRITE_ONLY}"]`),
      ).not.toBeNull();
      expect(WORKSPACE_WRITE_ONLY).toBe("Owner, Admin or Member only");
      expect(item).toHaveTextContent(
        "It stays closed when a request with this session id arrives. Those requests are still logged under it.",
      );
      // Even a click that reaches the item asks nothing and sends nothing.
      fireEvent.click(item);
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(mockPost).not.toHaveBeenCalled();
    },
  );

  it.each([
    ["a Member", 3, 3],
    ["a Member whose workspace level is not loaded", 3, null],
    ["an Admin", 8, 1],
    ["an Owner", 15, null],
  ])(
    "%s closes an active session from its row menu",
    async (_who, orgLevel, wsLevel) => {
      access.orgLevel = orgLevel;
      access.wsLevel = wsLevel;
      const user = userEvent.setup();
      mockPost.mockResolvedValue({
        data: { result: { status: "closed" } },
      });
      renderPage();
      await openRowMenu(user, "conv-012");
      const item = await screen.findByRole("menuitem", {
        name: /Close session/,
      });
      expect(item).not.toHaveAttribute("aria-disabled", "true");
      expect(item.closest(`[aria-label="${WORKSPACE_WRITE_ONLY}"]`)).toBeNull();
      await user.click(item);
      const dialog = screen.getByRole("dialog");
      expect(dialog).toHaveTextContent('Close session "Chat 12"?');
      await user.click(
        within(dialog).getByRole("button", { name: "Close session" }),
      );
      expect(mockPost).toHaveBeenCalledWith("/agentcc/sessions/row-12/close/");
    },
  );
});

// 52 of 52 green "Active" since yesterday, an empty Name
// column, and a close icon on every row.
describe("Sessions status, Name and close", () => {
  it("shows the status as the backend stores it, not as a green health claim", () => {
    expect(sessionStatus("active")).toEqual({
      tone: "neutral",
      label: "Active",
    });
    expect(sessionStatus("closed")).toEqual({
      tone: "neutral",
      label: "Closed",
    });
  });

  // The API closes a session only when someone closes it: the header must not
  // say that one with no traffic closes by itself.
  it("says in the Status header when a session closes", async () => {
    renderPage();
    await screen.findByText("Chat 12");
    const status = grid.props.columnDefs.find((c) => c.colId === "status");
    expect(status.headerTooltip).toBe(
      "A session is active until someone closes it. A closed session stays closed when a request with its id arrives.",
    );
    expect(status.headerTooltip).not.toMatch(/idle|no request/i);
  });

  // The API does not say when a session's last request came.
  it("offers no Last request column, shown or hidden", async () => {
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await table.findByText("Chat 12");
    expect(grid.props.columnDefs.map((c) => c.headerName)).toEqual([
      "Session",
      "Status",
      "Requests",
      "Tokens",
      "Cost",
      "Avg latency",
      "Created",
      "",
    ]);
  });

  it("shows no Last request in the session drawer", async () => {
    const user = userEvent.setup();
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await user.click(await table.findByText("Chat 12"));
    const summary = within(
      await screen.findByRole("list", { name: "Session summary" }),
    );
    expect(summary.getByText("Created")).toBeInTheDocument();
    expect(summary.queryByText("Last request")).not.toBeInTheDocument();
  });

  it("has no Name column: a session's name leads the Session column", async () => {
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await table.findByText("Chat 12");
    expect(
      table.queryByRole("columnheader", { name: "Name" }),
    ).not.toBeInTheDocument();
  });

  it("shows a session's own name in the Session column, not a Name column", async () => {
    mockGet.mockImplementation((url) =>
      url === "/agentcc/sessions/"
        ? Promise.resolve({
            data: {
              count: 1,
              results: [session(12, { name: "Checkout assistant" })],
            },
          })
        : answer(url),
    );
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    expect(await table.findByText("Checkout assistant")).toBeInTheDocument();
    expect(
      table.queryByRole("columnheader", { name: "Name" }),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("ag-grid")).not.toHaveTextContent("conv-012");
  });

  it("no row renders a bare close IconButton", async () => {
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await table.findByText("Chat 12");
    expect(
      table.queryByRole("button", { name: /^Close session/ }),
    ).not.toBeInTheDocument();
  });
});

// The API's one time for a session is created_at, when an ingestion batch
// stored it, which can be after its first request: the page calls it Created,
// never Started.
describe("Sessions Created is when the session was stored", () => {
  const STORED = LIST.results[0].created_at;

  it("shows the stored time under Created and sorts by it, newest first", async () => {
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await table.findByText("Chat 12");
    const created = grid.props.columnDefs.find(
      (c) => c.headerName === "Created",
    );
    expect(created.valueGetter({ data: LIST.results[0] })).toBe(STORED);
    expect(created.sort).toBe("desc");
    expect(table.getAllByText(formatLogTime(STORED)).length).toBeGreaterThan(0);
    expect(
      table.queryByRole("columnheader", { name: "Started" }),
    ).not.toBeInTheDocument();
  });

  it("shows it as Created in the session drawer", async () => {
    const user = userEvent.setup();
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await user.click(await table.findByText("Chat 12"));
    const summary = within(
      await screen.findByRole("list", { name: "Session summary" }),
    );
    expect(summary.getByText("Created").parentElement).toHaveTextContent(
      formatLogTime(STORED),
    );
    expect(summary.queryByText("Started")).not.toBeInTheDocument();
  });
});

// The API counts a session's unpriced requests (unpriced_request_count) and
// leaves them out of its cost, null when none had a price: none priced reads
// an em dash titled No price found, as a Logs row does; some reads the priced
// part as a floor. Grid and drawer alike.
describe("Sessions cost over requests with no price", () => {
  const UNPRICED = {
    count: 2,
    results: [
      session(41, {
        stats: statsOf({
          request_count: 2,
          priced_request_count: 0,
          unpriced_request_count: 2,
          total_cost: null,
        }),
      }),
      session(40, {
        stats: statsOf({
          request_count: 2,
          priced_request_count: 1,
          unpriced_request_count: 1,
          total_cost: "0.005000",
        }),
      }),
    ],
  };

  beforeEach(() => {
    mockGet.mockImplementation((url) => {
      if (url === "/agentcc/sessions/")
        return Promise.resolve({ data: UNPRICED });
      if (url === "/agentcc/sessions/row-41/")
        return Promise.resolve({ data: { result: UNPRICED.results[0] } });
      if (url === "/agentcc/sessions/row-41/requests/")
        return Promise.resolve({ data: { result: [] } });
      return Promise.reject(new Error(`unexpected ${url}`));
    });
  });

  it("reads a session's cost as unknown or a floor in the grid, never $0.00", async () => {
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await table.findByText("Chat 41");
    const [none, some] = table.getAllByRole("row").slice(1);
    expect(none).not.toHaveTextContent("$0.00");
    expect(within(none).getByTitle("No price found")).toHaveTextContent(/^—$/);
    // The bound is exact, not the cell format's two figures.
    expect(
      within(some).getByTitle(
        "1 of 2 requests had no price found, so this total counts only the priced ones.",
      ),
    ).toHaveTextContent(/^≥\s\$0\.005$/);
  });

  it("reads the drawer's Cost as unknown when no request had a price", async () => {
    const user = userEvent.setup();
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await user.click(await table.findByText("Chat 41"));
    const summary = within(
      await screen.findByRole("list", { name: "Session summary" }),
    );
    const cost = summary.getByText("Cost").parentElement;
    expect(cost).not.toHaveTextContent("$0.00");
    expect(within(cost).getByTitle("No price found")).toHaveTextContent(/^—$/);
  });

  it("reads the drawer's Cost as a floor when some requests had no price", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/agentcc/sessions/")
        return Promise.resolve({ data: UNPRICED });
      if (url === "/agentcc/sessions/row-40/")
        return Promise.resolve({ data: { result: UNPRICED.results[1] } });
      return Promise.resolve({ data: { result: [] } });
    });
    renderPage("/dashboard/gateway/sessions?session=row-40");
    const summary = within(
      await screen.findByRole("list", { name: "Session summary" }),
    );
    expect(summary.getByText("Cost").parentElement).toHaveTextContent(
      /≥\s\$0\.005$/,
    );
  });
});

describe("Sessions grid widths", () => {
  it("cuts off no header at its minimum width and fits at 1440 px", async () => {
    renderPage();
    await within(await screen.findByTestId("ag-grid")).findByText("Chat 12");
    expect(cutHeaders(grid.props)).toEqual([]);
    expect(minimumGridWidth(grid.props)).toBeLessThanOrEqual(gridBudget1440());
  });
});
