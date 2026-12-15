import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import axios from "src/utils/axios";
import MCPManagementSection from "./MCPManagementSection";
import MCPClientsTab from "./clients/MCPClientsTab";
import { readMCPStatus } from "./hooks/readMCPStatus";
import { useMCPStatus } from "./hooks/useMCPConfig";

const { statusQuery, org, patchMutate, refetchConfig, reloadConfig, stubTab } =
  vi.hoisted(() => ({
    statusQuery: { current: {} },
    org: { level: 8 },
    patchMutate: vi.fn(),
    refetchConfig: vi.fn(),
    reloadConfig: vi.fn(),
    stubTab: (name) => () => ({ default: () => <div>{`${name} tab`}</div> }),
  }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), delete: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "member-a" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "org-a",
    orgLevel: org.level,
  }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1", isLoading: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useReloadConfig: () => ({ mutate: reloadConfig, isPending: false }),
  useGatewayConfig: () => ({
    data: { mcp: { enabled: true } },
    refetch: refetchConfig,
  }),
  SavedButNotAppliedError: Error,
}));
vi.mock("./hooks/useMCPConfig", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, useMCPStatus: vi.fn(actual.useMCPStatus) };
});
vi.mock("./hooks/readMCPStatus", () => ({ readMCPStatus: vi.fn() }));
vi.mock("./hooks/useMCPConfigPatch", () => ({
  useMCPConfigPatch: () => ({ mutate: patchMutate, isPending: false }),
}));
vi.mock("./overview/OverviewTab", stubTab("overview"));
vi.mock("./servers/ServersTab", stubTab("servers"));
vi.mock("./virtual/VirtualServersTab", stubTab("virtual"));
vi.mock("./calls/ToolCallsTab", stubTab("calls"));
vi.mock("./credentials/CredentialsTab", stubTab("credentials"));
vi.mock("./guardrails/GuardrailsTab", stubTab("guardrails"));
vi.mock("./playground/PlaygroundTab", stubTab("playground"));
vi.mock("./resources/ResourcesTab", stubTab("resources"));
vi.mock("./prompts/PromptsTab", stubTab("prompts"));
vi.mock("./registry/RegistryTab", stubTab("registry"));
vi.mock("./connect/ConnectTab", stubTab("connect"));
vi.mock("./trust/TrustTab", stubTab("trust"));
vi.mock("./approvals/ApprovalsTab", stubTab("approvals"));
// Run the real client component and query; spy only to prove it never mounts
// when the capability is unavailable, not just that its DOM is later hidden.
vi.mock("./clients/MCPClientsTab", async (importOriginal) => ({
  default: vi.fn((await importOriginal()).default),
}));

const theme = createTheme({ palette: palette("light"), typography });
const CONSENTS = "/agentcc/mcp-oauth/consents/";
const grant = {
  id: 1,
  client_name: "Synthetic desktop",
  client_id: "synthetic-client",
  user: { id: "member-a", name: "Member A" },
  organization: { id: "org-a", name: "Organization A" },
  resource: "http://127.0.0.1/mcp",
  scopes: ["mcp:tools"],
  granted_at: "2026-10-28T00:00:00Z",
  can_revoke: true,
};
let location;
function LocationProbe() {
  location = useLocation();
  return null;
}
function makeClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
}
function mount(url = "/dashboard/gateway/mcp", client = makeClient()) {
  const tree = () => (
    <QueryClientProvider client={client}>
      <HelmetProvider>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[url]}>
            <Routes>
              <Route
                path="/dashboard/gateway/mcp/:tab?"
                element={<MCPManagementSection />}
              />
            </Routes>
            <LocationProbe />
          </MemoryRouter>
        </ThemeProvider>
      </HelmetProvider>
    </QueryClientProvider>
  );
  return { ...render(tree()), tree };
}
function capability(clientOAuth, coreMcp = true) {
  statusQuery.current = {
    data: {
      enabled: coreMcp,
      ...(coreMcp ? {} : { reason: "gateway_mcp_disabled" }),
      // Independent of the two other switches: neither can enable clients.
      features: {
        upstream_oauth: true,
        k2_apps: true,
        client_oauth: clientOAuth,
      },
    },
    isError: false,
    isFetchedAfterMount: true,
    fetchStatus: "idle",
  };
}
// The MCP-off bar (MCP_OFF_TABS) has no clients entry unless client OAuth is
// on. The MCP-on rule leaves that bar unchanged, so the
// core-MCP-off cases keep this check.
function expectNoClients() {
  expect(
    screen.queryByRole("tab", { name: /^(Manage MCP clients|MCP clients)$/ }),
  ).toBeNull();
  expect(screen.queryByRole("heading", { name: "MCP clients" })).toBeNull();
  expect(MCPClientsTab).not.toHaveBeenCalled();
  expect(axios.get).not.toHaveBeenCalled();
  expect(axios.delete).not.toHaveBeenCalled();
}
// With MCP on, MCP clients stays in the bar, enabled, whatever the capability.
function expectClientsOff() {
  const tab = screen.getByRole("tab", { name: "MCP clients" });
  expect(tab).toBeEnabled();
  expect(tab).not.toHaveAttribute("aria-disabled");
  expect(screen.queryByRole("tab", { name: "Manage MCP clients" })).toBeNull();
}
// A link to MCP clients lands on the open MCP clients tab, not Overview.
function expectClientsLinkOff() {
  expectClientsOff();
  expect(
    screen.getByRole("tab", { name: "MCP clients", selected: true }),
  ).toBeInTheDocument();
  expect(screen.queryByTestId("mcp-tab-off-notice")).toBeNull();
  expect(MCPClientsTab).not.toHaveBeenCalled();
  expect(screen.queryByText("overview tab")).toBeNull();
}
async function expectClientsLoaded() {
  await screen.findByText("Synthetic desktop");
  expect(MCPClientsTab).toHaveBeenCalled();
  expect(axios.get).toHaveBeenCalledWith(
    CONSENTS,
    expect.objectContaining({
      params: { scope: "self" },
      headers: { "X-Organization-Id": "org-a" },
    }),
  );
  expect(location.search).toBe("?tab=clients");
  expect(patchMutate).not.toHaveBeenCalled();
}
beforeEach(() => {
  vi.clearAllMocks();
  org.level = 8;
  useMCPStatus.mockImplementation(() => statusQuery.current);
  capability(false);
  axios.get.mockResolvedValue({ data: { status: true, result: [grant] } });
  axios.delete.mockResolvedValue({
    data: { status: true, result: { revoked: true } },
  });
});

describe("client OAuth deployment switch", () => {
  it("capability off: keeps the clients tab in the bar, enabled, and it opens", () => {
    mount();
    expect(screen.getByRole("tab", { name: "Overview" })).toBeInTheDocument();
    expectClientsOff();
    expect(MCPClientsTab).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: "MCP clients" }));
    expect(
      screen.getByRole("tab", { name: "MCP clients", selected: true }),
    ).toBeInTheDocument();
    expect(MCPClientsTab).not.toHaveBeenCalled();
    expect(location.search).toBe("?tab=clients");
  });
  // Both link forms stay on the MCP clients tab.
  it.each([
    ["?tab=clients&x=1", "/dashboard/gateway/mcp", "?tab=clients&x=1"],
    ["/clients?x=1", "/dashboard/gateway/mcp/clients", "?x=1"],
  ])(
    "capability off: deep link %s opens the MCP clients tab",
    (link, pathname, search) => {
      mount(`/dashboard/gateway/mcp${link}`);
      expectClientsLinkOff();
      expect(location.pathname).toBe(pathname);
      expect(location.search).toBe(search);
    },
  );
  it("disabled: core-MCP-off screen offers no manage clients action", () => {
    capability(false, false);
    mount();
    expect(
      screen.queryByRole("button", { name: "Manage MCP clients" }),
    ).toBeNull();
    expectNoClients();
  });
  it("enabled: tab opens real grants and revocation works", async () => {
    capability(true);
    mount();
    fireEvent.click(screen.getByRole("tab", { name: "MCP clients" }));
    await expectClientsLoaded();
    fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
    expect(axios.delete).not.toHaveBeenCalled();
    axios.get.mockResolvedValue({ data: { status: true, result: [] } });
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Revoke access",
      }),
    );
    await waitFor(() =>
      expect(axios.delete).toHaveBeenCalledWith(`${CONSENTS}1/`, {
        headers: { "X-Organization-Id": "org-a" },
      }),
    );
    await screen.findByText(/Access revoked. Refresh is blocked/);
  });
  it("enabled: deep link mounts and requests real grants", async () => {
    capability(true);
    mount("/dashboard/gateway/mcp?tab=clients");
    await expectClientsLoaded();
  });
  it("enabled: core-MCP-off manage action opens real grants", async () => {
    capability(true, false);
    mount();
    fireEvent.click(screen.getByRole("tab", { name: "Manage MCP clients" }));
    await expectClientsLoaded();
  });
});

describe("client OAuth unavailable status", () => {
  it.each([
    ["missing features", { data: { enabled: true } }],
    ["no status data", { data: undefined, isLoading: false }],
    ["error with stale enabled data", { isError: true }],
    ["non-boolean", { data: { features: { client_oauth: "true" } } }],
  ])("fails closed for %s, including legacy links", (_, query) => {
    capability(true);
    statusQuery.current = { ...statusQuery.current, ...query };
    mount("/dashboard/gateway/mcp/clients?x=1");
    // The path link stays on the
    // disabled MCP clients tab (was: Overview at /dashboard/gateway/mcp?x=1).
    expectClientsLinkOff();
    expect(location.pathname).toBe("/dashboard/gateway/mcp/clients");
    expect(location.search).toBe("?x=1");
  });
  // A failed status read keeps both switch-gated tabs in the bar, enabled.
  it("failed status read keeps MCP clients and Tool calls enabled", () => {
    capability(true);
    statusQuery.current.data.features.tool_call_explorer = true;
    statusQuery.current.isError = true;
    mount("/dashboard/gateway/mcp?tab=clients&x=1");
    expectClientsLinkOff();
    const calls = screen.getByRole("tab", { name: "Tool calls" });
    expect(calls).toBeEnabled();
    expect(calls).not.toHaveAttribute("aria-disabled");
    expect(location.search).toBe("?tab=clients&x=1");
  });
  it.each([false, true])(
    "waits for status without mounting clients, then resolves client_oauth=%s",
    async (enabled) => {
      statusQuery.current = { data: undefined, isLoading: true };
      const view = mount("/dashboard/gateway/mcp?tab=clients");
      // MCP clients is in the bar, enabled, while the status loads, and
      // nothing mounts behind it.
      expectClientsOff();
      expect(MCPClientsTab).not.toHaveBeenCalled();
      expect(axios.get).not.toHaveBeenCalled();
      expect(screen.queryByText("overview tab")).toBeNull();
      // Do not lose a valid deep link before the capability read finishes.
      expect(location.search).toBe("?tab=clients");
      capability(enabled);
      view.rerender(view.tree());
      if (enabled) {
        await expectClientsLoaded();
      } else {
        expectClientsLinkOff();
        expect(location.search).toBe("?tab=clients");
      }
    },
  );
  it("core-MCP-off deep link cannot mount clients when disabled", () => {
    capability(false, false);
    mount("/dashboard/gateway/mcp?tab=clients&x=1");
    expectNoClients();
    expect(screen.queryByText("overview tab")).toBeNull();
    expect(location.search).toBe("?x=1");
    expect(
      screen.queryByRole("button", { name: "Manage MCP clients" }),
    ).toBeNull();
  });
});

const STATUS_KEY = ["agentcc-mcp-status", "gw-1"];
const ON = { enabled: true, features: { client_oauth: true } };
const OFF = { enabled: true, features: { client_oauth: false } };
const CLIENTS_OFF_COPY =
  "Client authorization is off. Ask an Owner or Admin of this organization to turn it on.";
const CLIENTS_STATUS_UNKNOWN_COPY = "MCP client status could not be checked.";

// Client authorization is a deployment gate (AGENTCC_MCP_CLIENT_OAUTH_ENABLED,
// agentcc/mcp_features.py), never organization-writable configuration: no
// role can turn it on from this page. An Owner or Admin is told who can and
// how; anyone else is pointed at an Owner or Admin, as before.
const CLIENTS_OFF_ADMIN_COPY =
  "Client authorization is off for this deployment. It lets MCP clients sign in to the gateway with OAuth instead of a personal gateway API key.";
const CLIENTS_OFF_ADMIN_REMEDY =
  "It is a deployment setting, so it can't be turned on from this page. For a self-hosted gateway, ask your operator to set AGENTCC_MCP_CLIENT_OAUTH_ENABLED to true for both the platform and the gateway, turn on mcp.oauth, and restart both.";
const CLIENTS_SETUP_DOCS =
  'Setup steps: docs/gateway/mcp.md, section "Independent deployment sub-features", in your Future AGI checkout.';

function expectClientsSelected() {
  expectClientsOff();
  expect(
    screen.getByRole("tab", { name: "MCP clients", selected: true }),
  ).toBeInTheDocument();
}

function clickClientsTab() {
  expectClientsOff();
  fireEvent.click(screen.getByRole("tab", { name: "MCP clients" }));
  expectClientsSelected();
  expect(location.search).toBe("?tab=clients");
}

function expectNoConsentRequests() {
  expect(MCPClientsTab).not.toHaveBeenCalled();
  expect(axios.get).not.toHaveBeenCalled();
  expect(axios.delete).not.toHaveBeenCalled();
  expect(globalThis.fetch).not.toHaveBeenCalled();
}

async function expectStatusOnlyRetry() {
  const retry = Promise.withResolvers();
  readMCPStatus.mockReturnValueOnce(retry.promise);
  expect(readMCPStatus).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(readMCPStatus).toHaveBeenCalledTimes(2));
  expect(readMCPStatus).toHaveBeenLastCalledWith(
    "gw-1",
    expect.any(AbortSignal),
  );
  expectNoConsentRequests();

  await act(async () => retry.resolve(OFF));
  expect(await screen.findByText(CLIENTS_OFF_ADMIN_COPY)).toBeVisible();
  expectClientsSelected();
  expect(readMCPStatus).toHaveBeenCalledTimes(2);
  expectNoConsentRequests();
  expect(refetchConfig).not.toHaveBeenCalled();
  expect(reloadConfig).not.toHaveBeenCalled();
  expect(patchMutate).not.toHaveBeenCalled();
}

describe("MCP clients consent guard", () => {
  beforeEach(() => {
    // Restore the real query hook; mock only its I/O for these tests.
    useMCPStatus.mockReset();
    readMCPStatus.mockReset();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockRejectedValue(new Error("Unexpected fetch")),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("opens a notice instead of requesting grants when client authorization is off", async () => {
    const client = makeClient();
    readMCPStatus.mockResolvedValueOnce(OFF);
    mount(undefined, client);
    await waitFor(() => expect(client.getQueryData(STATUS_KEY)).toEqual(OFF));

    clickClientsTab();
    expectNoConsentRequests();
    expect(await screen.findByText(CLIENTS_OFF_ADMIN_COPY)).toBeVisible();
  });

  it("opens a notice after a failed read and retries status only", async () => {
    readMCPStatus.mockRejectedValueOnce(new Error("Status unavailable"));
    mount();
    await screen.findByText("MCP status could not be loaded");

    clickClientsTab();
    expectNoConsentRequests();
    expect(await screen.findByText(CLIENTS_STATUS_UNKNOWN_COPY)).toBeVisible();
    await expectStatusOnlyRetry();
  });

  describe.each([
    {
      form: "query",
      pathname: "/dashboard/gateway/mcp",
      search: "?tab=clients&client_oauth=true",
    },
    {
      form: "path",
      pathname: "/dashboard/gateway/mcp/clients",
      search: "?client_oauth=true",
    },
  ])("$form link with cached and URL-carried ON", ({ pathname, search }) => {
    async function openSeededLink() {
      const client = makeClient();
      // Even a cache entry inside the query's staleTime predates this mount.
      client.setQueryData(STATUS_KEY, ON, { updatedAt: Date.now() - 1000 });
      const status = Promise.withResolvers();
      readMCPStatus.mockReturnValueOnce(status.promise);
      mount(`${pathname}${search}`, client);

      expectClientsSelected();
      expectNoConsentRequests();
      await waitFor(() => expect(readMCPStatus).toHaveBeenCalledTimes(1));
      expect(client.getQueryState(STATUS_KEY)?.fetchStatus).toBe("fetching");
      expect(client.getQueryData(STATUS_KEY)).toEqual(ON);
      expect(location).toMatchObject({ pathname, search });
      expectNoConsentRequests();
      return status;
    }

    it("blocks grants while pending and after an OFF response", async () => {
      const status = await openSeededLink();
      await act(async () => status.resolve(OFF));

      expect(await screen.findByText(CLIENTS_OFF_ADMIN_COPY)).toBeVisible();
      expectClientsSelected();
      expect(location).toMatchObject({ pathname, search });
      expectNoConsentRequests();
    });

    it("blocks grants while pending and after a rejected read", async () => {
      const status = await openSeededLink();
      await act(async () => status.reject(new Error("Status unavailable")));

      expect(
        await screen.findByText(CLIENTS_STATUS_UNKNOWN_COPY),
      ).toBeVisible();
      expectClientsSelected();
      expect(location).toMatchObject({ pathname, search });
      expectNoConsentRequests();
      await expectStatusOnlyRetry();
      expect(location).toMatchObject({ pathname, search });
    });

    it("blocks grants after an unreachable response that still carries ON", async () => {
      const status = await openSeededLink();
      await act(async () =>
        status.resolve({
          ...ON,
          enabled: false,
          reason: "gateway_unreachable",
        }),
      );

      expect(
        await screen.findByText(CLIENTS_STATUS_UNKNOWN_COPY),
      ).toBeVisible();
      expectClientsSelected();
      expect(location).toMatchObject({ pathname, search });
      expectNoConsentRequests();
      await expectStatusOnlyRetry();
      expect(location).toMatchObject({ pathname, search });
    });

    it("requests self grants exactly once, only after a fresh ON response", async () => {
      const status = await openSeededLink();
      // An identical result can retain the cached object's identity.
      await act(async () => status.resolve(ON));

      expect(await screen.findByText("Synthetic desktop")).toBeVisible();
      expectClientsSelected();
      expect(location).toMatchObject({ pathname, search });
      expect(MCPClientsTab).toHaveBeenCalled();
      expect(axios.get).toHaveBeenCalledTimes(1);
      expect(axios.get).toHaveBeenCalledWith(
        CONSENTS,
        expect.objectContaining({
          params: { scope: "self" },
          headers: { "X-Organization-Id": "org-a" },
        }),
      );
      expect(axios.delete).not.toHaveBeenCalled();
      expect(globalThis.fetch).not.toHaveBeenCalled();
    });
  });
});

function expectNoTurnOnControl() {
  expect(screen.queryByRole("button", { name: /turn on/i })).toBeNull();
  expect(
    screen.queryByRole("link", { name: /turn on client authorization/i }),
  ).toBeNull();
  expect(screen.queryByRole("switch")).toBeNull();
  expect(patchMutate).not.toHaveBeenCalled();
}

function expectAdminOffNotice() {
  expect(screen.getByText(CLIENTS_OFF_ADMIN_COPY)).toBeVisible();
  expect(screen.getByText(CLIENTS_OFF_ADMIN_REMEDY)).toBeVisible();
  expect(screen.getByText(CLIENTS_SETUP_DOCS)).toBeVisible();
  expect(screen.queryByText(CLIENTS_OFF_COPY)).toBeNull();
  expect(screen.queryByText(/Ask an owner or admin/i)).toBeNull();
}

describe("MCP clients off notice by role", () => {
  it.each([
    ["an Owner", 15],
    ["an Admin", 8],
  ])(
    "%s with client authorization off reads who turns it on and how, not 'Ask an Owner or Admin'",
    (_, level) => {
      org.level = level;
      mount("/dashboard/gateway/mcp?tab=clients");
      expectClientsSelected();
      expectAdminOffNotice();
      expectNoTurnOnControl();
      expect(MCPClientsTab).not.toHaveBeenCalled();
      expect(axios.get).not.toHaveBeenCalled();
    },
  );

  it.each([
    ["a Member", 3],
    ["a Viewer", 1],
    ["an unknown role", null],
  ])(
    "%s with client authorization off still reads 'Ask an Owner or Admin' and gets no control",
    (_, level) => {
      org.level = level;
      mount("/dashboard/gateway/mcp?tab=clients");
      expectClientsSelected();
      expect(screen.getByText(CLIENTS_OFF_COPY)).toBeVisible();
      expect(screen.queryByText(CLIENTS_OFF_ADMIN_COPY)).toBeNull();
      expect(screen.queryByText(CLIENTS_OFF_ADMIN_REMEDY)).toBeNull();
      expect(screen.queryByText(CLIENTS_SETUP_DOCS)).toBeNull();
      expectNoTurnOnControl();
      expect(MCPClientsTab).not.toHaveBeenCalled();
      expect(axios.get).not.toHaveBeenCalled();
    },
  );

  describe("with the real status query", () => {
    beforeEach(() => {
      useMCPStatus.mockReset();
      readMCPStatus.mockReset();
      vi.stubGlobal(
        "fetch",
        vi.fn().mockRejectedValue(new Error("Unexpected fetch")),
      );
    });

    afterEach(() => {
      vi.unstubAllGlobals();
    });

    it("an Owner gets no turn-on control, writes no config, and grants load only after a later fresh ON read", async () => {
      org.level = 15;
      const client = makeClient();
      readMCPStatus.mockResolvedValueOnce(OFF);
      mount("/dashboard/gateway/mcp?tab=clients", client);

      expect(await screen.findByText(CLIENTS_OFF_ADMIN_COPY)).toBeVisible();
      expectAdminOffNotice();
      expectClientsSelected();
      expectNoTurnOnControl();
      expectNoConsentRequests();
      expect(refetchConfig).not.toHaveBeenCalled();
      expect(reloadConfig).not.toHaveBeenCalled();

      // The operator turns the gate on; the next status read in this mount
      // says so, and only then are grants requested, once.
      readMCPStatus.mockResolvedValueOnce(ON);
      await act(async () => {
        await client.refetchQueries({ queryKey: STATUS_KEY });
      });

      expect(await screen.findByText("Synthetic desktop")).toBeVisible();
      expect(screen.queryByText(CLIENTS_OFF_ADMIN_COPY)).toBeNull();
      expect(readMCPStatus).toHaveBeenCalledTimes(2);
      expect(axios.get).toHaveBeenCalledTimes(1);
      expect(axios.get).toHaveBeenCalledWith(
        CONSENTS,
        expect.objectContaining({
          params: { scope: "self" },
          headers: { "X-Organization-Id": "org-a" },
        }),
      );
      expect(patchMutate).not.toHaveBeenCalled();
      expect(globalThis.fetch).not.toHaveBeenCalled();
    });
  });
});
