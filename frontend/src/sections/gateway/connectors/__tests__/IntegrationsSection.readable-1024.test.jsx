import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import IntegrationsSection from "../IntegrationsSection";

// Preserve complete capability text; the publisher is never a stand-in for it.
// The comparison-only columns keep tooltips on text that can truncate.
const { api, org, mcp } = vi.hoisted(() => ({
  api: { catalog: null, get: null },
  org: { level: 8 },
  mcp: { features: null },
}));

// MCP is on for the organization here, so connecting never turns it on
// (IntegrationsSection.mcp-turn-on.test.jsx covers MCP off).
vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { mcp: { enabled: true } },
      isError: false,
      isPending: false,
    }),
  }),
);
vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => api.get(...args),
    post: vi.fn(),
    delete: vi.fn(),
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (appId) => `/agentcc/connectors/apps/${appId}/add/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
    },
  },
}));
vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("src/sections/gateway/mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { enabled: true, features: mcp.features },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));

const clone = (value) => JSON.parse(JSON.stringify(value));

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

async function rowsLoaded() {
  await screen.findAllByTestId(/^row-/);
}

const row = (id) => screen.getByTestId(`row-${id}`);
const appCell = (id) => row(id).querySelector('[data-col="app"]');
beforeEach(() => {
  window.history.replaceState({}, "", "/integrations");
  org.level = 8;
  mcp.features = {
    catalog: true,
    credential_vault: true,
    virtual_servers: true,
    upstream_oauth: true,
    client_oauth: true,
    k2_apps: true,
  };
  window.localStorage.clear();
  // These checks read the comparison table (the List layout).
  window.localStorage.setItem("gateway-integrations-layout-v1", "list");
  api.catalog = clone(noneAdded);
  api.get = vi.fn(async (url, { params } = {}) => {
    expect(url).toBe("/agentcc/connectors/catalog/");
    expect(params).toEqual({ limit: 200, page: 1 });
    return { data: api.catalog };
  });
});

describe("the apps grid stays readable at 1024", () => {
  it("keeps the full capability when the app publisher has a different name", async () => {
    const app = api.catalog.results.find(({ id }) => id === "bolt-crm");
    app.vendor = { name: "Atlassian" };
    renderPage();
    await rowsLoaded();
    const cell = within(appCell(app.id));
    expect(cell.getByText(app.name)).toBeVisible();
    const capability = cell.getByText(app.description);
    expect(capability).toBeVisible();
    expect(getComputedStyle(capability).overflowWrap).toBe("anywhere");
    expect(cell.queryByText("Atlassian")).toBeNull();
  });

  it.each([
    ["auth", "iris-code", "API key"],
    ["category", "echo-chat", "Communication"],
  ])(
    "shows the full %s value in a deliberate tooltip when clipped",
    async (col, id, value) => {
      renderPage();
      await rowsLoaded();
      const cell = row(id).querySelector(`[data-col="${col}"]`);
      cell.setAttribute("col-id", col);
      const text = within(cell).getByText(value);
      Object.defineProperties(text, {
        clientWidth: { value: 20 },
        scrollWidth: { value: 120 },
      });
      fireEvent.keyDown(cell, { key: "F2" });
      expect(await screen.findByRole("tooltip")).toHaveTextContent(value);
    },
  );
});
