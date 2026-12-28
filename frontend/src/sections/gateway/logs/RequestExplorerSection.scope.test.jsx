import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import { BUILTIN_COLUMNS } from "./columns/columnModel";
import RequestExplorerSection from "./RequestExplorerSection";
import { GatewayContext } from "../context/GatewayContext";
import { localZoneName } from "./logDates";

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }));

vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("./columns/useRequestColumns", () => ({
  default: () => ({
    columns: BUILTIN_COLUMNS,
    pickerEntries: { builtin: [], custom: [] },
    stale: [],
    visibleCount: 10,
    totalCount: 10,
    atCap: false,
    storageKey: "key",
    declarationStatus: "success",
    declarationsAvailable: true,
    declarationsFetching: false,
    reservedDeclared: false,
    unavailableCustomCount: 0,
    toggle: vi.fn(),
    move: vi.fn(),
    remove: vi.fn(),
    reset: vi.fn(),
    retryDeclarations: vi.fn(),
  }),
}));
vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));
vi.mock("../models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: { available: false } }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: undefined }),
}));
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));
vi.mock("./hooks/useMetadataValues", () => ({
  default: () => ({ data: {} }),
}));
vi.mock("./RequestVolumeStrip", () => ({ default: () => null }));
vi.mock("./RequestDetailDrawer", () => ({ default: () => null }));
vi.mock("./FilterPanel", () => ({ default: () => null }));
const role = vi.hoisted(() => ({ canEdit: true }));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: role.canEdit }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    gateway: {
      requestLogExport: "/export",
      requestLogs: "/logs",
      requestLogSearch: "/search",
      requestLogVolume: "/volume",
      requestLogDetail: (id) => `/details/${id}`,
      mcpStatus: (id) => `/agentcc/gateways/${id}/mcp/status/`,
    },
  },
}));

const TOOL_NAME = "support-tools__lookup_order";

const DENIED_ROW = {
  id: "denied-row",
  request_id: "mcp_evt_01",
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: "tool_denied",
  error_source: "gateway",
  error_category: "denied",
  error_message: "Tool denied by policy",
  latency_ms: 3,
  cost: "0",
  input_tokens: 0,
  output_tokens: 0,
  total_tokens: 0,
  started_at: "2026-11-20T10:01:00Z",
  metadata: {
    mcp_tool_call_id: "evt_01",
    mcp_tool: TOOL_NAME,
    mcp_server_id: "support-tools",
    denied_by: "policy",
    request_kind: "mcp_tool_call",
  },
};

const MODEL_ROW = {
  id: "model-row",
  request_id: "req-1",
  model: "gpt-4o",
  provider: "openai",
  status_code: 200,
  is_error: false,
  latency_ms: 120,
  cost: "0.001",
  input_tokens: 20,
  output_tokens: 30,
  total_tokens: 50,
  started_at: "2026-11-20T10:00:00Z",
  metadata: null,
};

const MCP_STATUS_URL = "/agentcc/gateways/gw-1/mcp/status/";
const originalMatchMedia = window.matchMedia;

function LocationProbe() {
  const location = useLocation();
  return (
    <output aria-label="Current URL">
      {location.pathname}
      {location.search}
    </output>
  );
}

function setupApi(mcpStatusResult) {
  mockGet.mockImplementation(async (url) => {
    if (url === MCP_STATUS_URL) {
      return { data: { result: mcpStatusResult } };
    }
    return {
      data: { result: { results: [DENIED_ROW, MODEL_ROW], count: 2 } },
    };
  });
}

function renderLogs(initialUrl = "/dashboard/gateway/logs") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter initialEntries={[initialUrl]}>
            <LocationProbe />
            <Routes>
              <Route
                path="/dashboard/gateway/logs"
                element={
                  <GatewayContext.Provider value={{ gatewayId: "gw-1" }}>
                    <RequestExplorerSection />
                  </GatewayContext.Provider>
                }
              />
              <Route
                path="/dashboard/gateway/mcp"
                element={<div>MCP tool calls destination</div>}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  window.localStorage.clear();
  window.matchMedia = (query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
  mockGet.mockReset();
});

afterEach(() => {
  window.matchMedia = originalMatchMedia;
  vi.restoreAllMocks();
});

describe("Logs page scope line", () => {
  it("states what the list holds and links to the Call log when the explorer is on", async () => {
    const user = userEvent.setup();
    setupApi({ enabled: true, features: { tool_call_explorer: true } });
    renderLogs();

    const grid = within(await screen.findByTestId("ag-grid"));
    expect(await grid.findByText(TOOL_NAME)).toBeInTheDocument();
    expect(grid.getByText("gpt-4o")).toBeInTheDocument();
    expect(grid.getByText(/Denied/)).toBeInTheDocument();

    const link = await screen.findByRole("link", { name: "Call log" });
    const description = screen
      .getByText(/^Model requests, and tool calls the gateway refused\./)
      .closest("p");
    expect(description.textContent).toBe(
      `Model requests, and tool calls the gateway refused. Every tool call is in the Call log. Times are in ${localZoneName()}.`,
    );

    const links = screen.getAllByRole("link", { name: "Call log" });
    expect(links).toHaveLength(1);
    expect(link).toHaveAttribute(
      "href",
      "/dashboard/gateway/mcp?tab=calls&sub=log",
    );

    await user.click(link);
    expect(screen.getByLabelText("Current URL")).toHaveTextContent(
      "/dashboard/gateway/mcp?tab=calls&sub=log",
    );
    expect(screen.getByText("MCP tool calls destination")).toBeInTheDocument();
  });

  it("promises a Member only their own tool calls", async () => {
    role.canEdit = false;
    try {
      setupApi({ enabled: true, features: { tool_call_explorer: true } });
      renderLogs();
      await screen.findByRole("link", { name: "Call log" });
      const description = screen
        .getByText(/^Model requests, and tool calls the gateway refused\./)
        .closest("p");
      expect(description).toHaveTextContent(
        "Your own tool calls are in the Call log.",
      );
      expect(description).not.toHaveTextContent("Every tool call");
    } finally {
      role.canEdit = true;
    }
  });

  it("omits the Call log link when the explorer is off", async () => {
    setupApi({ enabled: true, features: { tool_call_explorer: false } });
    renderLogs();

    const grid = within(await screen.findByTestId("ag-grid"));
    expect(await grid.findByText(TOOL_NAME)).toBeInTheDocument();
    await waitFor(() =>
      expect(mockGet).toHaveBeenCalledWith(MCP_STATUS_URL, expect.anything()),
    );
    // Let the status reply resolve and render before checking the link.
    await Promise.all(
      mockGet.mock.results.map((r) => Promise.resolve(r.value).catch(() => {})),
    );
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(screen.queryByRole("link", { name: "Call log" })).toBeNull();
    const description = screen
      .getByText(/^Model requests, and tool calls the gateway refused\./)
      .closest("p");
    expect(description.textContent).toBe(
      `Model requests, and tool calls the gateway refused. Times are in ${localZoneName()}.`,
    );
  });

  it("omits the Call log link when MCP runtime is off", async () => {
    setupApi({
      enabled: false,
      reason: "gateway_mcp_disabled",
      features: { tool_call_explorer: true },
    });
    renderLogs();

    const grid = within(await screen.findByTestId("ag-grid"));
    expect(await grid.findByText(TOOL_NAME)).toBeInTheDocument();
    await waitFor(() =>
      expect(mockGet).toHaveBeenCalledWith(MCP_STATUS_URL, expect.anything()),
    );
    // Let the status reply resolve and render before checking the link.
    await Promise.all(
      mockGet.mock.results.map((r) => Promise.resolve(r.value).catch(() => {})),
    );
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(screen.queryByRole("link", { name: "Call log" })).toBeNull();
    const description = screen
      .getByText(/^Model requests, and tool calls the gateway refused\./)
      .closest("p");
    expect(description.textContent).toBe(
      `Model requests, and tool calls the gateway refused. Times are in ${localZoneName()}.`,
    );
  });
});
