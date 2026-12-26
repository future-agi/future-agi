import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import {
  catalogWith,
  slateApp,
  slateProvider,
  SLATE,
  SLATE_NAME,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";
import { appTheme, resolvedColour } from "./app-theme";

// Configure OAuth links the vendor's docs and the page where the admin
// creates the vendor's OAuth app. Both are drawn in the link colour in light
// and in dark, never the theme's near-white dark primary.
const { api } = vi.hoisted(() => ({ api: {} }));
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
  },
  endpoints: { gateway: { connectorCatalog: "/agentcc/connectors/catalog/" } },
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
        client_oauth: false,
        k2_apps: false,
      },
    },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    currentOrganizationId: "org-a",
    selectedOrganization: { id: "org-a" },
  }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const ROOT = `/agentcc/connectors/apps/${SLATE}/oauth/`;
const DOCS_LINK = `Open ${SLATE_NAME} docs`;
// The vendor the slateApp fixture lists (vendor.name).
const APP_LINK = "Create your Slate Labs OAuth app";

function catalog() {
  const provider = slateProvider({ connect: { configure_oauth: true } });
  provider.account_modes = ["user", "agent"];
  provider.credential.help_url = "https://developer.example.test/apps/new";
  const app = slateApp({ providers: [provider] });
  app.docs_url = "https://docs.example.test/setup";
  return catalogWith(app);
}

beforeEach(() => {
  window.history.replaceState({}, "", "/integrations");
  const config = {
    configured: false,
    mode: "per_user",
    registration: "dcr",
    has_secret: false,
    redirect_uri: "https://api.example.test/agentcc/mcp/connect/callback/",
    discovery_url: "https://mcp.slate-mail.example.com/mcp",
  };
  const apps = catalog();
  api.get = vi.fn(async (url) => ({
    data: url === ROOT ? { result: config } : apps,
  }));
});

describe.each(["light", "dark"])("Configure OAuth's links in %s", (mode) => {
  it("draws the docs and create-app links in the link colour", async () => {
    const theme = appTheme(mode);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <HelmetProvider>
        <QueryClientProvider client={client}>
          <IntegrationsSection />
        </QueryClientProvider>
      </HelmetProvider>,
      { theme },
    );
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    const setup = screen.queryByRole("button", { name: "Set up sign-in" });
    if (setup) await userEvent.click(setup);
    const section = (
      await screen.findByRole("heading", { name: "Set up sign-in" })
    ).closest("section");

    const colour = resolvedColour(theme.palette.text.link);
    expect(theme.palette.border.control).toMatch(/^#[0-9a-f]{6}$/i);
    for (const name of [DOCS_LINK, APP_LINK]) {
      const link = await within(section).findByRole("link", { name });
      expect(getComputedStyle(link).color).toBe(colour);
    }
  });
});
