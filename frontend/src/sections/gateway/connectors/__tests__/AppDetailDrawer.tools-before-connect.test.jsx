import React from "react";
import { readFileSync } from "node:fs";
import { gunzipSync } from "node:zlib";
import { resolve } from "node:path";
import process from "node:process";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";

import AppDetailDrawer from "../components/AppDetailDrawer";
import { catalogReadiness } from "../readiness-cutover";

// Before an app is connected, its drawer names the tools the catalog lists
// for it under "Tools listed in the catalog": a read-only list of tool names, the
// same for an Owner or Admin and for a member. A held app the catalog API
// lists with no provider still names the tools its catalog record lists.
// An app whose catalog record lists none keeps its plain line instead.
const { api, org } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  org: { level: 8 },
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
    },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "org-tools",
    orgLevel: org.level,
  }),
}));
vi.mock("../../mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        upstream_oauth: true,
        connector_oauth_callback_v2: true,
      },
    },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const bundle = JSON.parse(
  gunzipSync(
    readFileSync(
      resolve(
        process.cwd(),
        "../futureagi/agentcc/connector_catalog/catalog.json.gz",
      ),
    ),
  ).toString("utf8"),
);

// A key app the organization has not added, whose catalog card lists tools.
function calendarApp() {
  return {
    id: "fixture-calendar",
    name: "Fixture Calendar",
    description: "A calendar app for the drawer test.",
    default_provider: "rest",
    providers: [
      {
        id: "rest",
        catalog_ref: "fixture-calendar/rest@1.0.0",
        url_template: "https://calendar.example.test/mcp",
        tier: "listed",
        credential: {
          mode: "shared",
          kind: "api_key",
          header_name: "X-Api-Key",
        },
        account_modes: ["agent"],
        tools: [
          {
            name: "list_events",
            title: "List events",
            read_only: true,
            destructive: false,
            gateway_posture: "allow",
            reason: null,
          },
          {
            name: "create_event",
            title: "Create an event",
            read_only: false,
            destructive: false,
            gateway_posture: "allow",
            reason: "approval_required",
          },
        ],
      },
    ],
    servers: [],
  };
}

// A held app as the catalog API lists it: its card, coming soon, and no
// provider (the API leaves out a provider this deployment cannot connect).
function heldCard(id) {
  const app = bundle.apps.find((entry) => entry.id === id);
  return {
    id: app.id,
    name: app.name,
    description: app.description,
    group: app.group,
    vendor: { name: app.vendor.name },
    categories: app.categories,
    docs_url: app.docsUrl,
    status: "coming_soon",
    default_provider: null,
    providers: [],
    servers: [],
    auth_kind: "oauth_client_needed",
  };
}

// The tool names the catalog record of an app's default provider lists.
function bundledToolNames(id) {
  const app = bundle.apps.find((entry) => entry.id === id);
  const record = bundle.providers.find(
    (provider) => provider.app === id && provider.id === app.defaultProvider,
  );
  return record.tools.items.map((tool) => tool.name);
}

let client;
beforeEach(() => {
  vi.resetAllMocks();
  org.level = 8;
  api.get.mockResolvedValue({ data: { result: [], results: [] } });
  api.post.mockResolvedValue({ data: { result: {} } });
  api.delete.mockResolvedValue({ data: { result: {} } });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

function tree(app, canManage = true) {
  return (
    <QueryClientProvider client={client}>
      <AppDetailDrawer
        app={app}
        readiness={catalogReadiness(app, {
          catalogCurrent: true,
          switchState: "on",
        })}
        gatewayId="gw-tools"
        canManage={canManage}
        canConnect
        upstreamOAuth
        onClose={() => {}}
        onCategory={() => {}}
      />
    </QueryClientProvider>
  );
}

const CATALOG_TOOLS = "Tools listed in the catalog";

describe("an app's tools before it is connected", () => {
  it.each([
    ["an Owner or Admin", true],
    ["a member", false],
  ])(
    "lists declared Read and Write tools before setup for %s",
    (_, canManage) => {
      org.level = canManage ? 8 : 3;
      render(tree(calendarApp(), canManage));
      expect(
        screen.getByRole("heading", { name: CATALOG_TOOLS }),
      ).toBeVisible();
      expect(screen.getByText("Read")).toBeVisible();
      expect(screen.getByText("Write")).toBeVisible();
      expect(screen.getByText("list_events")).toBeVisible();
      expect(screen.getByText("create_event")).toBeVisible();
      expect(
        screen.queryByText(
          "Fixture Calendar lists its tools when you connect.",
        ),
      ).toBeNull();
      expect(
        screen.queryByText("Tools appear once an admin connects this app."),
      ).toBeNull();
    },
  );

  it.each([
    ["an Owner or Admin", true],
    ["a member", false],
  ])(
    "are named for a held app the API lists with no provider, for %s",
    (_, canManage) => {
      org.level = canManage ? 8 : 3;
      render(tree(heldCard("gmail"), canManage));
      const region = screen.getByRole("region", { name: CATALOG_TOOLS });
      const names = within(region)
        .getAllByRole("listitem")
        .map(
          (item) => within(item).getByTestId("catalog-tool-name").textContent,
        );
      expect(names).toEqual(bundledToolNames("gmail"));
      expect(names.length).toBeGreaterThan(0);
      expect(
        within(region).getByText(
          "These tools are listed for reference. You cannot add this app from the catalog.",
        ),
      ).toBeVisible();
      // Read-only: no Try a tool and no access controls in the list.
      expect(within(region).queryByRole("button")).toBeNull();
      expect(within(region).queryByRole("checkbox")).toBeNull();
      expect(within(region).queryByRole("switch")).toBeNull();
      expect(screen.queryByRole("button", { name: /Try a tool/ })).toBeNull();
    },
  );

  it("are named for a held Microsoft app the API lists with no provider", () => {
    render(tree(heldCard("microsoft-teams")));
    const region = screen.getByRole("region", {
      name: CATALOG_TOOLS,
    });
    expect(within(region).getAllByRole("listitem")).toHaveLength(
      bundledToolNames("microsoft-teams").length,
    );
  });

  it("keep the plain line for an app whose catalog record lists no tools", () => {
    // Linear, GitHub, Notion and Slack list their tools only once connected:
    // their catalog records name none.
    for (const id of ["linear", "github", "notion", "slack"]) {
      const records = bundle.providers.filter((record) => record.app === id);
      expect(records.length, id).toBeGreaterThan(0);
      for (const record of records) {
        expect(record.tools?.items || [], id).toEqual([]);
      }
    }
    const app = calendarApp();
    app.id = "linear";
    app.name = "Linear";
    app.providers[0].tools = [];
    render(tree(app));
    expect(
      screen.getByText("The catalog does not list tools for this method."),
    ).toBeVisible();
    expect(screen.queryByRole("heading", { name: CATALOG_TOOLS })).toBeNull();
  });

  it("names nothing for a held app whose catalog record lists no tools", () => {
    render(tree(heldCard("slack")));
    expect(screen.queryByRole("heading", { name: CATALOG_TOOLS })).toBeNull();
    expect(screen.queryByRole("region", { name: CATALOG_TOOLS })).toBeNull();
  });
});
