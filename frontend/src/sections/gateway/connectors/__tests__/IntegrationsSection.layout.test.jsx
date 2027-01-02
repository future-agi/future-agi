import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import IntegrationsSection from "../IntegrationsSection";
import IntegrationsGrid from "../components/IntegrationsGrid";
import { LAYOUT_STORAGE_KEY } from "./ag-grid-mock";

// The Connectors page opens on its card grid; Grid | List switches to the
// comparison table and back, and the browser keeps the choice.
const { api } = vi.hoisted(() => ({
  api: {
    catalog: null,
    catalogPromise: null,
    myConnections: [],
  },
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
  default: {
    get: async (url) => {
      if (url === "/agentcc/mcp/connect/") {
        return { data: { result: { connections: api.myConnections } } };
      }
      if (api.catalogPromise) return api.catalogPromise;
      return { data: api.catalog };
    },
    post: vi.fn(),
    delete: vi.fn(),
  },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      connectorAdd: (appId) => `/agentcc/connectors/apps/${appId}/add/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
      mcpConnections: "/agentcc/mcp/connect/",
    },
  },
}));
vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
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
        client_oauth: true,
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

beforeEach(() => {
  api.catalog = clone(noneAdded);
  api.catalogPromise = null;
  api.myConnections = [];
  // No saved choice: the page's own default.
  window.localStorage.removeItem(LAYOUT_STORAGE_KEY);
});

describe("the Connectors page layout", () => {
  it("opens on the card grid", async () => {
    renderPage();
    const card = await screen.findByTestId("row-acme-docs");
    expect(card.tagName).toBe("ARTICLE");
    const grid = screen.getByTestId("integrations-grid");
    expect(grid).toHaveAttribute("data-layout", "grid");
    expect(within(grid).queryByTestId("gateway-grid")).toBeNull();
    expect(screen.getByTestId("layout-grid")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByTestId("layout-list")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("switches to the comparison table and back, and remembers the choice", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByTestId("row-acme-docs");

    await user.click(screen.getByTestId("layout-list"));
    const list = screen.getByTestId("integrations-grid");
    expect(list).toHaveAttribute("data-layout", "list");
    expect(within(list).getByTestId("gateway-grid")).toBeTruthy();
    expect(screen.getByTestId("row-acme-docs").tagName).toBe("TR");
    expect(window.localStorage.getItem(LAYOUT_STORAGE_KEY)).toBe("list");

    await user.click(screen.getByTestId("layout-grid"));
    expect(screen.getByTestId("integrations-grid")).toHaveAttribute(
      "data-layout",
      "grid",
    );
    expect(window.localStorage.getItem(LAYOUT_STORAGE_KEY)).toBe("grid");
  });

  it("opens on the saved List choice", async () => {
    window.localStorage.setItem(LAYOUT_STORAGE_KEY, "list");
    renderPage();
    await screen.findByTestId("row-acme-docs");
    expect(screen.getByTestId("integrations-grid")).toHaveAttribute(
      "data-layout",
      "list",
    );
  });
  it("renders discovery strips above the catalog grid and MyConnections/MarketplaceMetricsStrip below with a single primary header action", async () => {
    const user = userEvent.setup();
    const baseApp = noneAdded.results[0];
    const nativeApp = (id, name, ee_category) => ({
      ...clone(baseApp),
      id,
      name,
      ee_category,
      default_provider: `${id}-mcp`,
      providers: [
        {
          ...clone(baseApp.providers[0]),
          id: `${id}-mcp`,
          kind: "rest_openapi",
          catalog_ref: `${id}/${id}-mcp@2026.12.1`,
          tier: "verified",
        },
      ],
    });
    api.catalog = {
      ...clone(noneAdded),
      count: 3,
      results: [
        nativeApp("github", "GitHub", "developer"),
        nativeApp("slack", "Slack", "communication"),
        nativeApp("linear", "Linear", "productivity"),
      ],
    };
    api.myConnections = [
      {
        server_id: "github",
        app_slug: "github",
        status: "active",
        connected: true,
        account_label: "dev@example.test",
      },
    ];

    renderPage();
    await screen.findByTestId("row-github");

    const heroBanner = screen.getByTestId("universal-mcp-hero-banner");
    const searchInput = screen.getByRole("textbox", { name: "Search apps" });
    const popularStrip = screen.getByTestId("popular-connectors-strip");
    const grid = screen.getByTestId("integrations-grid");
    const metricsStrip = screen.getByTestId("connectors-metrics-strip");
    const myConnections = await screen.findByRole("region", {
      name: "Your accounts",
    });

    expect(
      Boolean(
        heroBanner.compareDocumentPosition(searchInput) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(
      Boolean(
        searchInput.compareDocumentPosition(popularStrip) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(
      Boolean(
        popularStrip.compareDocumentPosition(grid) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(
      Boolean(
        grid.compareDocumentPosition(myConnections) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(
      Boolean(
        grid.compareDocumentPosition(metricsStrip) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);

    // Single primary header action + overflow menu for secondary actions.
    expect(screen.getByTestId("open-universal-mcp-btn")).toBeVisible();
    expect(screen.queryByTestId("open-tool-router-btn")).toBeNull();
    expect(
      screen.queryByRole("link", { name: "Custom MCP server" }),
    ).toBeNull();
    expect(
      screen.getByTestId("integrations-page").textContent,
    ).not.toContain("bundle safe toolkits");

    await user.click(screen.getByTestId("connectors-more-actions-btn"));
    expect(
      await screen.findByRole("menuitem", {
        name: "Tool router & Virtual MCP",
      }),
    ).toBeVisible();
    expect(
      screen.getByRole("menuitem", { name: "Custom MCP server" }),
    ).toHaveAttribute("href", "/dashboard/gateway/mcp?tab=servers");
  });

  it("renders ContentSkeleton instead of plain Loading apps text while loading", async () => {
    api.catalogPromise = new Promise(() => {});
    renderPage();

    const loadingStatus = await screen.findByRole("status", {
      name: "Loading apps",
    });
    expect(loadingStatus).toBeVisible();
    expect(
      loadingStatus.querySelectorAll(".MuiSkeleton-root").length,
    ).toBeGreaterThan(0);
    expect(screen.queryByText("Loading apps…")).toBeNull();
  });
});

// A card's footer: the status and the action on one centre line, the
// status's dot kept (a blanket span rule once collapsed it to no height, and
// its empty width pushed the label about 14 px in from the content edge).
describe("a connector card's footer", () => {
  const APP = {
    id: "acme-docs",
    name: "Acme Docs",
    status: "available",
    ee_category: "productivity",
    description: "Docs for Acme.",
  };

  it("says Ready to connect on a native catalog, on one line beside the action", () => {
    render(
      <IntegrationsGrid apps={[APP]} layout="grid" readyLabel onOpen={() => {}} />,
    );
    const footer = screen
      .getByTestId("row-acme-docs")
      .querySelector('[data-col="status"]');
    expect(within(footer).getByText("Ready to connect")).toBeVisible();
    expect(
      within(footer).getByRole("button", { name: "View details for Acme Docs" }),
    ).toBeVisible();
  });

  it("keeps No connection shown off a native catalog", () => {
    render(<IntegrationsGrid apps={[APP]} layout="grid" onOpen={() => {}} />);
    expect(screen.getByText("No connection shown")).toBeVisible();
  });
});
