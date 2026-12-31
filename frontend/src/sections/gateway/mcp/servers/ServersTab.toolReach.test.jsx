import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ServersTab from "./ServersTab";

// The line under the server cards says where agents get the tools, for the
// organization's saved access (resolveVirtualServer, hook_vserver.go).

const { config } = vi.hoisted(() => ({ config: { mcp: {} } }));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: config, isLoading: false }),
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { enabled: true, servers: [] } }),
  useMCPTools: () => ({ data: [], isLoading: false }),
  useMCPResources: () => ({ data: [] }),
  useMCPPrompts: () => ({ data: [] }),
  useRemoveMCPServer: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMCPServer: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useMCPCredentials", () => ({
  useMCPCredentials: () => ({ data: { rows: [], count: 0 } }),
}));
vi.mock("../hooks/useMCPToolCalls", () => ({
  useMCPToolCalls: () => ({ data: { pages: [] }, isLoading: false }),
}));

const SERVER = { orders: { url: "http://orders:9000/mcp", transport: "http" } };
// The catalog record under either spelling the config API reads and returns
// as stored (_CATALOG_REF_KEYS, agentcc/serializers/org_config.py).
const connector = (key) => ({
  "aws-docs": { url: "https://aws.test/mcp", [key]: "aws/docs@1.0.0" },
});
const virtual = (default_for_org) => ({
  "orders-vs": {
    title: "Orders",
    members: ["orders"],
    access: { keys: ["key_orders"], agents: null, default_for_org },
  },
});

const line = (mcp) => {
  config.mcp = { enabled: true, ...mcp };
  renderMcp(<ServersTab gatewayId="default" />);
  return screen.getByText(/^\d+ of \d+ servers?\./).textContent;
};

describe("ServersTab: where agents get the tools", () => {
  it.each([
    ["no access saved", {}],
    ["a virtual server for one key", { virtual_servers: virtual(null) }],
    ["the access default deny", { access: { default: "deny" } }],
  ])(
    "says the organization's endpoint serves none by default: %s",
    (_, saved) => {
      const text = line({ servers: SERVER, ...saved });
      expect(text).toBe(
        "1 of 1 server. The organization's MCP endpoint serves no tools by default. Agents get a server's tools through a virtual server that includes it, or at the endpoint once that virtual server is the Organization default.",
      );
    },
  );

  it("names the default virtual server's tools once there is one", () => {
    const text = line({
      servers: SERVER,
      access: { default: "allow" },
      virtual_servers: virtual(true),
    });
    expect(text).toBe(
      "1 of 1 server. The organization's MCP endpoint serves the tools of its default virtual server. Agents get any other server's tools through a virtual server that includes it.",
    );
  });

  it("says each server's tools are at the endpoint under the access default allow", () => {
    const text = line({ servers: SERVER, access: { default: "allow" } });
    expect(text).toBe(
      "1 of 1 server. Each server's tools reach agents as <server>__<tool> at the organization's MCP endpoint; virtual servers narrow them per agent.",
    );
  });

  it.each(["catalog_ref", "catalogRef"])(
    "leaves a connector from the catalog out of that, saved with %s",
    (key) => {
      const text = line({
        servers: { ...SERVER, ...connector(key) },
        access: { default: "allow" },
      });
      expect(text).toMatch(
        /Agents get a connector's tools through its own virtual server only\.$/,
      );
    },
  );
});
