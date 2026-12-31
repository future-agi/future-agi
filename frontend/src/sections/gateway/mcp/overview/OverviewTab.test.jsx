import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { useLocation } from "react-router-dom";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import { MCP_API } from "../api";
import OverviewTab from "./OverviewTab";

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "http://localhost:28490/v1" },
  }),
}));

const api = vi.hoisted(() => ({ get: vi.fn(), state: {}, admin: true }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: api.admin }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const toolsUrl = "/agentcc/gateways/gw-1/mcp-tools/";

const STATUS = {
  enabled: true,
  features: { tool_call_explorer: true, virtual_servers: true },
  sessions: 0,
  tools: 6,
  resources: 2,
  prompts: 1,
  servers: [
    {
      server_id: "crm-tools",
      healthy: true,
      tool_count: 2,
      last_refreshed_at: "2026-10-20T17:59:20Z",
    },
    {
      server_id: "support-tools",
      healthy: false,
      tool_count: 0,
      last_error: "initialize: http 404",
    },
  ],
};

const TOOLS = [
  { name: "find_account", server_id: "crm-tools" },
  { name: "delete_customer_data", server_id: "crm-tools" },
  { name: "open_ticket", server_id: "support-tools" },
];

beforeEach(() => {
  api.admin = true;
  api.state = {
    mcp: DEMO_MCP,
    status: STATUS,
    tools: TOOLS,
    calls: {
      next: null,
      results: [
        demoToolCall(),
        demoToolCall({
          id: 45,
          outcome: "denied",
          tool: "crm-tools__find_account",
          upstream_tool: "find_account",
          server_id: "crm-tools",
        }),
      ],
    },
  };
  api.get.mockReset();
  api.get.mockImplementation(async (url) => {
    if (api.state.errors?.includes(url))
      throw new Error("Temporarily unavailable");
    if (url === "/agentcc/gateways/gw-1/config/") {
      return { data: { result: { mcp: api.state.mcp } } };
    }
    if (url === "/agentcc/gateways/gw-1/mcp-status/") {
      return { data: { result: api.state.status } };
    }
    if (url === toolsUrl) return { data: { result: api.state.tools } };
    if (url === MCP_API.toolCalls) return { data: api.state.calls };
    throw new Error(`unexpected GET ${url}`);
  });
});

describe("OverviewTab recovery and setup", () => {
  const configUrl = "/agentcc/gateways/gw-1/config/";

  it("retries configuration without replacing a read failure with onboarding", async () => {
    api.state.errors = [configUrl];
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const retry = await screen.findByRole("button", {
      name: "Try loading server configuration again",
    });
    expect(screen.queryByText("Connect your first MCP server")).toBeNull();
    expect(
      within(screen.getByTestId("mcp-kpi-Servers")).queryByText("0 of 0"),
    ).toBeNull();
    expect(await screen.findByText("delete_customer_data")).toBeInTheDocument();
    api.state.errors = [];
    fireEvent.click(retry);
    expect(await screen.findByText("crm-tools")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Try loading server configuration again",
      }),
    ).toBeNull();
  });

  it("says that a Member's count holds only their own calls", async () => {
    api.admin = false;
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(
      await screen.findByTestId("mcp-kpi-Your tool calls, last 24 h"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("mcp-kpi-Tool calls, last 24 h")).toBeNull();
  });

  it("opens the Call log, not Analytics, from the recent tool calls", async () => {
    const Address = () => {
      const { pathname, search } = useLocation();
      return <output aria-label="Address">{pathname + search}</output>;
    };
    renderMcp(
      <>
        <OverviewTab gatewayId="gw-1" />
        <Address />
      </>,
    );
    await screen.findByText("delete_customer_data");
    fireEvent.click(screen.getByText("View all"));
    expect(screen.getByLabelText("Address")).toHaveTextContent(
      "/dashboard/gateway/mcp?tab=calls&sub=log",
    );
  });

  it("retries calls independently and never reports a failed read as zero history", async () => {
    api.state.errors = [MCP_API.toolCalls];
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const retry = await screen.findByRole("button", {
      name: "Try loading tool calls again",
    });
    expect(screen.getByText("crm-tools")).toBeInTheDocument();
    expect(screen.queryByText("No tool call in the last 24 hours.")).toBeNull();
    expect(
      within(screen.getByTestId("mcp-kpi-Tool calls, last 24 h")).getByText(
        "Unavailable",
      ),
    ).toBeInTheDocument();
    api.state.errors = [];
    fireEvent.click(retry);
    expect(await screen.findByText("delete_customer_data")).toBeInTheDocument();
  });

  it("keeps independent call recovery visible when configuration is genuinely empty", async () => {
    api.state.mcp = { servers: {} };
    api.state.errors = [MCP_API.toolCalls];
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(
      await screen.findByRole("button", {
        name: "Try loading tool calls again",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Connect your first MCP server"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No tool call in the last 24 hours.")).toBeNull();
  });

  it("labels retained server and call data stale after failed refreshes", async () => {
    const { client } = renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(await screen.findByText("delete_customer_data")).toBeInTheDocument();
    api.state.errors = [configUrl, MCP_API.toolCalls];
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["agentcc-gateway-config"] });
      await client.invalidateQueries({ queryKey: ["agentcc-mcp-tool-calls"] });
    });
    expect(
      await screen.findByText(/Server configuration is stale/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Tool call history is stale/)).toBeInTheDocument();
    expect(screen.getByText("crm-tools")).toBeInTheDocument();
    expect(screen.getByText("delete_customer_data")).toBeInTheDocument();
  });

  // An absent catalog switch is not off: only a status that says false hides
  // the catalog link, and only once that status has answered.
  it.each([true, false, undefined])(
    "offers catalog navigation unless the switch is off (%s)",
    async (catalog) => {
      api.state.mcp = { servers: {} };
      api.state.status = { ...STATUS, features: { catalog } };
      const seen = {};
      function Location() {
        const location = useLocation();
        seen.url = `${location.pathname}${location.search}`;
        return null;
      }
      const { client } = renderMcp(
        <>
          <OverviewTab gatewayId="gw-1" />
          <Location />
        </>,
      );
      await screen.findByText("Connect your first MCP server");
      await waitFor(() =>
        expect(api.get).toHaveBeenCalledWith(
          expect.stringContaining("mcp-status"),
          expect.anything(),
        ),
      );
      await waitFor(() =>
        expect(
          client.getQueryState(["agentcc-mcp-status", "gw-1"])?.status,
        ).toBe("success"),
      );
      const browse = screen.queryByRole("button", {
        name: "Browse connectors",
      });
      if (catalog !== false) {
        expect(
          await screen.findByRole("button", { name: "Browse connectors" }),
        ).toBeEnabled();
        fireEvent.click(
          screen.getByRole("button", { name: "Browse connectors" }),
        );
        expect(seen.url).toBe("/dashboard/gateway/connectors");
      } else expect(browse).toBeNull();
      expect(
        api.get.mock.calls.some(([url]) => url === MCP_API.toolCalls),
      ).toBe(false);
    },
  );

  it("keeps deployment-off separate from empty setup and makes no history call", async () => {
    api.state.mcp = { servers: {} };
    api.state.status = {
      ...STATUS,
      enabled: false,
      reason: "gateway_mcp_disabled",
    };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(
      await screen.findByText(/Live MCP operations are unavailable/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Browse connectors" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Add server" })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Try loading tool calls again" }),
    ).toBeNull();
    expect(api.get.mock.calls.some(([url]) => url === MCP_API.toolCalls)).toBe(
      false,
    );
  });

  it("gives members guidance rather than an add-server action", async () => {
    api.admin = false;
    api.state.mcp = { servers: {} };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(
      await screen.findByText(/Ask an Owner or Admin to add/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add server" })).toBeNull();
  });
});

describe("OverviewTab", () => {
  it("sums up servers, tools, virtual servers and the last day's calls", async () => {
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const servers = await screen.findByTestId("mcp-kpi-Servers");
    expect(await within(servers).findByText("1 of 2")).toBeInTheDocument();
    const tools = within(screen.getByTestId("mcp-kpi-Tools"));
    // As the lines below say: the broken server serves none of its tools.
    expect(await tools.findByText("2")).toBeInTheDocument();
    expect(tools.getByText("from 1 server")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("mcp-kpi-Virtual servers")).getByText("1"),
    ).toBeInTheDocument();
    const calls = await screen.findByTestId("mcp-kpi-Tool calls, last 24 h");
    expect(await within(calls).findByText("2")).toBeInTheDocument();
    expect(within(calls).getByText("1 not successful")).toBeInTheDocument();
  });

  // What the status API answers for a server today: that it is configured,
  // without its health or a tool count.
  it("counts the live tools of a server whose status says only that it is configured", async () => {
    api.state.status = {
      ...STATUS,
      tools: 0,
      servers: [
        { id: "crm-tools", status: "configured" },
        { id: "support-tools", status: "configured" },
      ],
    };
    api.state.tools = TOOLS.slice(0, 1);
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const servers = await screen.findByTestId("mcp-kpi-Servers");
    expect(await within(servers).findByText("2")).toBeInTheDocument();
    expect(within(servers).getByText("configured")).toBeInTheDocument();
    const tools = within(screen.getByTestId("mcp-kpi-Tools"));
    expect(await tools.findByText("1")).toBeInTheDocument();
    expect(tools.getByText("from 1 server")).toBeInTheDocument();
    expect(await screen.findByText(/ · 1 tool$/)).toBeInTheDocument();
    expect(screen.getByText(/ · 0 tools$/)).toBeInTheDocument();
    expect(screen.queryByText(/null/)).toBeNull();
  });

  it("adds up the counts that the servers' lines show", async () => {
    api.state.status = {
      ...STATUS,
      servers: [
        { id: "crm-tools", healthy: true, tool_count: 5 },
        { id: "support-tools", healthy: true, tool_count: 2 },
      ],
    };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const tools = within(await screen.findByTestId("mcp-kpi-Tools"));
    expect(await tools.findByText("7")).toBeInTheDocument();
    expect(tools.getByText("from 2 servers")).toBeInTheDocument();
    expect(screen.getByText(/ · 5 tools$/)).toBeInTheDocument();
    expect(screen.getByText(/ · 2 tools$/)).toBeInTheDocument();
  });

  it("says the tool count is unknown when the tool list cannot be read", async () => {
    api.state.status = {
      ...STATUS,
      servers: [{ id: "crm-tools", status: "configured" }],
    };
    api.state.errors = [toolsUrl];
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const tools = within(await screen.findByTestId("mcp-kpi-Tools"));
    expect(await tools.findByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByText(/null| tools?$/)).toBeNull();
  });

  it("counts the servers that are turned on and names the ones reported broken", async () => {
    const server = (name, enabled = true) => ({
      url: `http://demo-upstream:8080/${name}`,
      enabled,
    });
    api.state.mcp = {
      ...DEMO_MCP,
      servers: { a: server("a"), b: server("b"), off: server("off", false) },
    };
    const report = (...servers) => {
      api.state.status = { ...STATUS, servers };
    };
    const tile = async (value, hint) => {
      const { unmount } = renderMcp(<OverviewTab gatewayId="gw-1" />);
      const servers = await screen.findByTestId("mcp-kpi-Servers");
      expect(await within(servers).findByText(value)).toBeInTheDocument();
      expect(within(servers).getByText(hint)).toBeInTheDocument();
      unmount();
    };
    report({ id: "a", status: "configured" }, { id: "b", healthy: false });
    await tile("2", "configured, 1 unhealthy");
    report({ id: "a", status: "configured" }, { id: "b", healthy: true });
    await tile("2", "configured, 1 healthy");
    report({ id: "a", healthy: true }, { id: "b", healthy: false });
    await tile("1 of 2", "healthy");
    api.state.mcp = { ...DEMO_MCP, servers: { off: server("off", false) } };
    await tile("1", "disabled");
  });

  it("does not ask for the tools of a gateway that cannot be reached", async () => {
    api.state.status = { ...STATUS, reason: "gateway_unreachable" };
    const { client } = renderMcp(<OverviewTab gatewayId="gw-1" />);
    const tools = within(await screen.findByTestId("mcp-kpi-Tools"));
    expect(await tools.findByText("Unknown")).toBeInTheDocument();
    expect(api.get.mock.calls.map(([url]) => url)).not.toContain(toolsUrl);
    // The tile says that the count is unknown, so no message pops up as well.
    const query = client
      .getQueryCache()
      .find({ queryKey: ["agentcc-mcp-tools", "gw-1"] });
    expect(query.meta).toEqual({ errorHandled: true });
  });

  it("reports no virtual servers without promising future availability", async () => {
    api.state.mcp = { ...DEMO_MCP, virtual_servers: {} };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const servers = await screen.findByTestId("mcp-kpi-Virtual servers");
    expect(await within(servers).findByText("0")).toBeInTheDocument();
    expect(within(servers).getByText("none").textContent).toBe("none");
  });

  it("shows an unhealthy server's last error instead of hiding why", async () => {
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(await screen.findByText("initialize: http 404")).toBeInTheDocument();
    expect(screen.getByText("Unhealthy")).toBeInTheDocument();
  });

  it("gives clients the endpoints to connect to", async () => {
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("http://localhost:28490/mcp"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("http://localhost:28490/mcp/v/support-desk"),
    ).toBeInTheDocument();
  });

  it("counts a full page of calls as a floor, not a total", async () => {
    api.state.calls = {
      next: "http://x/?cursor=abc",
      results: [demoToolCall()],
    };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const calls = await screen.findByTestId("mcp-kpi-Tool calls, last 24 h");
    expect(await within(calls).findByText("1+")).toBeInTheDocument();
  });

  // The API answers a Member with their own calls only
  // (futureagi/agentcc/views/mcp_tool_calls.py).
  it("tells a member the call count is of their own calls", async () => {
    api.admin = false;
    api.state.calls = { next: null, previous: null, results: [] };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const calls = await screen.findByTestId("mcp-kpi-Your tool calls, last 24 h");
    expect(await within(calls).findByText("0")).toBeInTheDocument();
    expect(
      await screen.findByText(
        "No tool call is recorded for you in the last 24 hours. Only an organization Owner or Admin sees other people's calls.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("No tool call in the last 24 hours.")).toBeNull();
  });

  it("starts an org with no servers at adding one", async () => {
    api.state.mcp = { servers: {} };
    api.state.status = { enabled: false, servers: [] };
    api.state.calls = { next: null, results: [] };
    const seen = {};
    const Probe = () => {
      const location = useLocation();
      seen.url = `${location.pathname}${location.search}`;
      return null;
    };
    renderMcp(
      <>
        <OverviewTab gatewayId="gw-1" />
        <Probe />
      </>,
      { route: "/dashboard/gateway/mcp" },
    );
    expect(
      await screen.findByText("Connect your first MCP server"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add server" }));
    expect(seen.url).toBe("/dashboard/gateway/mcp?tab=servers&add=1");
  });
});

describe("OverviewTab long names", () => {
  it("shows a cut tool name and its server line in full on hover", async () => {
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    const tool = await screen.findByText("delete_customer_data");
    expect(tool).toHaveAttribute("title", "delete_customer_data");
    const line = screen.getByText(/^support-tools · /);
    expect(line).toHaveAttribute("title", line.textContent);
  });
});

// The status read gives the server health and says whether the gateway can be
// reached. While it fails, the page says health and tool counts are unknown,
// the banner's word, rather than counts nobody read; a status that was read
// keeps its counts.
describe("OverviewTab while the MCP status cannot be read", () => {
  const statusUrl = "/agentcc/gateways/gw-1/mcp-status/";
  const oneServer = {
    servers: { "crm-tools": DEMO_MCP.servers["crm-tools"] },
  };
  const tile = (name) => within(screen.getByTestId(`mcp-kpi-${name}`));

  it("says the server and tool counts and the server health are unknown", async () => {
    api.state.mcp = oneServer;
    api.state.errors = [statusUrl];
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    await waitFor(() =>
      expect(tile("Servers").getByText("Unknown")).toBeInTheDocument(),
    );
    expect(tile("Servers").queryByText("0 of 1")).toBeNull();
    expect(tile("Tools").getByText("Unknown")).toBeInTheDocument();
    expect(tile("Tools").queryByText("3")).toBeNull();
    expect(screen.getByText("Status unknown")).toBeInTheDocument();
    expect(screen.queryByText("Not connected")).toBeNull();
  });

  it("says the counts are unknown once a status refresh fails", async () => {
    const { client } = renderMcp(<OverviewTab gatewayId="gw-1" />);
    await waitFor(() =>
      expect(tile("Servers").getByText("1 of 2")).toBeInTheDocument(),
    );
    expect(screen.getByText("Healthy")).toBeInTheDocument();
    api.state.errors = [statusUrl];
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["agentcc-mcp-status"] });
    });
    await waitFor(() =>
      expect(tile("Servers").getByText("Unknown")).toBeInTheDocument(),
    );
    expect(tile("Tools").getByText("Unknown")).toBeInTheDocument();
    expect(screen.getAllByText("Status unknown")).toHaveLength(2);
    expect(screen.queryByText("Healthy")).toBeNull();
    expect(screen.queryByText("Unhealthy")).toBeNull();
  });

  it("keeps the counts and Not connected when the status is read and no server is healthy", async () => {
    api.state.mcp = oneServer;
    api.state.tools = [];
    api.state.status = {
      enabled: true,
      tools: 0,
      resources: 0,
      prompts: 0,
      servers: [],
    };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    await waitFor(() =>
      expect(tile("Servers").getByText("0 of 1")).toBeInTheDocument(),
    );
    expect(tile("Servers").getByText("healthy")).toBeInTheDocument();
    expect(await tile("Tools").findByText("0")).toBeInTheDocument();
    expect(tile("Tools").getByText("from 0 servers")).toBeInTheDocument();
    expect(screen.getByText("Not connected")).toBeInTheDocument();
    expect(screen.queryByText("Status unknown")).toBeNull();
    expect(screen.queryByText("Unknown")).toBeNull();
  });

  // The rows mcp-status answers (test_mcp_console_live_values.py): the saved
  // server with the gateway's row, or alone when the gateway gave no status.
  it("counts the servers and tools of the gateway's answer", async () => {
    api.state.status = {
      ...STATUS,
      tools: 1,
      resources: 0,
      prompts: 0,
      servers: [
        {
          id: "crm-tools",
          status: "configured",
          server_id: "crm-tools",
          era: "auto",
          transport: "http",
          healthy: true,
          tool_count: 1,
          last_refreshed_at: "2026-12-24T10:00:00Z",
        },
        // Saved a moment ago: the gateway has not reached it yet.
        {
          id: "support-tools",
          status: "configured",
          server_id: "support-tools",
          era: "auto",
          transport: "http",
          tool_count: 0,
        },
      ],
    };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    await waitFor(() =>
      expect(tile("Servers").getByText("2")).toBeInTheDocument(),
    );
    expect(tile("Servers").getByText("configured, 1 healthy")).toBeInTheDocument();
    expect(await tile("Tools").findByText("1")).toBeInTheDocument();
    expect(await screen.findByText(/ · 1 tool$/)).toBeInTheDocument();
    expect(screen.getByText(/ · 0 tools$/)).toBeInTheDocument();
    expect(screen.getByText("Configured")).toBeInTheDocument();
    expect(screen.queryByText("Unhealthy")).toBeNull();
  });

  // The row mcp-status answers for a per_user server with one person signed in.
  const perUserRow = {
    id: "crm-tools",
    status: "configured",
    server_id: "crm-tools",
    era: "auto",
    transport: "http",
    healthy: true,
  };
  const noTools = { ...STATUS, tools: 0, resources: 0, prompts: 0 };

  it("gives no tool count for a server each person signs in to", async () => {
    api.state.mcp = oneServer;
    api.state.status = { ...noTools, servers: [perUserRow] };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    await waitFor(() =>
      expect(tile("Servers").getByText("1 of 1")).toBeInTheDocument(),
    );
    expect(await tile("Tools").findByText("Unknown")).toBeInTheDocument();
    expect(tile("Tools").getByText("Each person signs in")).toBeInTheDocument();
    expect(await screen.findByText("Healthy")).toBeInTheDocument();
    expect(screen.queryByText(/ tools$/)).toBeNull();
  });

  it("does not add up to 0 tools beside a server each person signs in to", async () => {
    api.state.status = {
      ...noTools,
      servers: [
        perUserRow,
        {
          ...perUserRow,
          id: "support-tools",
          server_id: "support-tools",
          healthy: false,
          tool_count: 0,
          last_error: "initialize: http 404",
        },
      ],
    };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    await waitFor(() =>
      expect(tile("Servers").getByText("1 of 2")).toBeInTheDocument(),
    );
    expect(await tile("Tools").findByText("Unknown")).toBeInTheDocument();
    expect(await screen.findByText(/ · 0 tools$/)).toBeInTheDocument();
  });

  it("counts configured servers and live tools when the gateway gave no server's status", async () => {
    api.state.status = {
      ...STATUS,
      tools: 0,
      resources: 0,
      prompts: 0,
      servers: [
        { id: "crm-tools", status: "configured" },
        { id: "support-tools", status: "configured" },
      ],
    };
    renderMcp(<OverviewTab gatewayId="gw-1" />);
    await waitFor(() =>
      expect(tile("Servers").getByText("2")).toBeInTheDocument(),
    );
    expect(tile("Servers").getByText("configured")).toBeInTheDocument();
    expect(await tile("Tools").findByText("3")).toBeInTheDocument();
    expect(tile("Tools").getByText("from 2 servers")).toBeInTheDocument();
    expect(await screen.findAllByText("Configured")).toHaveLength(2);
    expect(screen.queryByText(/null/)).toBeNull();
  });
});
