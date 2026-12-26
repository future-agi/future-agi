// "Connect via MCP" on a self-hosted install with no public gateway address:
// it shows the address worked out from this page, or says that none is
// configured, and how many tools a server added by hand serves.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import acmeConnected from "../__fixtures__/catalog-acme-connected.json";
import IntegrationsSection from "../IntegrationsSection";

const { state } = vi.hoisted(() => ({
  state: { servers: [], mcp: {}, baseUrl: "" },
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { mcp: state.mcp },
      isError: false,
      isPending: false,
    }),
  }),
);
vi.mock("src/sections/gateway/keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      {
        id: "row-1",
        gatewayKeyId: "key_orders",
        name: "Orders key",
        keyPrefix: "sk-ord",
        status: "active",
      },
    ],
    isPending: false,
    isError: false,
  }),
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) =>
      url === "/agentcc/mcp/connect/"
        ? { data: { result: { connections: [] } } }
        : { data: acmeConnected },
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
    gatewayId: "default",
    gateway: { id: "default", baseUrl: state.baseUrl },
    hosted: false,
    deploymentModeConfirmed: true,
  }),
}));
vi.mock("src/sections/gateway/mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      servers: state.servers,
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
  useOrganization: () => ({ orgLevel: 15 }),
}));

// The saved settings as the config read returns them for a server added on
// the Servers tab and a virtual server created for one key.
const ORDERS_MCP = {
  enabled: true,
  servers: { orders: { url: "http://orders:9000/mcp", transport: "http" } },
  virtual_servers: {
    "orders-vs": {
      title: "Orders",
      description: null,
      members: ["orders"],
      naming: "prefixed",
      tools: null,
      access: { keys: ["key_orders"], agents: null, default_for_org: null },
    },
  },
};

async function openDialog() {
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
  fireEvent.click(screen.getByTestId("open-universal-mcp-btn"));
  return screen.findByTestId("universal-mcp-exposure-pill");
}

const chooseKey = () =>
  fireEvent.change(screen.getByTestId("universal-mcp-key-select"), {
    target: { value: "key_orders" },
  });

describe("Connect via MCP on a self-hosted install", () => {
  beforeEach(() => {
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
    // base_url as _build_virtual_gateway (agentcc/views/gateway.py) sends it
    // with no AGENTCC_GATEWAY_PUBLIC_URL: the internal address and /v1.
    state.baseUrl = "http://localhost:8090/v1";
    state.mcp = ORDERS_MCP;
    // A row of mcp-status (_live_row, agentcc/services/gateway_admin/mcp.py).
    state.servers = [
      {
        id: "orders",
        status: "configured",
        server_id: "orders",
        era: "auto",
        transport: "http",
        healthy: true,
        tool_count: 2,
      },
    ];
  });
  afterEach(() => vi.unstubAllGlobals());

  it("shows the address this browser reaches the gateway at, ready to copy", async () => {
    await openDialog();

    expect(screen.getByTestId("universal-mcp-url")).toHaveTextContent(
      "http://localhost:28090/mcp",
    );
    expect(screen.getByTestId("copy-universal-mcp-url-btn")).toBeEnabled();
    expect(
      screen.queryByTestId("universal-mcp-placeholder-notice"),
    ).not.toBeInTheDocument();
  });

  it("says that no address is configured when none can be worked out", async () => {
    // An install that publishes no gateway port, such as the Helm chart.
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", {});
    state.baseUrl = "http://agentcc-gateway:8080/v1";
    await openDialog();

    expect(screen.getByTestId("universal-mcp-url")).toHaveTextContent(
      "https://YOUR_GATEWAY_URL/mcp",
    );
    expect(screen.getByTestId("copy-universal-mcp-url-btn")).toBeDisabled();
    expect(
      screen.getByTestId("universal-mcp-placeholder-notice"),
    ).toBeInTheDocument();
  });

  it("counts the tools of a server added by hand, for the key that reaches them", async () => {
    const exposure = await openDialog();

    // No default virtual server, and the access default is deny.
    expect(exposure).toHaveTextContent("Exposes 0 tools at /mcp");
    chooseKey();
    expect(exposure).toHaveTextContent(
      "Exposes 2 tools at /mcp via orders-vs (key-bound)",
    );
  });

  it("keeps a count the gateway did not give unknown", async () => {
    // A per-person server's row, or one of a gateway that did not answer.
    state.servers = [{ id: "orders", status: "configured" }];
    const exposure = await openDialog();

    chooseKey();
    expect(exposure).toHaveTextContent(
      "Exposes unknown tools at /mcp via orders-vs (key-bound)",
    );
  });
});
