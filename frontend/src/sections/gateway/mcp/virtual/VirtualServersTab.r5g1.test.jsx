import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import VirtualServersTab from "./VirtualServersTab";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "http://localhost:28490/v1" },
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));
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

const MCP = {
  ...DEMO_MCP,
  virtual_servers: {
    "support-desk": {
      title: "Support desk",
      servers: Object.keys(DEMO_MCP.servers || {}).slice(0, 1),
      access: { keys: ["key_5bed", "key_gone"] },
    },
  },
};

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
}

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
    if (url === "/agentcc/api-keys/")
      return {
        data: {
          result: [
            { gateway_key_id: "key_5bed", name: "support-bot" },
            { gateway_key_id: "key_77aa", name: "" },
          ],
        },
      };
    throw new Error(`unexpected GET ${url}`);
  });
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Virtual servers (r5 g1)", () => {
  it("fits a 1440 pane: column minimums sum under 1100", async () => {
    setNarrow(false);
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    await screen.findByTestId("ag-grid");
    const total = grid.props.columnDefs.reduce(
      (sum, col) => sum + (col.minWidth || 0),
      0,
    );
    expect(total).toBeLessThanOrEqual(1100);
  });

  it("is stacked cards below 640px, and a card opens the editor", async () => {
    setNarrow(true);
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    const card = await screen.findByTestId("stacked-row-card");
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(within(card).getByText("Support desk")).toBeInTheDocument();
    fireEvent.click(within(card).getByText("Support desk"));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("never shows a gateway key id in the key picker or its chips", async () => {
    setNarrow(false);
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByRole("row"));
    const drawer = await screen.findByRole("dialog");
    await waitFor(() =>
      expect(within(drawer).getByText("support-bot")).toBeInTheDocument(),
    );
    expect(within(drawer).getByText("Unknown key")).toBeInTheDocument();
    expect(drawer.textContent).not.toMatch(/key_5bed|key_gone/);
    fireEvent.click(within(drawer).getAllByRole("button", { name: "Open" })[0]);
    expect(await screen.findByText("Unnamed key")).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/key_77aa/);
  });
});
