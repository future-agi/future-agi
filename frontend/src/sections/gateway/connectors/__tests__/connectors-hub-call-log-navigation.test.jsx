import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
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

const { api } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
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
  useGatewayAdmin: () => ({ canEdit: true }),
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

function RouterControls() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <div>
      <div data-testid="router-search">{location.search}</div>
      <button type="button" onClick={() => navigate(-1)}>
        Browser Back
      </button>
    </div>
  );
}

const testTheme = createTheme({ palette: palette("light"), typography });
let client;

function renderHub(initialEntry) {
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={testTheme}>
          <MemoryRouter initialEntries={[initialEntry]}>
            <RouterControls />
            <IntegrationsSection />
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
            },
          },
        },
      };
    }
    if (u.includes("/config/")) {
      return { data: { status: true, result: { mcp: { enabled: true } } } };
    }
    if (u.includes("/mcp-analytics/") || u.includes("/mcp/analytics/")) {
      return {
        data: {
          result: {
            source: "live",
            range: "30d",
            scope: "personal",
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
            apps: [
              {
                id: "slack",
                name: "Slack",
                scope: "personal",
                calls: 4,
                success_rate: 100,
                p50_latency_ms: 42,
                guardrail_blocks: 0,
                errors: 0,
              },
            ],
            by_user: [],
            by_api_key: [],
            recent_calls: [],
          },
        },
      };
    }
    if (u.includes("/mcp/tool-calls/")) {
      return { data: { next: null, results: [] } };
    }
    if (u.includes("/connector-catalog/") || u.includes("/connectors/catalog/")) {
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
});

describe("Unified hub Calls / Analytics / Call Log routing", () => {
  it("opens Call Log instead of Analytics when ?hub=calls carries call=", async () => {
    renderHub("/dashboard/gateway/connectors?hub=calls&call=55");

    await screen.findByTestId("hub-panel-calls");
    expect(
      await screen.findByText(/Audit trail of MCP tool executions/i),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("mcp-analytics-dashboard")).toBeNull();
  });

  it("switches from Analytics to Call Log via Open Call Log and restores Analytics on Back", async () => {
    renderHub(
      "/dashboard/gateway/connectors?hub=calls&sub=analytics&range=30d&scope=personal",
    );

    expect(
      await screen.findByTestId("mcp-analytics-dashboard"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("mcp-analytics-open-call-log-btn"));

    await waitFor(() =>
      expect(screen.getByTestId("router-search").textContent).toContain(
        "sub=log",
      ),
    );
    expect(screen.getByTestId("router-search").textContent).toContain(
      "range=30d",
    );
    expect(screen.getByTestId("router-search").textContent).toContain(
      "scope=personal",
    );
    expect(screen.queryByTestId("mcp-analytics-dashboard")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Browser Back" }));

    expect(
      await screen.findByTestId("mcp-analytics-dashboard"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("router-search").textContent).toContain(
      "sub=analytics",
    );
  });

  it("restores Analytics view on Back after switching sub-tab pill to Call Log", async () => {
    renderHub("/dashboard/gateway/connectors?hub=calls&sub=analytics");

    expect(
      await screen.findByTestId("mcp-analytics-dashboard"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("hub-subtab-log"));

    await waitFor(() =>
      expect(screen.getByTestId("router-search").textContent).toContain(
        "sub=log",
      ),
    );
    expect(screen.queryByTestId("mcp-analytics-dashboard")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Browser Back" }));

    expect(
      await screen.findByTestId("mcp-analytics-dashboard"),
    ).toBeInTheDocument();
  });
});

describe("Legacy ?tab=calls redirect with call/server/run", () => {
  it("routes legacy ?tab=calls links carrying call= to sub=log in McpUnifiedHubRedirect", () => {
    const dir = path.dirname(fileURLToPath(import.meta.url));
    const source = fs.readFileSync(
      path.resolve(dir, "../../../../routes/sections/dashboard.jsx"),
      "utf8",
    );
    const fnStart = source.indexOf("function McpUnifiedHubRedirect()");
    expect(fnStart).toBeGreaterThan(-1);
    const snippet = source.slice(fnStart, fnStart + 800);
    expect(snippet).toContain('params.has("call")');
    expect(snippet).toContain('"log"');
  });
});
