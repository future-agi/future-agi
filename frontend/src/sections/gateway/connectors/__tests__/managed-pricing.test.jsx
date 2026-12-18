import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";

import * as managedPricingModule from "../managed-pricing";
import {
  formatManagedPrice,
  MANAGED_PRICE_UNAVAILABLE_LABEL,
  resolveManagedPricing,
} from "../managed-pricing";
import IntegrationsGrid from "../components/IntegrationsGrid";
import AppDetailDrawer from "../components/AppDetailDrawer";
import ConnectForm from "../components/ConnectForm";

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
  useOrganization: () => ({ currentOrganizationId: "org-managed-pricing" }),
}));
vi.mock("../../mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => status.current,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

function makeManagedApp({ withPricing = false } = {}) {
  const managedPricing = withPricing
    ? { unit: "search", billed_usd_per_unit: "0.006", free_on_failure: true }
    : undefined;
  return {
    id: "exa",
    slug: "exa",
    name: "Exa",
    ee_category: "search",
    description: "Neural web search",
    default_provider: "managed",
    supports_managed_instant: true,
    auth_modes: ["managed_vendor"],
    ...(managedPricing ? { managed_pricing: managedPricing } : {}),
    providers: [
      {
        id: "managed",
        catalog_ref: "exa/managed@1.0.0",
        url_template: "https://mcp.exa.ai/mcp",
        managed_ready: true,
        ...(managedPricing ? { managed_pricing: managedPricing } : {}),
        credential: {
          mode: "none",
          kind: "managed_vendor",
          label: "Managed by Future AGI",
          managed_by: "futureagi",
          managed_by_platform: true,
          managed_ready: true,
        },
        connect: { served: true, state: "ready" },
        account_modes: ["agent"],
      },
    ],
    servers: [],
  };
}

let client;

describe("managed connector pricing", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.matchMedia = vi.fn().mockImplementation((query) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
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
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
  });

  afterEach(() => {
    cleanup();
    client.clear();
  });

  it("contains no hardcoded client-side rate table and resolves only API pricing", () => {
    expect(managedPricingModule.INSTANT_MANAGED_RATES).toBeUndefined();
    expect(managedPricingModule.enrichFallbackCatalogApp).toBeUndefined();

    for (const slug of [
      "exa",
      "parallel-search",
      "firecrawl",
      "tavily",
      "browserbase",
    ]) {
      const appNoRate = {
        ...makeManagedApp({ withPricing: false }),
        id: slug,
        slug,
      };
      expect(
        resolveManagedPricing(appNoRate, appNoRate.providers[0]),
      ).toBeNull();
    }
    expect(formatManagedPrice(null)).toBeNull();

    const appWithRate = makeManagedApp({ withPricing: true });
    const resolved = resolveManagedPricing(
      appWithRate,
      appWithRate.providers[0],
    );
    expect(resolved).toEqual({
      unit: "search",
      billed_usd_per_unit: "0.006",
      free_on_failure: true,
    });
    expect(formatManagedPrice(resolved)).toBe("$0.006 / search");
  });

  it("renders Price unavailable in IntegrationsGrid when backend omits managed_pricing", () => {
    const appNoRate = makeManagedApp({ withPricing: false });
    render(
      <QueryClientProvider client={client}>
        <IntegrationsGrid
          apps={[appNoRate]}
          layout="grid"
          canConnect
          onOpen={vi.fn()}
          onOpenUsage={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.getByText(MANAGED_PRICE_UNAVAILABLE_LABEL),
    ).toBeInTheDocument();
  });

  it("renders API managed price in IntegrationsGrid when backend supplies managed_pricing", () => {
    const appWithRate = makeManagedApp({ withPricing: true });
    render(
      <QueryClientProvider client={client}>
        <IntegrationsGrid
          apps={[appWithRate]}
          layout="grid"
          canConnect
          onOpen={vi.fn()}
          onOpenUsage={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.getByText("$0.006 / search")).toBeInTheDocument();
    expect(screen.getByText("Free on failure")).toBeInTheDocument();
  });

  it("renders Price unavailable in AppDetailDrawer when backend omits managed_pricing", () => {
    const appNoRate = makeManagedApp({ withPricing: false });
    render(
      <QueryClientProvider client={client}>
        <AppDetailDrawer
          app={appNoRate}
          gatewayId="gw-test"
          canManage
          canConnect
          onClose={vi.fn()}
          onCategory={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("drawer-managed-pricing")).toHaveTextContent(
      MANAGED_PRICE_UNAVAILABLE_LABEL,
    );
  });

  it("renders API managed price in AppDetailDrawer when backend supplies managed_pricing", () => {
    const appWithRate = makeManagedApp({ withPricing: true });
    render(
      <QueryClientProvider client={client}>
        <AppDetailDrawer
          app={appWithRate}
          gatewayId="gw-test"
          canManage
          canConnect
          onClose={vi.fn()}
          onCategory={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("drawer-managed-pricing")).toHaveTextContent(
      "$0.006 / search",
    );
  });

  it("renders Price unavailable in ConnectForm when backend omits managed_pricing and formats API pricing when present", () => {
    const appNoRate = makeManagedApp({ withPricing: false });
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <ConnectForm
          gatewayId="gw-test"
          app={appNoRate}
          provider={appNoRate.providers[0]}
          providers={appNoRate.providers}
          onProvider={vi.fn()}
          mcp={{ enabled: true }}
          onDone={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("managed-price-badge")).toHaveTextContent(
      MANAGED_PRICE_UNAVAILABLE_LABEL,
    );

    const appWithRate = makeManagedApp({ withPricing: true });
    rerender(
      <QueryClientProvider client={client}>
        <ConnectForm
          gatewayId="gw-test"
          app={appWithRate}
          provider={appWithRate.providers[0]}
          providers={appWithRate.providers}
          onProvider={vi.fn()}
          mcp={{ enabled: true }}
          onDone={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("managed-price-badge")).toHaveTextContent(
      "$0.006 / search",
    );
    expect(
      screen.getByTestId("managed-free-on-failure-badge"),
    ).toHaveTextContent("Free on failure");
  });
});
