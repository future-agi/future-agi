import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import IntegrationsSection from "../IntegrationsSection";

vi.mock("react-apexcharts", () => ({
  default: ({ series }) => (
    <output data-testid="chart">{JSON.stringify(series)}</output>
  ),
}));

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../../mcp/testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});

const role = vi.hoisted(() => ({ canEdit: true }));
const { api, siem } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  // The deployment's SIEM switch, as mcp-status reports it (off by default).
  siem: { on: false },
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "org-1",
    orgLevel: 8,
  }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" } }),
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "https://gw.example.com" },
    hosted: false,
    deploymentModeConfirmed: true,
  }),
}));

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: role.canEdit }),
  gatewayAdminRefusal: () => null,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: api.get,
      post: api.post,
      delete: api.delete,
    },
  };
});

const testTheme = createTheme({ palette: palette("light"), typography });
let client;

function LocationProbe() {
  const { search } = useLocation();
  return <output data-testid="location-search">{search}</output>;
}

function renderHub(initialEntry) {
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={testTheme}>
          <MemoryRouter initialEntries={[initialEntry]}>
            <IntegrationsSection />
            <LocationProbe />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  api.get.mockImplementation(async (url) => {
    const u = String(url);
    if (u.includes("/mcp-status/")) {
      return {
        data: {
          status: true,
          result: {
            enabled: true,
            features: {
              catalog: true,
              tool_call_explorer: true,
              tool_call_download: true,
              siem_export: siem.on,
            },
          },
        },
      };
    }
    // While the export is off the server knows no SIEM route.
    if (u.includes("/siem/")) {
      if (!siem.on) throw { message: "Something went wrong", statusCode: 404 };
      return {
        data: {
          status: true,
          result: {
            export_available: true,
            can_manage: true,
            destinations: [],
          },
        },
      };
    }
    if (u.includes("/config/")) {
      return {
        data: {
          status: true,
          result: {
            mcp: {
              enabled: true,
              virtual_servers: { s1: { title: "Server 1" } },
            },
          },
        },
      };
    }
    if (u.includes("/mcp-analytics/") || u.includes("/mcp/analytics/")) {
      return {
        data: {
          result: {
            source: "live",
            range: "7d",
            scope: "all",
            summary: {
              total_calls: 4,
              success_rate: 100,
              p50_latency_ms: 42,
              p95_latency_ms: 88,
              guardrail_blocks: 0,
              errors: 0,
              unique_users: 1,
              unique_api_keys: 1,
              active_connectors: 1,
            },
            buckets: [],
            apps: [],
            by_user: [],
            by_api_key: [],
            recent_calls: [],
          },
        },
      };
    }
    if (/\/mcp\/tool-calls\/\d+\/?/.test(u)) {
      return {
        data: {
          result: {
            id: 55,
            server_id: "s1",
            tool_name: "lookup",
            outcome: "success",
          },
        },
      };
    }
    if (u.includes("/mcp/tool-calls/")) {
      return { data: { next: null, results: [] } };
    }
    if (
      u.includes("/connector-catalog/") ||
      u.includes("/connectors/catalog/")
    ) {
      return {
        data: {
          status: true,
          result: { apps: [], total: 0, page: 1, per_page: 60 },
        },
      };
    }
    return { data: { status: true, result: [] } };
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  siem.on = false;
});

describe("Unified hub Calls: SIEM export", () => {
  it("has no SIEM export button while the deployment keeps the export off", async () => {
    renderHub("/dashboard/gateway/connectors?hub=calls");
    expect(
      await screen.findByTestId("mcp-analytics-dashboard"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "SIEM export" })).toBeNull();
  });

  it("opens the export when the deployment has it on", async () => {
    siem.on = true;
    renderHub("/dashboard/gateway/connectors?hub=calls");
    await userEvent.click(
      await screen.findByRole("button", { name: "SIEM export" }),
    );
    expect(await screen.findByText("No destinations yet.")).toBeInTheDocument();
  });
});

describe("Unified hub Calls / Call Log deep-link routing", () => {
  it("opens Call Log instead of Analytics when ?hub=calls carries call=", async () => {
    renderHub("/dashboard/gateway/connectors?hub=calls&call=55");

    await screen.findByTestId("hub-panel-calls");
    expect(
      await screen.findByText(/Audit trail of MCP tool executions/i),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("mcp-analytics-dashboard")).toBeNull();
  });

  it("opens Call Log instead of Analytics when ?hub=calls carries server=", async () => {
    renderHub("/dashboard/gateway/connectors?hub=calls&server=s1");

    await screen.findByTestId("hub-panel-calls");
    expect(
      await screen.findByText(/Audit trail of MCP tool executions/i),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("mcp-analytics-dashboard")).toBeNull();
  });

  it("opens Call Log instead of Analytics when ?hub=calls carries run=", async () => {
    renderHub("/dashboard/gateway/connectors?hub=calls&run=r1");

    await screen.findByTestId("hub-panel-calls");
    expect(
      await screen.findByText(/Audit trail of MCP tool executions/i),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("mcp-analytics-dashboard")).toBeNull();
  });

  it("opens Call Log instead of Analytics when legacy ?tab=calls carries call=", async () => {
    renderHub("/dashboard/gateway/connectors?tab=calls&call=55");

    await screen.findByTestId("hub-panel-calls");
    expect(
      await screen.findByText(/Audit trail of MCP tool executions/i),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("mcp-analytics-dashboard")).toBeNull();
  });

  it("tells a Member that the Call log holds their own calls", async () => {
    role.canEdit = false;
    try {
      renderHub("/dashboard/gateway/connectors?hub=calls&sub=log");
      expect(
        await screen.findByText("Your own MCP tool calls."),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/Audit trail of MCP tool executions/i),
      ).toBeNull();
    } finally {
      role.canEdit = true;
    }
  });

  it("opens Analytics by default when ?hub=calls has no call, server, or run", async () => {
    renderHub("/dashboard/gateway/connectors?hub=calls");

    expect(
      await screen.findByTestId("mcp-analytics-dashboard"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Audit trail of MCP tool executions/i),
    ).toBeNull();
  });

  it("carries the default Analytics range into Call Log", async () => {
    renderHub("/dashboard/gateway/connectors?hub=calls&sub=analytics");

    await userEvent.click(
      await screen.findByTestId("mcp-analytics-open-call-log-btn"),
    );

    const params = new URLSearchParams(
      screen.getByTestId("location-search").textContent,
    );
    expect(params.get("sub")).toBe("log");
    expect(params.get("range")).toBe("7d");
    expect(params.has("scope")).toBe(false);
  });

  it("carries the chosen Analytics range and scope into Call Log", async () => {
    renderHub(
      "/dashboard/gateway/connectors?hub=calls&sub=analytics&range=24h&scope=workspace",
    );

    await userEvent.click(
      await screen.findByTestId("mcp-analytics-open-call-log-btn"),
    );

    const params = new URLSearchParams(
      screen.getByTestId("location-search").textContent,
    );
    expect(params.get("sub")).toBe("log");
    expect(params.get("range")).toBe("24h");
    expect(params.get("scope")).toBe("workspace");
  });

  it("clears stale scope when Analytics scope is reset to All before opening Call Log", async () => {
    renderHub(
      "/dashboard/gateway/connectors?hub=calls&sub=analytics&range=24h&scope=workspace",
    );

    await userEvent.click(await screen.findByTestId("mcp-analytics-scope-all"));
    await userEvent.click(
      await screen.findByTestId("mcp-analytics-open-call-log-btn"),
    );

    const params = new URLSearchParams(
      screen.getByTestId("location-search").textContent,
    );
    expect(params.get("sub")).toBe("log");
    expect(params.get("range")).toBe("24h");
    expect(params.has("scope")).toBe(false);
  });
});
