import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

import IntegrationsSection from "../IntegrationsSection";

const { api } = vi.hoisted(() => ({
  api: { catalog: null },
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { version: 7, mcp: { enabled: true } },
      isError: false,
      isPending: false,
    }),
  }),
);

vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) => {
      if (url === "/agentcc/connectors/catalog/") {
        return { data: api.catalog };
      }
      if (url === "/agentcc/mcp/credentials/") {
        return { data: { results: [] } };
      }
      return { data: {} };
    },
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
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        upstream_oauth: true,
        client_oauth: true,
        k2_apps: true,
      },
      reason: null,
    },
    isPending: false,
    isError: false,
  }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    currentOrganizationId: "org-variant-1",
  }),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

function renderCatalog(route = "/dashboard/gateway/connectors") {
  window.history.replaceState({}, "", route);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
    { route },
  );
}

describe("Marketplace vendor variant grouping and header counts", () => {
  beforeEach(() => {
    window.localStorage.clear();
    api.catalog = {
      results: [
        {
          id: "grafana-local",
          name: "Grafana Local",
          description: "Local Grafana stdio MCP setup.",
          vendor: { name: "Grafana Labs", domains: ["grafana.com"] },
          ee_category: "developer",
          categories: ["developer"],
          status: "coming_soon",
          local_only: true,
          auth_kind: null,
          providers: [],
          servers: [],
        },
        {
          id: "grafana",
          name: "Grafana Cloud",
          description: "Dashboards and observability in Grafana Cloud.",
          vendor: { name: "Grafana Labs", domains: ["grafana.com"] },
          ee_category: "developer",
          categories: ["developer"],
          status: "available",
          default_provider: "grafana-cloud-mcp",
          providers: [
            {
              id: "grafana-cloud-mcp",
              catalog_ref: "grafana/grafana-cloud-mcp@2026.12.1",
              kind: "vendor_mcp",
              tier: "listed",
              url_template: "https://mcp.grafana.com/mcp",
              credential: {
                kind: "api_key",
                mode: "shared",
                header_name: "Authorization",
              },
              connect: { served: true },
              tools: [{ name: "query_promql" }],
            },
          ],
          servers: [],
        },
        {
          id: "linear",
          name: "Linear",
          description: "Track issues in Linear.",
          vendor: { name: "Linear", domains: ["linear.app"] },
          ee_category: "productivity",
          categories: ["productivity"],
          status: "coming_soon",
          unavailable_reason: "rest_runtime_not_configured",
          providers: [],
          servers: [],
        },
        {
          id: "linear_mcp",
          name: "Linear MCP",
          description: "Remote MCP for Linear.",
          vendor: { name: "Linear", domains: ["linear.app"] },
          ee_category: "productivity",
          categories: ["productivity"],
          status: "available",
          default_provider: "linear-hosted-mcp",
          providers: [
            {
              id: "linear-hosted-mcp",
              kind: "vendor_mcp",
              tier: "listed",
              url_template: "https://mcp.linear.app/mcp",
              credential: {
                kind: "api_key",
                mode: "shared",
                header_name: "Authorization",
              },
              connect: { served: true },
              tools: [{ name: "list_issues" }],
            },
          ],
          servers: [],
        },
        {
          id: "slack",
          name: "Slack",
          description: "Team messaging.",
          vendor: { name: "Slack", domains: ["slack.com"] },
          ee_category: "communication",
          categories: ["communication"],
          status: "available",
          default_provider: "slack-key",
          providers: [
            {
              id: "slack-key",
              tier: "verified",
              url_template: "https://slack.com/api",
              credential: {
                kind: "api_key",
                mode: "shared",
                header_name: "Authorization",
              },
              connect: { served: true },
              tools: [{ name: "post_message" }],
            },
          ],
          servers: [],
        },
      ],
    };
  });

  it("shows separate unique-app and connection-method counts once, in the metric strip, and groups Grafana variants into one ready-first card on search", async () => {
    renderCatalog();

    await screen.findByTestId("row-grafana");

    // The counts show once: in the metric strip, not again in the subtitle.
    const header = screen.getByTestId("integrations-page");
    expect(header).not.toHaveTextContent("unique apps");

    const metricsStrip = screen.getByTestId("connectors-metrics-strip");
    const metric = (label) =>
      within(metricsStrip).getByText(label).closest("dt").nextElementSibling;
    expect(metric("Apps")).toHaveTextContent("3");
    expect(metric("Connection methods")).toHaveTextContent("5");
    expect(metricsStrip).toHaveTextContent("3 ready");

    const searchInput = screen.getByRole("textbox", { name: "Search apps" });
    await userEvent.type(searchInput, "Grafana");

    await waitFor(() => {
      const cards = screen.getAllByTestId(/^row-/);
      expect(cards).toHaveLength(1);
    });

    const grafanaCard = screen.getByTestId("row-grafana");
    const methodList = within(grafanaCard).getByTestId(
      "card-connection-methods-grafana",
    );
    const items = within(methodList).getAllByTestId(/^card-method-/);
    expect(items.map((el) => el.getAttribute("data-testid"))).toEqual([
      "card-method-grafana",
      "card-method-grafana-local",
    ]);
    expect(items[0]).toHaveTextContent("Grafana Cloud");
    expect(items[0]).toHaveTextContent("Ready");
    expect(items[1]).toHaveTextContent("Grafana Local");
    expect(items[1]).toHaveTextContent("Unavailable");

    await userEvent.click(
      within(grafanaCard).getByRole("button", { name: /Grafana Cloud/i }),
    );

    const drawerMethods = await screen.findByTestId(
      "drawer-connection-methods",
    );
    const drawerItems = within(drawerMethods).getAllByTestId(
      /^drawer-connection-method-/,
    );
    expect(drawerItems.map((el) => el.getAttribute("data-testid"))).toEqual([
      "drawer-connection-method-grafana",
      "drawer-connection-method-grafana-local",
    ]);
    expect(drawerItems[0]).toHaveTextContent(/Hosted MCP/i);
    expect(drawerItems[1]).toHaveTextContent(/local setup/i);
  });

  it("opens the grouped app drawer when deep-linked by a variant slug (?app=linear_mcp)", async () => {
    renderCatalog("/dashboard/gateway/connectors?app=linear_mcp");

    const drawerMethods = await screen.findByTestId(
      "drawer-connection-methods",
    );
    expect(drawerMethods).toHaveTextContent("Linear MCP");
    expect(drawerMethods).toHaveTextContent("Linear");
    expect(drawerMethods).toHaveTextContent(/connectors runtime/i);
  });
});
