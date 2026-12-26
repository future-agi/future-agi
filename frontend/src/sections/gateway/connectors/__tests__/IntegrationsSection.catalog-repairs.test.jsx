import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import IntegrationsSection from "../IntegrationsSection";

// Repairs from the staging walk: a connectors-off state on every card and
// drawer, a drawer the address and Back control, held apps with a reason, one
// auth vocabulary, and a search that finds nothing offers a way forward.
const { api, org, config } = vi.hoisted(() => ({
  api: { catalog: null, get: null },
  org: { level: 8 },
  config: { mcp: { enabled: true } },
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { mcp: config.mcp },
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
  useOrganization: () => ({ orgLevel: org.level }),
}));

const clone = (value) => JSON.parse(JSON.stringify(value));
const OFF_LINE = "Connectors are off for this organization.";

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

const search = () => new URLSearchParams(window.location.search);

beforeEach(() => {
  org.level = 8;
  config.mcp = { enabled: true };
  window.history.replaceState({}, "", "/integrations");
  api.catalog = clone(noneAdded);
  api.get = vi.fn(async () => ({ data: api.catalog }));
});

describe("connectors off for the organization", () => {
  beforeEach(() => {
    config.mcp = { enabled: false };
  });

  it("says so once on the page, with no live-looking Connect on any card", async () => {
    renderPage();
    await screen.findAllByTestId(/^row-/);
    expect(screen.getAllByText(OFF_LINE)).toHaveLength(1);
    expect(screen.queryByRole("button", { name: /^Connect / })).toBeNull();
  });

  it("keeps the off notice out of rows with no reported connection", async () => {
    renderPage();
    await screen.findAllByTestId(/^row-/);
    expect(screen.queryAllByText(/Connectors off/i)).toHaveLength(0);
    const row = screen.getByTestId("row-acme-docs");
    expect(within(row).getByText("No connection shown")).toBeVisible();
  });

  it("does not repeat the page's banner in a member's drawer: one callout says an admin connects it", async () => {
    org.level = 3;
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).queryByText(/Connectors are off/)).toBeNull();
    expect(
      within(drawer).getByText("An admin needs to connect this app"),
    ).toBeVisible();
    expect(within(drawer).queryByText(/turn on connectors/)).toBeNull();
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).toBeNull();
    expect(
      within(drawer).queryByText(/Only an organization Owner or Admin/),
    ).toBeNull();
  });

  it("tells the admin how connectors turn on, in the one page banner", async () => {
    renderPage();
    await screen.findAllByTestId(/^row-/);
    expect(screen.getAllByText(OFF_LINE)).toHaveLength(1);
  });

  it("keeps the admin's Connect and turn on connectors path in the drawer", async () => {
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );
    const button = await within(drawer).findByRole("button", {
      name: "Connect and turn on connectors",
    });
    expect(button).toBeDisabled();
    await userEvent.type(
      within(drawer).getByLabelText("API key"),
      "example-key",
    );
    expect(button).toBeEnabled();
  });

  it("shows no such line while connectors are on", async () => {
    config.mcp = { enabled: true };
    renderPage();
    await screen.findAllByTestId(/^row-/);
    expect(screen.queryByText(OFF_LINE)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Connect Acme Docs" }),
    ).toBeVisible();
  });
});

describe("the off line and admin-only controls, by role", () => {
  const ADMIN_OFF =
    "You turn them on when you connect an app with a key, add a sign-in app, or save an app’s OAuth setup here. You do not need to sign in first.";
  const MEMBER_OFF =
    "An admin must turn connectors on. Connecting an app with a key, adding a sign-in app, or saving an app’s OAuth setup in the catalog turns them on.";

  it("tells an admin that connecting an app turns connectors on, with no link elsewhere", async () => {
    config.mcp = { enabled: false };
    renderPage();
    await screen.findAllByTestId(/^row-/);
    const line = screen.getByText(ADMIN_OFF);
    expect(line).toBeVisible();
    expect(screen.queryByText(MEMBER_OFF)).toBeNull();
    expect(within(line).queryByRole("link")).toBeNull();
    expect(screen.queryByRole("link", { name: "the MCP page" })).toBeNull();
  });

  it("tells a member whose connection turns on connectors", async () => {
    org.level = 3;
    config.mcp = { enabled: false };
    renderPage();
    await screen.findAllByTestId(/^row-/);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "An admin must turn connectors on. Connecting an app with a key, adding a sign-in app, or saving an app’s OAuth setup in the catalog turns them on.",
    );
  });

  it("explains how connectors turn on, with no link to a page a member cannot use", async () => {
    org.level = 3;
    config.mcp = { enabled: false };
    renderPage();
    await screen.findAllByTestId(/^row-/);
    const line = screen.getByText(MEMBER_OFF);
    expect(line).toBeVisible();
    expect(screen.getAllByText(/Connectors are off/)).toHaveLength(1);
    expect(screen.queryByText(ADMIN_OFF)).toBeNull();
    expect(within(line).queryByRole("link")).toBeNull();
    expect(screen.queryByRole("link", { name: "the MCP page" })).toBeNull();
  });

  it("shows a member no Custom MCP server action in the header menu", async () => {
    org.level = 3;
    renderPage();
    await screen.findAllByTestId(/^row-/);
    await userEvent.click(screen.getByTestId("connectors-more-actions-btn"));
    expect(
      screen.queryByRole("menuitem", { name: "Custom MCP server" }),
    ).toBeNull();
  });

  it("keeps the admin's Custom MCP server action in the header More actions menu", async () => {
    renderPage();
    await screen.findAllByTestId(/^row-/);
    await userEvent.click(screen.getByTestId("connectors-more-actions-btn"));
    expect(
      screen.getByRole("menuitem", { name: "Custom MCP server" }),
    ).toBeVisible();
  });

  it("offers a member who finds nothing Request this app, not Add a custom MCP server", async () => {
    org.level = 3;
    renderPage();
    await screen.findAllByTestId(/^row-/);
    await userEvent.type(
      screen.getByRole("textbox", { name: "Search apps" }),
      "zzz-no-such-app",
    );
    await screen.findByText("No apps match");
    expect(
      screen.getByRole("link", { name: "Request this app" }),
    ).toBeVisible();
    expect(
      screen.getByText("Clear search", { selector: "button" }),
    ).toBeVisible();
    expect(
      screen.queryByRole("link", { name: "Add a custom MCP server" }),
    ).toBeNull();
    expect(screen.queryByText(/Add its MCP server by its URL/)).toBeNull();
  });

  it("gives a member no custom MCP server link in a held app's drawer", async () => {
    org.level = 3;
    api.catalog.results = [
      {
        ...clone(noneAdded.results[0]),
        id: "plain-held",
        name: "Plain Held",
        status: "coming_soon",
        default_provider: null,
        providers: [],
        servers: [],
        connected: false,
      },
    ];
    api.catalog.count = 1;
    renderPage();
    await userEvent.click(await screen.findByTestId("row-plain-held"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByText("Not available in this release"),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("link", { name: "Use a custom MCP server" }),
    ).toBeNull();
  });
});

describe("the drawer and the address", () => {
  it("opening an app puts it in the address, and Back closes the drawer on the same page", async () => {
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    await screen.findByRole("dialog");
    expect(search().get("app")).toBe("acme-docs");
    window.history.back();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(search().has("app")).toBe(false);
    expect(window.location.pathname).toBe("/integrations");
    expect(screen.getByTestId("row-acme-docs")).toBeVisible();
  });

  it("a link with ?app= reopens the drawer, and closing it clears the address", async () => {
    window.history.replaceState({}, "", "/integrations?app=bolt-crm");
    renderPage();
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("Bolt CRM")).toBeVisible();
    await userEvent.click(
      within(drawer).getByRole("button", { name: /close/i }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(search().has("app")).toBe(false);
    expect(window.location.pathname).toBe("/integrations");
  });

  it("closing a drawer opened from the page returns to the page's own address", async () => {
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      within(drawer).getByRole("button", { name: /close/i }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(search().has("app")).toBe(false);
  });
});

describe("held apps", () => {
  const held = (id, name, provider) => ({
    ...clone(noneAdded.results[0]),
    id,
    name,
    status: "coming_soon",
    default_provider: null,
    providers: provider ? [provider] : [],
    servers: [],
    connected: false,
  });
  const microsoftProvider = () => ({
    ...clone(noneAdded.results[0].providers[0]),
    id: "futureagi-rest",
    credential: { mode: "per_user", kind: "oauth" },
    connect: {
      served: false,
      state: "unavailable",
      reason: "microsoft_coming_soon",
    },
  });
  const MICROSOFT_REASON =
    "Microsoft sign-in is not open in this deployment yet.";
  const GENERIC_REASON = "This app's connection is not finished yet.";

  beforeEach(() => {
    api.catalog.results = [
      held("microsoft-excel", "Microsoft Excel", microsoftProvider()),
      held("plain-held", "Plain Held", null),
    ];
    api.catalog.count = 2;
  });

  it("shows the release hold with a plain reason on the row, and never a code", async () => {
    renderPage();
    const row = await screen.findByTestId("row-microsoft-excel");
    expect(
      within(row).getByText("Not available in this release"),
    ).toBeVisible();
    expect(within(row).getByText(MICROSOFT_REASON)).toBeVisible();
    expect(row.textContent).not.toMatch(/microsoft_coming_soon|_/);
    const plain = screen.getByTestId("row-plain-held");
    expect(within(plain).getByText(GENERIC_REASON)).toBeVisible();
  });

  it("gives a Microsoft app the Microsoft reason though its card carries no code", async () => {
    api.catalog.results = [
      {
        ...held("microsoft-teams", "Microsoft Teams", null),
        group: "microsoft",
      },
    ];
    api.catalog.count = 1;
    renderPage();
    const row = await screen.findByTestId("row-microsoft-teams");
    expect(within(row).getByText(MICROSOFT_REASON)).toBeVisible();
  });

  it("shows the app-specific reason in the drawer without Connect", async () => {
    renderPage();
    await userEvent.click(await screen.findByTestId("row-microsoft-excel"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByText("Not available in this release"),
    ).toBeVisible();
    expect(
      within(drawer).getByText(
        `Microsoft sign-in for ${api.catalog.results.find((app) => app.id === "microsoft-excel").name} is not open in this deployment yet.`,
      ),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).toBeNull();
    expect(
      within(drawer).queryByRole("button", { name: /Sign in|Save key/ }),
    ).toBeNull();
  });
});

describe("search and filter wording", () => {
  it("a search with no match offers Request this app by email and Add a custom MCP server", async () => {
    renderPage();
    await screen.findAllByTestId(/^row-/);
    await userEvent.type(
      screen.getByRole("textbox", { name: "Search apps" }),
      "zzz-no-such-app",
    );
    await screen.findByText("No apps match");
    const request = screen.getByRole("link", { name: "Request this app" });
    expect(request.getAttribute("href")).toMatch(
      /^mailto:support@futureagi\.com\?/,
    );
    expect(decodeURIComponent(request.getAttribute("href"))).toContain(
      "zzz-no-such-app",
    );
    expect(
      screen.getByRole("link", { name: "Add a custom MCP server" }),
    ).toBeVisible();
    expect(
      screen.getByText("Clear search", { selector: "button" }),
    ).toBeVisible();
  });

  it("calls every key an API key and every sign-in Sign in, in the filter, the rows and the drawer", async () => {
    renderPage();
    const row = await screen.findByTestId("row-bolt-crm");
    expect(within(row).getByText("API key")).toBeVisible();
    expect(within(row).queryByText(/Token|bearer/i)).toBeNull();
    await userEvent.click(screen.getByRole("combobox", { name: "Auth" }));
    const options = within(await screen.findByRole("listbox"))
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(options).toEqual(expect.arrayContaining(["Any", "API key"]));
    expect(options.some((text) => /Token|Sign-in/.test(text))).toBe(false);
    await userEvent.keyboard("{Escape}");
    await userEvent.click(row);
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("Auth")).toBeVisible();
    expect(within(drawer).getAllByText("API key").length).toBeGreaterThan(0);
  });
});
