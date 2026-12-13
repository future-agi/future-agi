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

// One virtual server with no member servers chosen yet, as on a fresh setup.
const MCP = {
  ...DEMO_MCP,
  virtual_servers: {
    "support-vs": { title: "Support agent", members: [] },
  },
};

beforeEach(() => {
  grid.props = null;
  api.get.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: MCP } } };
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return { data: { result: { enabled: true, tools: 0, servers: [] } } };
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    throw new Error(`unexpected GET ${url}`);
  });
});

const col = (id) => grid.props.columnDefs.find((c) => c.colId === id);

describe("Virtual servers table at 1440", () => {
  it("says a virtual server with no servers chosen serves none", async () => {
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    await screen.findByRole("row");
    const cell = document.querySelector('[data-col="members"]');
    expect(cell.textContent.trim()).toBe("None chosen");
  });

  it("wraps long cells and headers instead of cutting them", async () => {
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    await screen.findByRole("row");
    ["title", "members", "access", "endpoint"].forEach((id) => {
      expect(col(id).wrapText).toBe(true);
      expect(col(id).autoHeight).toBe(true);
    });
    const defaults = grid.props.defaultColDef;
    expect(defaults.wrapHeaderText).toBe(true);
    expect(defaults.autoHeaderHeight).toBe(true);
  });

  it("gives the Status chip room for 'No candidates'", async () => {
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    await screen.findByRole("row");
    expect(col("status").minWidth).toBeGreaterThanOrEqual(150);
  });

  it("grows to its rows, leaving no gap before the footnote", async () => {
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    await screen.findByRole("row");
    expect(grid.props.domLayout).toBe("autoHeight");
  });
});
