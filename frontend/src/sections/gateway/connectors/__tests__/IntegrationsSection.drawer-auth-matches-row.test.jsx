import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import IntegrationsSection from "../IntegrationsSection";

// The drawer's Details > Auth says how an app connects in the same words as
// its row's Auth column: an app that takes an API key or a sign-in says both,
// in its connect form's order, and an added app says the one way it was added.
const { api } = vi.hoisted(() => ({ api: { catalog: null } }));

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
    get: vi.fn(async () => ({ data: api.catalog })),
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
  useOrganization: () => ({ orgLevel: 8 }),
}));

const clone = (value) => JSON.parse(JSON.stringify(value));

const keyCard = {
  id: "quill-key",
  catalog_ref: "quill/quill-key@1.0.0",
  url_template: "https://mcp.quill.example.com/mcp",
  tier: "listed",
  lifecycle: "active",
  transport: "http",
  account_modes: ["agent"],
  credential: {
    mode: "shared",
    kind: "api_key",
    in: "header",
    name: "X-Quill-Key",
    header_name: "X-Quill-Key",
    label: "API key",
  },
  tools: [],
};
const signInCard = {
  id: "quill-mcp",
  catalog_ref: "quill/quill-mcp@1.0.0",
  url_template: "https://mcp.quill.example.com/oauth/mcp",
  tier: "listed",
  lifecycle: "active",
  transport: "http",
  account_modes: ["user"],
  credential: { mode: "per_user", kind: "oauth", label: "OAuth account" },
  connect: { served: true },
  tools: [],
};

// Quill Notes: an API key or a sign-in, the key listed and preselected first.
function quill(overrides = {}) {
  return {
    id: "quill-notes",
    name: "Quill Notes",
    description: "Notes an agent can search and read.",
    categories: ["docs"],
    group: "other",
    lifecycle: "active",
    tags: [],
    vendor: { name: "Quill Notes", domains: ["quill.example.com"] },
    default_provider: keyCard.id,
    providers: [clone(keyCard), clone(signInCard)],
    servers: [],
    ...overrides,
  };
}

function renderPage(app) {
  api.catalog = clone(noneAdded);
  api.catalog.results.push(app);
  api.catalog.count = api.catalog.results.length;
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

function rowAuth(row) {
  return row.querySelector('[data-col="auth"]').textContent;
}

// The value beside a Details label, read from the row the label sits in.
function detailValue(drawer, label) {
  const name = within(drawer)
    .getAllByText(label)
    .find((node) => node.nextElementSibling);
  return name.nextElementSibling.textContent;
}

beforeEach(() => {
  window.history.replaceState({}, "", "/integrations");
});

describe("the drawer's Details > Auth", () => {
  it("names both ways in, as the row does, for an app with an API key and a sign-in", async () => {
    renderPage(quill());
    const row = await screen.findByTestId("row-quill-notes");
    expect(rowAuth(row)).toBe("API key or Sign in");
    await userEvent.click(row);
    const drawer = await screen.findByRole("dialog");
    expect(detailValue(drawer, "Auth")).toBe(rowAuth(row));
  });

  it("follows the row's order when the sign-in is preselected", async () => {
    renderPage(quill({ default_provider: signInCard.id }));
    const row = await screen.findByTestId("row-quill-notes");
    expect(rowAuth(row)).toBe("Sign in or API key");
    await userEvent.click(row);
    const drawer = await screen.findByRole("dialog");
    expect(detailValue(drawer, "Auth")).toBe(rowAuth(row));
  });

  it("says one way for an app with one way in, as its row does", async () => {
    renderPage(quill({ providers: [clone(keyCard)] }));
    const row = await screen.findByTestId("row-quill-notes");
    expect(rowAuth(row)).toBe("API key");
    await userEvent.click(row);
    const drawer = await screen.findByRole("dialog");
    expect(detailValue(drawer, "Auth")).toBe("API key");
  });
});

it("uses CRM in the category filter, match, row, and drawer", async () => {
  renderPage(quill({ ee_category: "crm" }));
  const row = await screen.findByTestId("row-quill-notes");
  expect(within(row).getByText("CRM")).toBeVisible();
  const categories = within(screen.getByRole("group", { name: "Category" }));
  await userEvent.click(
    categories.getByRole("button", { name: "More categories" }),
  );
  await userEvent.click(screen.getByRole("menuitem", { name: "CRM" }));
  await userEvent.type(
    screen.getByRole("textbox", { name: "Search apps" }),
    "crm",
  );
  expect(await screen.findByText("Matches category: CRM")).toBeVisible();
  await userEvent.click(screen.getByTestId("row-quill-notes"));
  const drawer = within(await screen.findByRole("dialog"));
  expect(drawer.getByRole("button", { name: "Show CRM apps" })).toBeVisible();
  expect(drawer.queryByText("Crm")).toBeNull();
});
