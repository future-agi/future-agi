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
import { sessionStatus, sessionStatusHelp } from "../sessionStatus";
import { WORKSPACE_WRITE_ONLY } from "../../constants/gatewayAdmin";
import { formatLogTime } from "../../logs/logDates";
import { grid } from "../../logs/__tests__/fakeAgGrid";
import {
  chipNeeds,
  columnOf,
  cutHeaders,
  gridBudget1440,
  minimumGridWidth,
  minimumWidth,
} from "../../logs/__tests__/gridFit";

vi.mock("../../components/SegmentedFilter", async (importOriginal) => {
  const { default: Real } = await importOriginal();
  return {
    default: (props) => (
      <div data-testid={`segmented-${props["aria-label"]}`}>
        <Real {...props} />
      </div>
    ),
  };
});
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

const session = (n, over = {}) => ({
  id: `row-${n}`,
  session_id: `conv-${String(n).padStart(3, "0")}`,
  name: `Chat ${n}`,
  status: "active",
  metadata: {},
  created_at: "2026-10-20T09:38:16.807Z",
  updated_at: "2026-10-20T09:40:16.807Z",
  last_request_at: "2026-10-20T09:41:05.120Z",
  closed_reason: "",
  idle_timeout_seconds: 1800,
  stats: {
    request_count: 3,
    total_tokens: 54,
    total_cost: 0.00027,
    avg_latency_ms: 1385.0,
  },
  ...over,
});

const LIST = {
  count: 52,
  results: [
    session(12),
    session(11, {
      status: "closed",
      closed_reason: "idle",
      last_request_at: "2026-10-20T09:39:00.000Z",
      stats: {
        request_count: 1,
        total_tokens: 9,
        total_cost: 0,
        avg_latency_ms: 4,
      },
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

const LAST = new Date(2026, 9, 20, 9, 41, 5);
const STARTED = new Date(2026, 9, 20, 9, 38, 12);

describe("Sessions page (G2)", () => {
  beforeEach(() => {
    mockGet.mockImplementation((url) =>
      url === "/agentcc/sessions/"
        ? Promise.resolve({
            data: {
              count: 1,
              results: [
                session(12, {
                  created_at: STARTED.toISOString(),
                  first_request_at: STARTED.toISOString(),
                  last_request_at: LAST.toISOString(),
                }),
              ],
            },
          })
        : answer(url),
    );
  });

  it("the Status filter is the shared SegmentedFilter (32px, 6px radius), not the analytics GroupByToggle", async () => {
    renderPage();
    await screen.findByText("Chat 12");
    const wrap = screen.getByTestId("segmented-Status");
    const group = within(wrap).getByRole("group", { name: "Status" });
    const buttons = within(group).getAllByRole("button");
    expect(buttons.length).toBeGreaterThan(1);
    buttons.forEach((b) => expect(b).toHaveAttribute("aria-pressed"));
  });

  it("shows the Started and Last request times as ruled <time> elements", async () => {
    renderPage();
    await screen.findByText("Chat 12");
    const row = within(
      within(screen.getByTestId("ag-grid")).getAllByRole("row")[1],
    );
    const times = [
      ...document.querySelectorAll("[data-testid='ag-grid'] time"),
    ];
    const byIso = (d) =>
      times.find((t) => t.getAttribute("dateTime") === d.toISOString());
    expect(byIso(LAST)).toBeTruthy();
    expect(byIso(STARTED)).toBeTruthy();
    expect(byIso(LAST).getAttribute("title")).toMatch(
      /Oct 20, 2026, 09:41:05 AM/,
    );
    // another day than the fixed "now" of the real clock: month and day lead
    expect(byIso(LAST).textContent).toMatch(/^Oct 20(, 2026)?, 09:41 AM$/);
    expect(row.queryByText(/\.\d{3}$/)).toBeNull();
  });

  it("shows request times in the drawer as <time> too", async () => {
    const user = userEvent.setup();
    renderPage();
    const table = within(await screen.findByTestId("ag-grid"));
    await user.click(await table.findByText("Chat 12"));
    const drawer = within(await screen.findByRole("dialog"));
    const list = await drawer.findByRole("list", {
      name: "Requests in this session",
    });
    expect(within(list).getAllByRole("listitem").length).toBeGreaterThan(0);
    expect(list.querySelectorAll("time").length).toBeGreaterThan(0);
    expect(list.textContent).not.toMatch(/\d{2}:\d{2}:\d{2}\.\d{3}/);
  });
});
