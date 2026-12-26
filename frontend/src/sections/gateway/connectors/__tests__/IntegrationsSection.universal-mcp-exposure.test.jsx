import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import acmeConnected from "../__fixtures__/catalog-acme-connected.json";
import IntegrationsSection from "../IntegrationsSection";

const clone = (v) => JSON.parse(JSON.stringify(v));

function makeCatalogWithUndiscoveredAcme() {
  const payload = clone(acmeConnected);
  const acme = payload.results.find((a) => a.id === "acme-docs");
  // Strip discovered tool lists and counts so appToolCount(acme) returns null
  acme.providers = (acme.providers || []).map((p) => ({
    ...p,
    tools: [],
    tool_count: 0,
  }));
  acme.servers = (acme.servers || []).map((s) => ({
    ...s,
    tools: [],
    tool_count: 0,
  }));
  return payload;
}

const { api } = vi.hoisted(() => ({
  api: { catalog: null },
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: {
        mcp: {
          enabled: true,
          servers: {
            "acme-docs": {
              enabled: true,
              catalog_ref: "acme-docs/acme-mcp@1.2.0",
            },
          },
          virtual_servers: {
            "ops-bundle": {
              title: "Ops Bundle",
              members: ["acme-docs"],
              mode: "direct",
              access: { rules: [{ keys: ["key-ops-1"], allow: ["*"] }] },
            },
          },
        },
      },
      isError: false,
      isPending: false,
    }),
  }),
);

vi.mock("src/sections/gateway/keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      {
        id: "key-ops-1",
        name: "Ops Key",
        keyPrefix: "sk-ops",
        status: "active",
      },
    ],
    isPending: false,
    isError: false,
  }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) => {
      if (url === "/agentcc/mcp/connect/") {
        return { data: { result: { connections: [] } } };
      }
      if (url === "/agentcc/api-keys/") {
        return { data: { result: [] } };
      }
      return { data: api.catalog };
    },
    post: vi.fn(),
    delete: vi.fn(),
  },
  endpoints: {
    gateway: {
      apiKeys: "/agentcc/api-keys/",
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (appId) => `/agentcc/connectors/apps/${appId}/add/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
      mcpConnections: "/agentcc/mcp/connect/",
    },
  },
}));

vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "https://gw.example.com" },
  }),
}));

vi.mock("src/sections/gateway/mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        upstream_oauth: true,
        connector_oauth_callback_v2: true,
        client_oauth: false,
        k2_apps: true,
      },
    },
    isPending: false,
    isError: false,
  }),
}));

vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

describe("IntegrationsSection Universal MCP exposure & honest tool counts", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.catalog = makeCatalogWithUndiscoveredAcme();
  });

  it("reports unknown tools instead of fabricating 12 when a connected app has no discovered tool count", async () => {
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

    await screen.findByTestId("row-acme-docs");
    const openBtn = screen.getByTestId("open-universal-mcp-btn");
    fireEvent.click(openBtn);

    const inventory = await screen.findByTestId("universal-mcp-inventory-pill");
    expect(inventory).toHaveTextContent("1 Workspace apps");
    expect(inventory).toHaveTextContent("unknown tools");
    expect(inventory).not.toHaveTextContent("12 tools");

    const exposure = screen.getByTestId("universal-mcp-exposure-pill");
    expect(exposure).toHaveTextContent("Exposes 0 tools at /mcp");
    expect(exposure).not.toHaveTextContent("12 tools");
  });
});
