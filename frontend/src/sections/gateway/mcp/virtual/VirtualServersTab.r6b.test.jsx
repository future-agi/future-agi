import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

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
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
const api = vi.hoisted(() => ({ get: vi.fn(), pendingConfig: false }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const MCP = {
  ...DEMO_MCP,
  virtual_servers: {
    "support-desk": {
      title: "Support desk",
      members: ["crm-tools"],
      access: { keys: ["key_5bed"] },
    },
  },
};

const original = window.matchMedia;
beforeEach(() => {
  api.pendingConfig = false;
  api.get.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/") {
      if (api.pendingConfig) return new Promise(() => {});
      return { data: { result: { mcp: MCP } } };
    }
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return { data: { result: { enabled: true, tools: 0, servers: [] } } };
    if (url === "/agentcc/api-keys/")
      return {
        data: { result: [{ gateway_key_id: "key_5bed", name: "support-bot" }] },
      };
    throw new Error(`unexpected GET ${url}`);
  });
  window.matchMedia = vi.fn((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
});
afterEach(() => {
  window.matchMedia = original;
});

// Shell contract 5: below 640 px a table is stacked cards, loading too, with
// two or three meta lines and no sideways scroll.
describe("Virtual servers at 390 (r6b)", () => {
  it("shows card skeletons, not the grid, while the config loads", async () => {
    api.pendingConfig = true;
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    expect(
      await screen.findByTestId("stacked-cards-skeleton"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
  });

  it("gives a card at most three meta lines", async () => {
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    const card = await screen.findByTestId("stacked-row-card");
    const title = within(card).getByText("Support desk");
    const lines = Array.from(title.parentElement.children).slice(1);
    expect(lines.length).toBeLessThanOrEqual(3);
    expect(card).toHaveTextContent("support-desk");
    expect(card).toHaveTextContent("crm-tools");
    expect(card).toHaveTextContent(/Tool candidates/i);
    expect(card).toHaveTextContent("Who can use it");
  });
});
