import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import { appTheme, resolvedColour } from "./app-theme";
import IntegrationsSection from "../IntegrationsSection";

// A held app's drawer says what the person can do now: its own sentence, the
// apps on this page that do the same job as links, and who opens the app.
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

function renderPage(options) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
    options,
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

const heldApp = (id, name, group) => ({
  ...clone(noneAdded.results[0]),
  id,
  name,
  group,
  auth_kind: "oauth_client_needed",
  status: "coming_soon",
  default_provider: null,
  providers: [],
  servers: [],
  connected: false,
});
const liveApp = (id, name) => ({
  ...clone(noneAdded.results[0]),
  id,
  name,
});

describe("a held Google app's drawer", () => {
  beforeEach(() => {
    api.catalog.results = [
      heldApp("gmail", "Gmail", "google"),
      heldApp("google-calendar", "Google Calendar", "google"),
      liveApp("agentmail", "AgentMail"),
      liveApp("resend", "Resend"),
      liveApp("calendly", "Calendly"),
    ];
    api.catalog.count = api.catalog.results.length;
  });

  it("uses a named alternative and no disabled Connect in the dark drawer", async () => {
    const theme = appTheme("dark");
    renderPage({ theme });
    await userEvent.click(await screen.findByTestId("row-gmail"));
    const drawer = within(await screen.findByRole("dialog"));
    expect(drawer.queryByRole("button", { name: "Connect" })).toBeNull();
    const link = drawer.getByRole("link", { name: "Use a custom MCP server" });
    expect(link).toHaveAttribute(
      "href",
      "/dashboard/gateway/mcp?tab=servers&add=1",
    );
    expect(getComputedStyle(link).color).toBe(
      resolvedColour(theme.palette.text.link),
    );
    expect(
      drawer.getByRole("button", { name: "View AgentMail" }),
    ).toBeVisible();
    expect(
      drawer.queryByRole("button", { name: "Back to Connectors" }),
    ).toBeNull();
  });

  it("names the Google gate and offers the mail apps that work today", async () => {
    renderPage();
    await userEvent.click(await screen.findByTestId("row-gmail"));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByText(
        "Google sign-in for Gmail is not open in this deployment yet.",
      ),
    ).toBeVisible();
    expect(
      within(drawer).queryByText("This app's connection is not finished yet."),
    ).toBeNull();
    const step = within(drawer).getByTestId("held-next-step");
    expect(
      within(step).getByRole("heading", { name: "Other apps to try" }),
    ).toBeVisible();
    expect(
      within(step).getByRole("button", { name: "View Resend" }),
    ).toBeVisible();
    await userEvent.click(
      within(step).getByRole("button", { name: "View AgentMail" }),
    );
    await waitFor(() => expect(search().get("app")).toBe("agentmail"));
    expect(
      within(await screen.findByRole("dialog")).queryByTestId("held-next-step"),
    ).toBeNull();
  });

  it("gives Google Calendar its own next step, not Gmail's", async () => {
    renderPage();
    await userEvent.click(await screen.findByTestId("row-google-calendar"));
    const step = within(await screen.findByRole("dialog")).getByTestId(
      "held-next-step",
    );
    expect(
      within(step).getByRole("heading", { name: "Scheduling alternatives" }),
    ).toBeVisible();
    expect(
      within(step).getByRole("button", { name: "View Calendly" }),
    ).toBeVisible();
  });

  it("tells a member an Owner or Admin connects the alternative", async () => {
    org.level = 3;
    renderPage();
    await userEvent.click(await screen.findByTestId("row-gmail"));
    const step = within(await screen.findByRole("dialog")).getByTestId(
      "held-next-step",
    );
    expect(
      within(step).getByText("An Owner or Admin can connect an alternative."),
    ).toBeVisible();
  });
});
