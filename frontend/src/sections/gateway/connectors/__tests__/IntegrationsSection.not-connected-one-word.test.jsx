import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import axios from "src/utils/axios";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import mixed from "../__fixtures__/catalog-acme-connected.json";
import IntegrationsSection from "../IntegrationsSection";

// An app with nothing connected reads one word wherever the page names its
// state: "Not connected" on its drawer's chip and on its row's status, both
// after a disconnect and for an app never connected. "Not added" shows
// nowhere on the page.
const { api, org, view } = vi.hoisted(() => ({
  api: { catalog: null, remove: null },
  org: { level: 8 },
  view: { narrow: false },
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
    get: async () => ({ data: api.catalog }),
    post: vi.fn(),
    delete: (...args) => api.remove(...args),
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
        upstream_oauth: false,
        client_oauth: true,
        k2_apps: true,
      },
    },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("@mui/material/useMediaQuery", () => ({
  default: () => view.narrow,
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useAuthContext: () => ({ user: { id: "viewer-test" } }),
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "viewer-test" },
  }),
}));
let testNumber = 0;
const testOrgId = () => `org-test-${testNumber}`;

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: org.level,
    currentOrganizationId: testOrgId(),
  }),
}));

const clone = (value) => JSON.parse(JSON.stringify(value));

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

const rowStatus = (appId) =>
  screen.getByTestId(`row-${appId}`).querySelector('[data-col="status"]');

beforeEach(() => {
  testNumber += 1;
  axios.post.mockClear();
  org.level = 8;
  view.narrow = false;
  api.catalog = clone(noneAdded);
  api.remove = vi.fn();
});

describe("the one word for an app with nothing connected", () => {
  it("keeps the removal receipt separate from the row with no reported connection", async () => {
    // At 390 px an Owner's row shows its status label, never a Connect.
    view.narrow = true;
    api.catalog = clone(mixed);
    api.remove = vi.fn(async () => {
      api.catalog = clone(noneAdded);
      return {
        data: {
          status: true,
          result: {
            app: "acme-docs",
            removed_servers: ["acme-docs"],
            gateway_synced: true,
            version: 5,
          },
        },
      };
    });
    renderPage();
    await userEvent.click(await screen.findByTestId("row-acme-docs"));
    const drawer = await screen.findByRole("dialog");
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Disconnect app" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Disconnect Acme Docs?",
    });
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Disconnect app" }),
    );
    await waitFor(() => expect(confirm).not.toBeInTheDocument(), {
      timeout: 5000,
    });
    expect(
      await within(drawer).findByTestId("drawer-notice"),
    ).toHaveTextContent(
      "The organization's saved setup for Acme Docs was removed.",
    );

    const chip = await within(drawer).findByTestId("drawer-disconnect-state");
    expect(chip).toHaveTextContent("No connection shown");
    // The narrow row keeps the status in the App cell, not a separate column.
    const row = screen.getByTestId("row-acme-docs");
    const rowChip = await within(row).findByText("No connection shown", {
      exact: true,
    });
    expect(rowChip).toBeVisible();
    expect(rowChip).not.toHaveTextContent("was removed");
    expect(rowChip.textContent).not.toContain("Connected");
    expect(document.body.textContent).not.toContain("Not added");
  });

  it.each([8, 3])(
    "shows no reported connection in the row and overview without making a write, role %s",
    async (role) => {
      org.level = role;
      renderPage();
      const row = await screen.findByTestId("row-bolt-crm");
      for (const app of noneAdded.results) {
        expect(rowStatus(app.id)).toHaveTextContent("No connection shown");
      }
      await userEvent.click(row);
      const overview = within(await screen.findByRole("dialog"));
      expect(overview.getByText("No connection shown")).toBeVisible();
      expect(overview.queryByText("Not connected")).toBeNull();
      expect(axios.post).not.toHaveBeenCalled();
      expect(api.remove).not.toHaveBeenCalled();
      expect(document.body.textContent).not.toContain("Not added");
    },
  );
});
