import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useLocation, useSearchParams } from "react-router-dom";

import { renderMcp } from "../testing/renderMcp";
import RegistryTab from "./RegistryTab";
import ServersTab from "../servers/ServersTab";

// "Use this server" on an approved registry entry: the registry is a catalog
// only, so an Owner or Admin carries the entry to the Servers tab's add form
// instead of typing its name, URL and transport again.

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});

const org = vi.hoisted(() => ({ level: 8 }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));

const api = vi.hoisted(() => ({ rows: [] }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(async (url) => {
        if (url === "/agentcc/mcp-registry/")
          return {
            data: {
              count: api.rows.length,
              next: null,
              previous: null,
              total_pages: 1,
              current_page: 1,
              results: api.rows,
            },
          };
        if (url.endsWith("/mcp-served-tools/")) return { data: { result: [] } };
        if (url.endsWith("/api-keys/")) return { data: { result: [] } };
        throw new Error(`unexpected GET ${url}`);
      }),
    },
  };
});

const { configQuery, mockUpdateMutate } = vi.hoisted(() => ({
  configQuery: { current: {} },
  mockUpdateMutate: vi.fn(),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => configQuery.current,
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { enabled: true, servers: [] } }),
  useMCPTools: () => ({ data: [], isLoading: false }),
  useRemoveMCPServer: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMCPServer: () => ({ mutate: mockUpdateMutate, isPending: false }),
  useMCPResources: () => ({ data: [] }),
  useMCPPrompts: () => ({ data: [] }),
}));
vi.mock("../hooks/useMCPCredentials", () => ({
  useMCPCredentials: () => ({ data: { rows: [], count: 0 } }),
}));
vi.mock("../hooks/useMCPToolCalls", () => ({
  useMCPToolCalls: () => ({
    data: { pages: [{ next: null, results: [] }] },
    isLoading: false,
  }),
}));

const APPROVED = {
  id: 7,
  name: "io.github.acme/weather",
  version: "1.2.0",
  description: "Forecasts for any city",
  remote_url: "https://mcp.acme.com/weather",
  transport: "streamable-http",
  source: "org",
  review_status: "approved",
  mirror: false,
  editable: true,
};
const APPROVED_SSE = {
  ...APPROVED,
  id: 9,
  name: "io.github.acme/Live_Scores",
  version: "3.0.1",
  remote_url: "https://mcp.acme.com/scores/sse",
  transport: "sse",
};
const MIRROR = {
  ...APPROVED,
  id: 3,
  name: "io.modelcontextprotocol/everything",
  version: "2025.1.0",
  remote_url: "https://everything.example.com/mcp",
  source: "mirror",
  mirror: true,
  editable: false,
};
const PENDING = {
  ...APPROVED,
  id: 8,
  name: "io.github.acme/tickets",
  review_status: "pending",
};
const REJECTED = {
  ...APPROVED,
  id: 10,
  name: "io.github.acme/legacy",
  review_status: "rejected",
};
const NO_URL = {
  ...APPROVED,
  id: 11,
  name: "io.github.acme/local-files",
  remote_url: "",
};

// The MCP page's tab switch, reduced to the two tabs: ?tab= picks the tab.
function McpTabs() {
  const [params] = useSearchParams();
  return params.get("tab") === "servers" ? (
    <ServersTab gatewayId="gw-1" />
  ) : (
    <RegistryTab gatewayId="gw-1" />
  );
}

const seen = {};
function Probe() {
  const location = useLocation();
  seen.search = location.search;
  return null;
}

function renderPage(search = "?tab=registry") {
  return renderMcp(
    <>
      <McpTabs />
      <Probe />
    </>,
    { route: `/dashboard/gateway/mcp${search}` },
  );
}

function rowOf(name) {
  return screen.getByRole("row", {
    name: new RegExp(name.replace(/\./g, "\\.")),
  });
}

async function openRowMenu(name) {
  const row = await waitFor(() => rowOf(name));
  fireEvent.click(
    within(row).getByRole("button", { name: `Actions for ${name}` }),
  );
  return screen.findByRole("menu");
}

beforeEach(() => {
  org.level = 8;
  api.rows = [APPROVED, APPROVED_SSE, MIRROR, PENDING, REJECTED, NO_URL];
  configQuery.current = { data: { mcp: { servers: {} } }, isLoading: false };
  mockUpdateMutate.mockReset();
});

describe("Registry Use this server, Owner or Admin", () => {
  it("opens the Servers add form with the entry's name, URL and transport filled in", async () => {
    renderPage();
    const menu = await openRowMenu("io.github.acme/weather");
    const use = within(menu).getByRole("menuitem", { name: "Use this server" });
    expect(use).not.toHaveAttribute("aria-disabled");
    fireEvent.click(use);

    const dialog = await screen.findByRole("dialog", {
      name: "Add MCP server",
    });
    await waitFor(() => expect(seen.search).toBe("?tab=servers"));
    expect(within(dialog).getByLabelText(/Server ID/)).toHaveValue("weather");
    expect(within(dialog).getByLabelText(/URL/)).toHaveValue(
      "https://mcp.acme.com/weather",
    );
    expect(
      within(dialog).getByText(/MCP endpoint \(Streamable HTTP\)/),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "Filled in from the registry entry io.github.acme/weather, version 1.2.0.",
      ),
    ).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "Add server" }));
    expect(mockUpdateMutate.mock.calls[0][0]).toEqual({
      gatewayId: "gw-1",
      serverId: "weather",
      config: { transport: "http", url: "https://mcp.acme.com/weather" },
      addOnly: true,
    });
  });

  it("leaves the hub page's Registry address, which would win over the Servers tab", async () => {
    renderPage("?hub=mcp&sub=registry");
    const menu = await openRowMenu("io.github.acme/weather");
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Use this server" }),
    );
    await screen.findByRole("dialog", { name: "Add MCP server" });
    await waitFor(() => expect(seen.search).toBe("?tab=servers"));
  });

  it("carries an SSE entry as an SSE server", async () => {
    renderPage();
    const menu = await openRowMenu("io.github.acme/Live_Scores");
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Use this server" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Add MCP server",
    });
    expect(within(dialog).getByLabelText(/Server ID/)).toHaveValue(
      "live_scores",
    );
    expect(within(dialog).getByText(/\(HTTP\+SSE\)/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Add server" }));
    expect(mockUpdateMutate.mock.calls[0][0]).toEqual({
      gatewayId: "gw-1",
      serverId: "live_scores",
      config: { transport: "sse", url: "https://mcp.acme.com/scores/sse" },
      addOnly: true,
    });
  });

  it("offers it on an approved entry from the official registry too", async () => {
    renderPage();
    const menu = await openRowMenu("io.modelcontextprotocol/everything");
    const use = within(menu).getByRole("menuitem", { name: "Use this server" });
    expect(use).not.toHaveAttribute("aria-disabled");
    // Edit and Remove keep the mirror's read-only rule.
    expect(
      within(menu).getByRole("menuitem", { name: "Edit" }),
    ).toHaveAttribute("aria-disabled", "true");
  });

  it("leaves the server ID empty when a server already has it", async () => {
    configQuery.current = {
      data: {
        mcp: {
          servers: {
            weather: { url: "https://old.example.com/mcp", transport: "http" },
          },
        },
      },
      isLoading: false,
    };
    renderPage();
    const menu = await openRowMenu("io.github.acme/weather");
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Use this server" }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Add MCP server",
    });
    expect(within(dialog).getByLabelText(/Server ID/)).toHaveValue("");
    expect(within(dialog).getByLabelText(/URL/)).toHaveValue(
      "https://mcp.acme.com/weather",
    );
  });

  it.each([
    ["a pending", "io.github.acme/tickets"],
    ["a rejected", "io.github.acme/legacy"],
  ])("does not offer it on %s entry", async (_, name) => {
    renderPage();
    const menu = await openRowMenu(name);
    expect(
      within(menu).queryByRole("menuitem", { name: "Use this server" }),
    ).toBeNull();
    expect(
      within(menu).getByRole("menuitem", { name: "Edit" }),
    ).toBeInTheDocument();
  });

  it("disables it on an approved entry with no remote URL, saying why", async () => {
    renderPage();
    const menu = await openRowMenu("io.github.acme/local-files");
    const use = within(menu).getByRole("menuitem", { name: "Use this server" });
    expect(use).toHaveAttribute("aria-disabled", "true");
    expect(
      use.closest('[aria-label="This entry has no remote URL to connect to"]'),
    ).not.toBeNull();
    fireEvent.click(use);
    expect(screen.queryByRole("dialog", { name: "Add MCP server" })).toBeNull();
    expect(seen.search).toBe("?tab=registry");
  });
});

describe("Registry Use this server, Member or Viewer", () => {
  it.each([3, 1, null])(
    "shows it disabled with the Owner or Admin only reason (level %s)",
    async (level) => {
      org.level = level;
      renderPage();
      const menu = await openRowMenu("io.github.acme/weather");
      const use = within(menu).getByRole("menuitem", {
        name: "Use this server",
      });
      expect(use).toHaveAttribute("aria-disabled", "true");
      expect(use.closest('[aria-label="Owner or Admin only"]')).not.toBeNull();
      fireEvent.mouseOver(use.closest('[aria-label="Owner or Admin only"]'));
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "Owner or Admin only",
      );
      fireEvent.click(use);
      expect(
        screen.queryByRole("dialog", { name: "Add MCP server" }),
      ).toBeNull();
      expect(seen.search).toBe("?tab=registry");
    },
  );

  it("keeps the menu's line on edit and remove", async () => {
    org.level = 3;
    renderPage();
    const menu = await openRowMenu("io.github.acme/weather");
    expect(
      within(menu).getByText(
        "Only an Owner or Admin can edit or remove entries.",
      ),
    ).toBeInTheDocument();
  });
});

describe("Servers tab add from the registry", () => {
  it("does not open the add form for a Member arriving with a registry entry", async () => {
    org.level = 3;
    renderMcp(
      <>
        <ServersTab gatewayId="gw-1" />
        <Probe />
      </>,
      {
        route: {
          pathname: "/dashboard/gateway/mcp",
          search: "?tab=servers&add=1",
          state: {
            mcpServerFromRegistry: {
              serverId: "weather",
              url: "https://mcp.acme.com/weather",
              transport: "http",
              registryName: "io.github.acme/weather",
              version: "1.2.0",
            },
          },
        },
      },
    );
    await waitFor(() => expect(seen.search).toBe("?tab=servers"));
    expect(screen.queryByRole("dialog", { name: "Add MCP server" })).toBeNull();
  });
});
