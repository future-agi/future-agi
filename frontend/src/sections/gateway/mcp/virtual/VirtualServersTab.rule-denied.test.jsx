import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import VirtualServersTab from "./VirtualServersTab";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "https://gateway.example.com/v1" },
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));
// The props the grid got last, so a test can read its column defs.
const grid = vi.hoisted(() => ({ props: null }));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return {
    AgGridReact: (props) => {
      grid.props = props;
      return MockAgGrid(props);
    },
  };
});

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const TOOLS = [
  { name: "mock__echo", server_id: "mock", upstream_name: "echo" },
  {
    name: "mock__delete_file",
    server_id: "mock",
    upstream_name: "delete_file",
  },
];

// Two candidates each. The gateway's tools/list leaves out a tool an access
// rule refuses (vserver.DeniedByRules): a rule with no match refuses it to
// every caller, one that names a key only to that key.
const MCP = {
  ...DEMO_MCP,
  servers: { mock: { url: "http://mock:8080/mcp", enabled: true } },
  virtual_servers: {
    "writes-denied": {
      title: "Writes denied",
      members: ["mock"],
      tools: { include: ["mock/echo", "mock/delete_file"] },
      access: { rules: [{ match: null, deny: ["mock/delete_*"] }] },
    },
    "reads-only-for-bot": {
      title: "Reads only for bot",
      members: ["mock"],
      access: {
        rules: [{ match: { key_ids: ["key_bot"] }, allow: ["mock/echo"] }],
      },
    },
  },
};

beforeEach(() => {
  grid.props = null;
  api.get.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: MCP } } };
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: TOOLS } };
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return {
        data: { result: { enabled: true, tools: 2, servers: [] } },
      };
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    throw new Error(`unexpected GET ${url}`);
  });
});

const toolsCell = (title) =>
  screen
    .getAllByRole("row")
    .find((row) => row.textContent.includes(title))
    .querySelector('[data-col="tools"]')
    .textContent.trim();

describe("Virtual servers list: tools an access rule refuses", () => {
  it("says how many candidates an access rule denies, so the count matches tools/list", async () => {
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    await screen.findAllByRole("row");
    expect(toolsCell("Writes denied")).toBe("2 (1 denied by an access rule)");
  });

  it("says when a rule denies a candidate only to some callers", async () => {
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    await screen.findAllByRole("row");
    expect(toolsCell("Reads only for bot")).toBe(
      "2 (1 denied to some callers by an access rule)",
    );
  });

  // The grid is narrow at desktop widths, so the note must wrap onto more
  // lines rather than be cut to "2 (1 deni…", and hovering shows all of it.
  it("shows the whole note in the desktop grid: the cell wraps and hover gives the full label", async () => {
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    await screen.findAllByRole("row");
    const tools = grid.props.columnDefs.find((col) => col.colId === "tools");
    expect(tools.wrapText).toBe(true);
    expect(tools.autoHeight).toBe(true);
    const data = grid.props.rowData.find(
      (row) => row.title === "Writes denied",
    );
    expect(tools.tooltipValueGetter?.({ data })).toBe(
      "2 (1 denied by an access rule)",
    );
  });
});
