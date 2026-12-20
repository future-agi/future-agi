import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";
import noneAdded from "../__fixtures__/catalog-none-added.json";
import connectedCatalog from "../__fixtures__/catalog-acme-connected.json";
import {
  catalogWith,
  slateApp,
  slateProvider,
  SLATE,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";

// Plain words in the drawer: no builder terms on first read (Listed, Catalog
// entry, Vendor status, virtual server, DCR). What an admin may still need
// stays one click away under Advanced. Every key app's form carries the
// provider's "get your key" link when its record has one.
const { api, org } = vi.hoisted(() => ({ api: {}, org: { level: 8 } }));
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
    post: (...args) => api.post(...args),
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
    orgLevel: org.level,
    currentOrganizationId: "org-a",
    selectedOrganization: { id: "org-a" },
  }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const ROOT = `/agentcc/connectors/apps/${SLATE}/oauth/`;
const HOST = "register.slate-auth.example.test";
const clone = (value) => JSON.parse(JSON.stringify(value));
const BUILDER = [
  /Catalog entry/,
  /Vendor status/,
  /set on the app's virtual server/i,
  /\bDCR\b/,
];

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

function serve(catalog, config) {
  api.get = vi.fn(async (url) => ({
    data: url === ROOT ? { result: config } : catalog,
  }));
  api.post = vi.fn(async () => ({
    data: {
      result: { dcr_supported: true, registration_host: HOST, pkce_s256: true },
    },
  }));
}

beforeEach(() => {
  org.level = 8;
  window.history.replaceState({}, "", "/integrations");
});

describe("a key app's drawer", () => {
  it("shows no builder term, and the tier reads in plain words", async () => {
    serve(clone(noneAdded));
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    const drawer = await screen.findByRole("dialog");
    for (const term of BUILDER) expect(drawer.textContent).not.toMatch(term);
    expect(drawer.textContent).not.toMatch(/\bListed\b/);
    expect(within(drawer).getByText("Not reviewed")).toBeVisible();
    expect(drawer.textContent).not.toContain("does not declare");
  });

  it("keeps the technical facts under Advanced, with plain labels", async () => {
    serve(clone(noneAdded));
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Advanced details" }),
    );
    expect(within(drawer).getByText("Catalog reference")).toBeVisible();
    expect(within(drawer).getByText("Server address")).toBeVisible();
  });

  it("shows key guidance without treating the catalog record as a vetted destination", async () => {
    serve(clone(noneAdded));
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: "Continue with API key",
      }),
    );
    expect(
      within(drawer).getByText("Create a key under Settings, API keys."),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("link", {
        name: /(?:Get or replace|How to get) your Acme Docs API key/,
      }),
    ).not.toBeInTheDocument();
  });

  it("says what an app can do when its tools are not listed, and names no virtual server", async () => {
    serve(clone(connectedCatalog));
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    const drawer = await screen.findByRole("dialog");
    for (const term of BUILDER) expect(drawer.textContent).not.toMatch(term);
  });

  it("reveals the virtual server only under Advanced, by the name the MCP page uses", async () => {
    serve(clone(connectedCatalog));
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    const drawer = await screen.findByRole("dialog");
    const advanced = within(drawer).getAllByRole("button", {
      name: "Advanced details",
    });
    for (const button of advanced) await userEvent.click(button);
    expect(within(drawer).getByText("Virtual server")).toBeVisible();
  });
});

describe("the sign-in setup", () => {
  function oauthSetup() {
    const provider = slateProvider({ connect: { configure_oauth: true } });
    provider.account_modes = ["user", "agent"];
    serve(catalogWith(slateApp({ providers: [provider] })), {
      configured: false,
      mode: "per_user",
      registration: "dcr",
      has_secret: false,
      redirect_uri: "https://api.example.test/agentcc/mcp/connect/callback/",
      discovery_url: "https://mcp.slate-mail.example.com/mcp",
    });
  }

  it("offers dynamic registration as 'Register Future AGI with <vendor> automatically'", async () => {
    oauthSetup();
    renderPage();
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Set up sign-in" }),
    );
    expect(
      await within(drawer).findByRole("radio", {
        name: "Register Future AGI with Slate Labs automatically",
      }),
    ).toBeInTheDocument();
    expect(
      within(drawer).queryByRole("radio", {
        name: /Dynamic registration \(DCR\)/,
      }),
    ).toBeNull();
  });

  it("says in one plain sentence what the chosen client means", async () => {
    oauthSetup();
    renderPage();
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Set up sign-in" }),
    );
    await userEvent.click(
      await within(drawer).findByRole("radio", {
        name: "Use your organization's own OAuth app",
      }),
    );
    expect(
      await within(drawer).findByText(
        // SPEC.md:1022: Own-app guidance names the two client fields.
        "Use the Client ID and client secret from the OAuth app your organization creates with Slate Labs.",
      ),
    ).toBeVisible();
    await userEvent.click(
      within(drawer).getByRole("radio", {
        name: "Register Future AGI with Slate Labs automatically",
      }),
    );
    expect(
      within(drawer).getByText(
        // SPEC.md:1023: Automatic review checks discovery; it does not register.
        "Check whether Slate Labs supports automatic registration. Nothing is registered until you confirm.",
      ),
    ).toBeVisible();
  });

  it("gives automatic registration no other name, even under Advanced", async () => {
    oauthSetup();
    renderPage();
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Set up sign-in" }),
    );
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Advanced" }),
    );
    await within(drawer).findByRole("button", { name: "Test discovery" });
    expect(drawer.textContent).not.toMatch(/\bDCR\b/);
    expect(drawer.textContent).not.toMatch(/Dynamic/i);
  });
});
