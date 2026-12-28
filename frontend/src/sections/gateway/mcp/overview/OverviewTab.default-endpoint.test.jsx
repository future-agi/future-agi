import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router-dom";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import { MCP_API } from "../api";
import { orgDefaultServesNone } from "../virtual/virtualServers";
import OverviewTab from "./OverviewTab";

// /mcp stands first among the addresses, as "Organization default". For a new
// organization it lists no tools: the page says so there, and what to do.
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "https://gateway.example.com/v1" },
  }),
}));
const api = vi.hoisted(() => ({ get: vi.fn(), state: {} }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: api.state.admin }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const SERVES_NONE =
  /This address lists no tools yet, except to a key bound to a virtual server\./;
const DESK = DEMO_MCP.virtual_servers["support-desk"];
const defaultDesk = {
  "support-desk": { ...DESK, access: { default_for_org: true } },
};
const catalogServer = { crm: { url: "https://x", catalog_ref: "crm/mcp@1" } };

beforeEach(() => {
  api.state = {
    admin: true,
    mcp: { ...DEMO_MCP, access: undefined },
    virtual: true,
  };
  api.get.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: api.state.mcp } } };
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return {
        data: {
          result: {
            enabled: true,
            features: {
              tool_call_explorer: true,
              virtual_servers: api.state.virtual,
            },
            servers: [],
          },
        },
      };
    if (url === MCP_API.toolCalls) return { data: { next: null, results: [] } };
    throw new Error(`unexpected GET ${url}`);
  });
});

function Where() {
  return <output aria-label="where">{useLocation().search}</output>;
}

const open = async (first = "https://gateway.example.com/mcp") => {
  renderMcp(
    <>
      <OverviewTab gatewayId="gw-1" />
      <Where />
    </>,
  );
  await screen.findByText(first);
};

describe("the Organization default address on the MCP overview", () => {
  it("tells an admin that it lists no tools, and leads to the virtual servers", async () => {
    await open();
    expect(await screen.findByText(SERVES_NONE)).toHaveTextContent(
      "Make a virtual server the Organization default, or give clients a virtual server's own address.",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Open virtual servers" }),
    );
    expect(screen.getByLabelText("where")).toHaveTextContent("?tab=virtual");
  });

  it("tells a member whom to ask", async () => {
    api.state.admin = false;
    await open();
    expect(await screen.findByText(SERVES_NONE)).toHaveTextContent(
      "ask an Owner or Admin to make one the Organization default.",
    );
  });

  it("offers no virtual servers where the deployment has none", async () => {
    api.state.virtual = false;
    await open();
    expect(await screen.findByText(SERVES_NONE)).toHaveTextContent(
      "Virtual servers are not available in this deployment.",
    );
    expect(
      screen.queryByRole("button", { name: "Open virtual servers" }),
    ).toBeNull();
  });

  it("says nothing where a virtual server is the Organization default", async () => {
    api.state.mcp = { ...api.state.mcp, virtual_servers: defaultDesk };
    await open();
    expect(screen.queryByText(SERVES_NONE)).toBeNull();
  });

  it("leaves it at the first step while there is no server", async () => {
    api.state.mcp = { enabled: true, servers: {} };
    await open("Connect your first MCP server");
    expect(screen.queryByText(SERVES_NONE)).toBeNull();
  });
});

describe("orgDefaultServesNone", () => {
  const servers = DEMO_MCP.servers;
  const allow = { default: "allow" };
  it.each([
    ["no access default", { servers }, true],
    ["access default Deny", { servers, access: { default: "deny" } }, true],
    ["access default Allow", { servers, access: allow }, false],
    ["Allow, before any server", { access: allow }, false],
    [
      "Allow, but only connectors",
      { servers: catalogServer, access: allow },
      true,
    ],
    [
      "Allow, connectors and an own server",
      { servers: { ...catalogServer, ...servers }, access: allow },
      false,
    ],
    [
      "connectors behind a default virtual server",
      { servers: catalogServer, virtual_servers: defaultDesk },
      false,
    ],
  ])("with %s: %s", (_label, mcp, none) => {
    expect(orgDefaultServesNone(mcp)).toBe(none);
  });
});
