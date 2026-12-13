import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import { MCP_API } from "../api";
import CredentialsTab from "./CredentialsTab";
import { EVENT_TIME_CELL_STYLE } from "../../utils/eventTime";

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
const api = vi.hoisted(() => ({ get: vi.fn(), rows: null, mcp: null }));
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
  api.rows = null;
  api.mcp = null;
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: api.mcp || DEMO_MCP } } };
    if (url === MCP_API.credentials)
      return {
        data: {
          count: 1,
          next: null,
          previous: null,
          total_pages: 1,
          current_page: 1,
          results: api.rows || [KEY],
        },
      };
    throw new Error(`unexpected GET ${url}`);
  });
});

// At 1440 the dates must never sit clipped behind the pinned actions: the
// pinned column has a fixed width (a pinned column that flexes takes a share
// of the whole grid), and a date that does not fit wraps.
describe("Credentials grid at 1440 (r6b)", () => {
  it("pins the actions at a fixed width with no flex", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByTestId("ag-grid");
    const actions = grid.props.columnDefs.find(
      (col) => col.colId === "actions",
    );
    expect(actions.pinned).toBe("right");
    expect(actions.flex).toBe(0);
    expect(actions.width).toBeGreaterThan(0);
    expect(actions.minWidth).toBe(actions.width);
    expect(actions.maxWidth ?? actions.width).toBe(actions.width);
  });

  it("wraps the Created, Rotated and Last used dates instead of clipping them", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByTestId("ag-grid");
    for (const colId of ["created", "rotated", "used"]) {
      const col = grid.props.columnDefs.find((c) => c.colId === colId);
      expect(col.cellStyle).toMatchObject(EVENT_TIME_CELL_STYLE);
    }
  });

  it("keeps an OAuth row's action short enough for the pinned column", async () => {
    api.rows = [{ ...KEY, kind: "oauth", scope: "shared" }];
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    const link = await screen.findByRole("link", {
      name: "Manage shared account",
    });
    expect(link.textContent.length).toBeLessThanOrEqual(14);
  });

  it("gives each date column room for this year's date and time on one line", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByTestId("ag-grid");
    for (const colId of ["created", "rotated", "used"]) {
      const col = grid.props.columnDefs.find((c) => c.colId === colId);
      // "Nov 20, 10:00 AM" at 13 px (about 112 px) plus 2 x 8 px padding.
      expect(col.minWidth).toBeGreaterThanOrEqual(130);
      expect(col.cellStyle).toMatchObject({ paddingLeft: 8, paddingRight: 8 });
    }
  });
});

// D2: the empty vault with no servers is one tile with one primary action
// that goes where the user can add the server it asks for.
describe("Credentials empty state (r6b)", () => {
  it("offers Add server in the tile when no server exists yet", async () => {
    api.rows = [];
    api.mcp = { ...DEMO_MCP, servers: {} };
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByText("No stored credentials", {}, { timeout: 5000 });
    const buttons = await screen.findAllByRole("button", {
      name: "Add server",
    });
    expect(buttons).toHaveLength(1);
  });
});
