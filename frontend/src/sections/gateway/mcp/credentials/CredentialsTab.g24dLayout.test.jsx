import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import { MCP_API } from "../api";
import CredentialsTab from "./CredentialsTab";

const grid = vi.hoisted(() => ({ props: null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return {
    AgGridReact: (props) => {
      grid.props = props;
      return MockAgGrid(props);
    },
  };
});
vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));
const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});
vi.mock("../hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({
    catalog: true,
    credentialVault: true,
    virtualServers: true,
    catalogConnect: true,
  }),
  useMCPReleaseGuard: () => () => {},
  useMCPWriteHold: () => ({ held: false, failed: false, retry: () => {} }),
}));

const KEY = {
  id: "5b0b3c2e-1d1f-4b8e-9b1a-6f0f2b9d7a11",
  server_id: "crm-tools",
  scope: "shared",
  kind: "api_key",
  header_name: "X-CRM-Key",
  status: "active",
  version: 2,
  label: "CRM prod",
  created_at: "2026-10-18T10:00:00Z",
  rotated_at: "2026-10-19T10:00:00Z",
  last_used_at: null,
};

beforeEach(() => {
  grid.props = null;
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (url === MCP_API.credentials)
      return {
        data: {
          count: 1,
          next: null,
          previous: null,
          total_pages: 1,
          current_page: 1,
          results: [KEY],
        },
      };
    throw new Error(`unexpected GET ${url}`);
  });
});

describe("Credentials grid (G-24d)", () => {
  it("fits a 1440 pane, so Rotated is not clipped behind the pinned actions", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByTestId("ag-grid");
    const total = grid.props.columnDefs.reduce(
      (sum, col) => sum + (col.minWidth || 0),
      0,
    );
    expect(total).toBeLessThanOrEqual(1050);
    expect(grid.props.columnDefs.some((col) => col.colId === "version")).toBe(
      false,
    );
    expect(grid.props.columnDefs.some((col) => col.colId === "version")).toBe(
      false,
    );
  });
});

describe("Credentials loading at 390 (ux-r5-g1)", () => {
  it("previews stacked cards, not a grid, while the first load runs", async () => {
    const original = window.matchMedia;
    window.matchMedia = vi.fn((query) => ({
      matches: /max-width:\s*639/.test(query),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    const impl = api.get.getMockImplementation();
    api.get.mockImplementation(async (url, ...rest) => {
      if (url === MCP_API.credentials) return new Promise(() => {});
      return impl(url, ...rest);
    });
    try {
      renderMcp(<CredentialsTab gatewayId="gw-1" />);
      expect(await screen.findByTestId("stacked-cards-skeleton")).toBeTruthy();
      expect(screen.queryByTestId("ag-grid")).toBeNull();
    } finally {
      window.matchMedia = original;
    }
  });
});
