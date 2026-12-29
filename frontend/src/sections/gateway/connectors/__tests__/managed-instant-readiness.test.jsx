import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";

import AppDetailDrawer from "../components/AppDetailDrawer";
import { connectableApps, isManagedInstantApp } from "../catalog-model";
import { catalogReadiness } from "../readiness-cutover";
import { releaseFeatures } from "../../mcp/hooks/useMCPReleaseFeatures";

const { api, status } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  status: { current: {} },
}));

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
  default: api,
  endpoints: {
    gateway: {
      connectorAdd: (id) => `/agentcc/connectors/apps/${id}/add/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
      connectorOAuthClients: "/agentcc/connectors/oauth-clients/",
      connectorOAuthClient: (id) => `/agentcc/connectors/oauth-clients/${id}/`,
    },
  },
}));
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  HOST_API: "https://api.example.test",
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "admin-test" },
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-managed-readiness" }),
}));
vi.mock("../../mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => status.current,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

function buildManagedCatalogApp({ ready, includeApiKeyFallback = true }) {
  const managedProvider = {
    id: "managed",
    catalog_ref: "tavily/managed@1.0.0",
    url_template: "https://mcp.tavily.com/mcp/",
    managed_ready: ready,
    credential: {
      mode: "none",
      kind: "managed_vendor",
      label: "Managed by Future AGI",
      managed_by: "futureagi",
      billing_model: "managed_mcp_credits",
      managed_by_platform: true,
      managed_ready: ready,
    },
    connect: ready
      ? { served: true, state: "ready" }
      : {
          served: false,
          state: "unavailable",
          reason: "managed_vendor_key_not_configured",
        },
    account_modes: ["agent"],
  };
  const apiKeyProvider = {
    id: "api-key",
    catalog_ref: "tavily/api-key@1.0.1",
    url_template: "https://mcp.tavily.com/mcp/",
    credential: {
      mode: "shared",
      kind: "api_key",
      label: "API key",
    },
    account_modes: ["agent"],
  };
  const providers = includeApiKeyFallback
    ? ready
      ? [managedProvider, apiKeyProvider]
      : [apiKeyProvider, managedProvider]
    : [managedProvider];
  return {
    id: "tavily",
    name: "Tavily",
    description: "Web search for agents.",
    default_provider: ready
      ? "managed"
      : includeApiKeyFallback
        ? "api-key"
        : null,
    supports_managed_instant: ready,
    ...(ready || includeApiKeyFallback
      ? {}
      : {
          status: "coming_soon",
          unavailable_reason: "managed_vendor_key_not_configured",
        }),
    providers,
    servers: [],
  };
}

let client;

function renderDrawer(app) {
  return render(
    <QueryClientProvider client={client}>
      <AppDetailDrawer
        app={app}
        readiness={catalogReadiness(app, {
          catalogCurrent: true,
          switchState: "on",
        })}
        gatewayId="gw-test"
        canManage
        canConnect={releaseFeatures(status.current).catalogConnect}
        upstreamOAuth
        onClose={() => {}}
        onCategory={() => {}}
      />
    </QueryClientProvider>,
  );
}

describe("managed instant connector catalog readiness", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    api.get.mockResolvedValue({ data: { results: [] } });
    api.post.mockResolvedValue({ data: { result: {} } });
    api.delete.mockResolvedValue({ data: { result: {} } });
    status.current = {
      data: {
        enabled: true,
        features: {
          catalog: true,
          credential_vault: true,
          virtual_servers: true,
          managed_connectors: true,
        },
      },
      isPending: false,
      isError: false,
    };
    client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
  });

  afterEach(() => {
    cleanup();
    client.clear();
  });

  it("renders 'Enable instantly' when backend emits managed_vendor credential with managed_ready=true", () => {
    const raw = buildManagedCatalogApp({ ready: true });
    const [app] = connectableApps([raw], {
      upstreamOAuth: true,
      managedInstantEnabled: true,
    });

    expect(isManagedInstantApp(app)).toBe(true);
    expect(app.default_provider).toBe("managed");
    expect(app.providers[0].id).toBe("managed");

    renderDrawer(app);
    expect(
      screen.getByRole("button", { name: "Enable instantly" }),
    ).toBeInTheDocument();
  });

  it("does not render 'Enable instantly' when managed_ready=false (missing key) and falls back to API key", () => {
    const raw = buildManagedCatalogApp({
      ready: false,
      includeApiKeyFallback: true,
    });
    const [app] = connectableApps([raw], {
      upstreamOAuth: true,
      managedInstantEnabled: true,
    });

    expect(isManagedInstantApp(app)).toBe(false);
    expect(app.default_provider).toBe("api-key");
    expect(app.providers.map((p) => p.id)).toEqual(["api-key"]);

    renderDrawer(app);
    expect(
      screen.queryByRole("button", { name: "Enable instantly" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Continue with API key" }),
    ).toBeInTheDocument();
  });

  it("does not render 'Enable instantly' for a managed-only app when managed_ready=false", () => {
    const raw = buildManagedCatalogApp({
      ready: false,
      includeApiKeyFallback: false,
    });
    const [app] = connectableApps([raw], {
      upstreamOAuth: true,
      managedInstantEnabled: true,
    });

    expect(isManagedInstantApp(app)).toBe(false);
    expect(app.status).toBe("coming_soon");
    expect(app.providers).toEqual([]);

    renderDrawer(app);
    expect(
      screen.queryByRole("button", { name: "Enable instantly" }),
    ).not.toBeInTheDocument();
  });
});
