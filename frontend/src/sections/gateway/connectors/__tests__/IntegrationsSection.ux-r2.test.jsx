import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import connected from "../__fixtures__/catalog-acme-connected.json";
import { NOT_IN_RELEASE_SHORT } from "src/components/NotInRelease/notInRelease";
import { CUSTOM_SERVER_HREF } from "../links";
import IntegrationsSection from "../IntegrationsSection";
import { seedAppliedReadiness } from "../__fixtures__/applied-readiness";

// The catalog page as an Owner or Admin reads it: how a connected app's
// drawer lets them try a tool, what its headings and badges say, how a row
// reads on a narrow screen, and what a held app offers instead.
const { api, narrow } = vi.hoisted(() => ({
  api: { catalog: null },
  narrow: { on: false },
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { version: 1, mcp: { enabled: true } },
      isError: false,
      isPending: false,
    }),
  }),
);
vi.mock("src/utils/axios", () => ({
  default: {
    get: async () => ({ data: api.catalog }),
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
        connector_oauth_callback_v2: true,
        client_oauth: true,
        k2_apps: true,
      },
    },
    isPending: false,
    isError: false,
  }),
  useMCPTools: () => ({
    data: [
      {
        name: "acme-docs__search_pages",
        server_id: "acme-docs",
        title: "Search pages",
        input_schema: {
          type: "object",
          properties: { query: { type: "string" } },
        },
      },
    ],
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useTestMCPTool: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    currentOrganizationId: "org-fixture",
  }),
}));
vi.mock("@mui/material/useMediaQuery", () => ({
  default: () => narrow.on,
}));

const clone = (value) => JSON.parse(JSON.stringify(value));

function renderPage(appliedApp) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  if (appliedApp)
    seedAppliedReadiness(client, appliedApp, {
      orgId: "org-fixture",
      version: 1,
    });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

async function openApp(appId) {
  await userEvent.click(await screen.findByTestId(`row-${appId}`));
  return screen.findByRole("dialog");
}

const held = () => ({
  ...clone(noneAdded.results[0]),
  id: "microsoft-teams",
  name: "Microsoft Teams",
  group: "microsoft",
  status: "coming_soon",
  default_provider: null,
  providers: [],
  servers: [],
  connected: false,
});

beforeEach(() => {
  window.history.replaceState({}, "", "/integrations");
  narrow.on = false;
  api.catalog = clone(noneAdded);
});

describe("a connected app's drawer", () => {
  beforeEach(() => {
    api.catalog = clone(connected);
  });

  it("lets an admin try a tool without leaving the drawer", async () => {
    renderPage(api.catalog.results.find(({ id }) => id === "acme-docs"));
    const drawer = await openApp("acme-docs");
    const section = within(drawer).getByRole("region", { name: "Try a tool" });
    await userEvent.click(
      within(section).getByRole("button", { name: "Try a tool" }),
    );
    // The tool by its title, not its prefixed name; a form, not raw JSON.
    expect(within(section).getByText("Search pages")).toBeTruthy();
    expect(within(section).queryByText("acme-docs__search_pages")).toBeNull();
    expect(within(section).getByLabelText("query")).toBeTruthy();
    expect(within(section).getByRole("button", { name: "Run" })).toBeEnabled();
    const handoff = new URL(
      within(section).getByRole("link", { name: "Open in MCP tools" }).href,
    );
    expect(handoff.searchParams.get("from")).toBe("acme-docs");
    expect(handoff.searchParams.has("fromName")).toBe(false);
  });

  it("names the tools on the connection, not as not live", async () => {
    renderPage(api.catalog.results.find(({ id }) => id === "acme-docs"));
    const drawer = await openApp("acme-docs");
    expect(within(drawer).queryByText(/not live/)).toBeNull();
  });

  it("leaves no orphaned line about how the key is sent once connected", async () => {
    renderPage(api.catalog.results.find(({ id }) => id === "acme-docs"));
    const drawer = await openApp("acme-docs");
    expect(within(drawer).queryByText(/^Sent (as|in)/)).toBeNull();
  });
});

describe("an app that is not connected", () => {
  it("offers no tool to try", async () => {
    renderPage();
    const drawer = await openApp("acme-docs");
    expect(
      within(drawer).queryByRole("region", { name: "Try a tool" }),
    ).toBeNull();
  });

  it("calls the tier a badge and says what it means on hover", async () => {
    renderPage();
    const drawer = await openApp("acme-docs");
    const badge = within(drawer).getByText("Not reviewed");
    expect(within(drawer).queryByText(/^Tier/)).toBeNull();
    await userEvent.hover(badge);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Future AGI has not reviewed how this app works with agents. This label does not stop you from connecting. Check what its tools can do before you connect.",
    );
  });

  it("does not label unvetted metadata as the provider's key page", async () => {
    renderPage();
    const drawer = await openApp("acme-docs");
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Continue with API key" }),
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
});

describe("the rows on a narrow screen", () => {
  it("say how each app connects under its name, with no Auth column", async () => {
    narrow.on = true;
    renderPage();
    const row = await screen.findByTestId("row-acme-docs");
    expect(row).toBe(screen.getAllByRole("listitem")[0]);
    expect(within(row).getByText("Auth: API key")).toBeTruthy();
    expect(row.querySelector('[data-col="auth"]')).toBeNull();
  });

  it("keep the description line under the name on a wide screen", async () => {
    renderPage();
    const row = await screen.findByTestId("row-acme-docs");
    const app = row.querySelector('[data-col="app"]');
    expect(within(app).queryByText("API key")).toBeNull();
    expect(row.querySelector('[data-col="auth"]').textContent).toBe("API key");
  });
});

describe("an app held as not available in this release", () => {
  beforeEach(() => {
    api.catalog = clone(noneAdded);
    api.catalog.results.push(held());
  });

  it("reads Not available in this release and a plain reason, not N/A, and has no empty cells", async () => {
    renderPage();
    const row = await screen.findByTestId("row-microsoft-teams");
    expect(within(row).getByText("Not available in this release")).toBeTruthy();
    expect(
      within(row).getByText(
        "Microsoft sign-in is not open in this deployment yet.",
      ),
    ).toBeTruthy();
    expect(within(row).queryByText("Coming soon")).toBeNull();
    expect(within(row).queryByText(NOT_IN_RELEASE_SHORT)).toBeNull();
    // Auth and Tier are one cell that says what to do; Status stays.
    for (const col of ["tier", "tools"]) {
      expect(row.querySelector(`[data-col="${col}"]`)).toBeNull();
    }
    expect(
      within(row.querySelector('[data-col="status"]')).getByText(
        "Not available in this release",
      ),
    ).toBeTruthy();
    expect(
      within(row).getByRole("link", { name: "Use a custom MCP server" }),
    ).toHaveAttribute("href", CUSTOM_SERVER_HREF);
  });

  it("offers the same next step in its drawer, with no way to connect it", async () => {
    renderPage();
    const drawer = await openApp("microsoft-teams");
    expect(
      within(drawer).getByRole("link", { name: "Use a custom MCP server" }),
    ).toHaveAttribute("href", CUSTOM_SERVER_HREF);
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).toBeNull();
    expect(
      within(drawer).queryByRole("button", { name: /Sign in|Save key/ }),
    ).toBeNull();
    expect(within(drawer).queryByLabelText("API key")).toBeNull();
  });
});
