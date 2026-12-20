import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import IntegrationsSection from "../IntegrationsSection";
import ConnectedAccountTestResult from "../../providers/ConnectedAccountTestResult";
import { CLIENTS_OFF_ADMIN_LINE } from "../../mcp/clients/clientStatus";

const { api, org, gwStatus, gwConfig } = vi.hoisted(() => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
  },
  org: { level: 8, id: "org-1" },
  gwStatus: { current: { enabled: false } },
  gwConfig: { current: { mcp: { enabled: false } } },
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: org.id,
    orgLevel: org.level,
  }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" } }),
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "https://gw.example.com" },
    hosted: true,
    deploymentModeConfirmed: true,
  }),
}));

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: org.level >= 8 }),
  gatewayAdminRefusal: () => null,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = /** @type {typeof import("src/utils/axios")} */ (
    await importOriginal()
  );
  return {
    ...actual,
    default: {
      ...actual.default,
      get: api.get,
      post: api.post,
      delete: api.delete,
    },
  };
});

const testTheme = createTheme({ palette: palette("light"), typography });
let client;

function renderHub(initialEntry) {
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={testTheme}>
          <MemoryRouter initialEntries={[initialEntry]}>
            <IntegrationsSection />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  org.level = 8;
  gwStatus.current = { enabled: false };
  gwConfig.current = { mcp: { enabled: false } };
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  api.get.mockImplementation(async (url) => {
    if (String(url).includes("/mcp-status/")) {
      return { data: { status: true, result: gwStatus.current } };
    }
    if (String(url).includes("/config/")) {
      return { data: { status: true, result: gwConfig.current } };
    }
    if (String(url).includes("/connector-catalog/")) {
      return {
        data: {
          status: true,
          result: { apps: [], total: 0, page: 1, per_page: 60 },
        },
      };
    }
    return { data: { status: true, result: [] } };
  });

  api.post.mockImplementation(async () => ({
    data: { status: true, result: { version: 2, gateway_synced: true } },
  }));
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("Connectors & MCP unified hub controls on dev", () => {
  it("shows Turn on MCP for an Admin on org-off status at /dashboard/gateway/connectors?hub=mcp and saves enabled=true", async () => {
    renderHub("/dashboard/gateway/connectors?hub=mcp");

    expect(
      await screen.findByText("MCP is off for this organization"),
    ).toBeInTheDocument();
    const turnOnButton = screen.getByRole("button", { name: "Turn on MCP" });
    expect(turnOnButton).toBeEnabled();

    fireEvent.click(turnOnButton);

    await waitFor(() => {
      expect(api.post).toHaveBeenCalledWith(
        "/agentcc/gateways/gw-1/update-config/",
        { mcp: { enabled: true } },
      );
    });
  });

  it("lets an Admin open the Turn off MCP dialog in the MCP hub panel and saves enabled=false", async () => {
    gwStatus.current = { enabled: true };
    gwConfig.current = {
      mcp: {
        enabled: true,
        servers: { crm: { url: "https://crm.example.com/mcp" } },
      },
    };

    renderHub("/dashboard/gateway/connectors?hub=mcp");

    const turnOffBtn = await screen.findByRole("button", {
      name: "Turn off MCP",
    });
    fireEvent.click(turnOffBtn);

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Turn off MCP?")).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "Turn off MCP" }));

    await waitFor(() => {
      expect(api.post).toHaveBeenCalledWith(
        "/agentcc/gateways/gw-1/update-config/",
        { mcp: { enabled: false } },
      );
    });
  });

  it("hides Virtual Servers and Credentials sub-tabs when dev status omits features", async () => {
    gwStatus.current = { enabled: true };
    gwConfig.current = { mcp: { enabled: true } };

    renderHub("/dashboard/gateway/connectors?hub=mcp&sub=virtual");

    await screen.findByTestId("hub-panel-mcp");
    expect(screen.queryByTestId("hub-subtab-virtual")).toBeNull();
    expect(
      api.get.mock.calls.some(([url]) =>
        String(url).includes("/virtual-servers/"),
      ),
    ).toBe(false);

    cleanup();
    renderHub("/dashboard/gateway/connectors?hub=security&sub=credentials");

    await screen.findByTestId("hub-panel-security");
    expect(screen.queryByTestId("hub-subtab-credentials")).toBeNull();
    expect(
      api.get.mock.calls.some(([url]) =>
        String(url).includes("/mcp/credentials/"),
      ),
    ).toBe(false);
  });

  it("blocks MCP Clients sub-tab when client_oauth is absent or false without requesting consents", async () => {
    gwStatus.current = {
      enabled: true,
      features: { catalog: true, client_oauth: false },
    };
    gwConfig.current = { mcp: { enabled: true } };

    renderHub("/dashboard/gateway/connectors?hub=security&sub=clients");

    expect(
      await screen.findByText(CLIENTS_OFF_ADMIN_LINE),
    ).toBeInTheDocument();
    expect(
      api.get.mock.calls.some(([url]) => String(url).includes("consents")),
    ).toBe(false);
  });

  it("disables Virtual MCP bundle saving in ToolRouterDrawer when dev omits virtual_servers", async () => {
    gwStatus.current = { enabled: true };
    gwConfig.current = { mcp: { enabled: true } };

    renderHub("/dashboard/gateway/connectors");

    const moreBtn = await screen.findByTestId("connectors-more-actions-btn");
    fireEvent.click(moreBtn);
    const openRouterBtn = await screen.findByTestId("open-tool-router-btn");
    fireEvent.click(openRouterBtn);

    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      await within(dialog).findByRole("tab", { name: /Virtual MCP/i }),
    );

    expect(
      await screen.findByTestId("virtual-mcp-preview-banner"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("save-virtual-mcp-bundle")).toBeDisabled();
  });

  it("takes the Virtual MCP bundle drawer out of preview from the mcp-status features payload, then saves and copies the returned /mcp/v/<slug>", async () => {
    // GET mcp-status as the backend answers it with virtual servers on
    // (the payload test_virtual_bundles_api.py asserts, servers sorted by id,
    // features trimmed to the virtual_servers switch this test exercises).
    gwStatus.current = {
      enabled: true,
      sessions: 0,
      tools: 0,
      resources: 0,
      prompts: 0,
      servers: [
        { id: "github", status: "configured" },
        { id: "linear", status: "configured" },
        { id: "slack", status: "configured" },
      ],
      deployment_profile: "self-hosted",
      gateway_mcp_enabled: true,
      gateway_tools_enabled: true,
      gateway_triggers_enabled: false,
      features: { virtual_servers: true },
    };
    gwConfig.current = { mcp: { enabled: true } };
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    api.post.mockImplementation(async (url, body) => ({
      data: {
        status: true,
        result:
          url === "/agentcc/connectors/virtual-bundles/"
            ? {
                slug: "ops-bundle-srv",
                virtual_server_id: "vs_01M4ZEB9E0J3AADR85Z4T4428B",
                endpoint_path: "/mcp/v/ops-bundle-srv",
                members: body.connectors,
                mode: body.mode,
                require_approval_for_write: body.require_approval_for_write,
                version: 2,
                gateway_synced: true,
              }
            : { version: 2, gateway_synced: true },
      },
    }));

    renderHub("/dashboard/gateway/connectors");

    fireEvent.click(await screen.findByTestId("connectors-more-actions-btn"));
    fireEvent.click(await screen.findByTestId("open-tool-router-btn"));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      await within(dialog).findByRole("tab", { name: /Virtual MCP/i }),
    );

    await waitFor(() =>
      expect(screen.getByTestId("save-virtual-mcp-bundle")).toBeEnabled(),
    );
    expect(screen.queryByTestId("virtual-mcp-preview-banner")).toBeNull();
    expect(
      screen.getByLabelText(
        "Require human approval for write and destructive tools",
      ),
    ).toBeChecked();
    expect(screen.getByTestId("copy-virtual-mcp-config")).toBeDisabled();

    fireEvent.change(screen.getByLabelText("Virtual MCP bundle name"), {
      target: { value: "Ops Bundle" },
    });
    fireEvent.click(screen.getByTestId("save-virtual-mcp-bundle"));

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(
        "/agentcc/connectors/virtual-bundles/",
        expect.objectContaining({
          slug: "ops-bundle",
          require_approval_for_write: true,
        }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("copy-virtual-mcp-config")).toBeEnabled(),
    );
    fireEvent.click(screen.getByTestId("copy-virtual-mcp-config"));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toContain("/mcp/v/ops-bundle-srv");
    expect(writeText.mock.calls[0][0]).not.toMatch(/\/mcp"/);
  });

  it("renders ConnectedAccountTestResult reply as a non-pre element with inherit font", () => {
    render(
      <ThemeProvider theme={testTheme}>
        <ConnectedAccountTestResult
          result={{
            status: "ok",
            reply: "Line 1\nLine 2",
            model: "gpt-4o",
            strategy: "round_robin",
          }}
        />
      </ThemeProvider>,
    );

    const reply = screen.getByTestId("connected-test-reply");
    expect(reply.tagName).not.toBe("PRE");
    expect(reply).toHaveStyle({
      whiteSpace: "pre-wrap",
      fontFamily: "inherit",
    });
  });
});
