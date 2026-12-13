import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import { MCP_API } from "../api";
import CredentialsTab from "./CredentialsTab";

const org = vi.hoisted(() => ({ level: 8 }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
const api = vi.hoisted(() => ({ get: vi.fn(), rows: [] }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

// Local-time instants, so the runner's zone does not matter.
const local = (...args) => new Date(...args).toISOString();
const CREDENTIAL = {
  id: "5b0b3c2e-1d1f-4b8e-9b1a-6f0f2b9d7a11",
  server_id: "crm-tools",
  scope: "shared",
  kind: "api_key",
  header_name: "X-CRM-Key",
  status: "active",
  version: 2,
  label: "CRM prod",
  created_at: local(2026, 9, 18, 10, 0, 0), // Oct 18
  rotated_at: local(2026, 10, 22, 6, 41, 0), // today
  last_used_at: local(2025, 11, 3, 16, 5, 0), // last year
  has_value: true,
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 10, 22, 9, 0, 0));
  org.level = 8;
  api.rows = [CREDENTIAL];
  api.get.mockReset().mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (url === MCP_API.credentials)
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
    throw new Error(`unexpected GET ${url}`);
  });
});
afterEach(() => vi.useRealTimers());

describe("CredentialsTab (G2)", () => {
  it("renders created, rotated and last used as <time> in the ruled format", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    const row = await screen.findByRole("row");
    const cell = (col) => row.querySelector(`[data-col="${col}"]`);
    const created = cell("created").querySelector("time");
    expect(created).not.toBeNull();
    expect(created).toHaveTextContent("Oct 18, 10:00 AM");
    expect(created).toHaveAttribute("title");
    expect(created.getAttribute("title")).not.toBe("");
    expect(cell("rotated").querySelector("time")).toHaveTextContent("06:41 AM");
    expect(cell("used").querySelector("time")).toHaveTextContent(
      "Dec 3, 2025, 04:05 PM",
    );
    expect(row.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T/);
  });

  it("empty list: one Add credential (filled) in the tile, none in a header", async () => {
    api.rows = [];
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByText("No stored credentials");
    const buttons = screen.getAllByRole("button", { name: "Add credential" });
    expect(buttons).toHaveLength(1);
    expect(buttons[0].className).toMatch(/MuiButton-contained/);
  });

  it("non-empty list: the header's Add credential is shown", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByRole("row");
    expect(
      screen.getAllByRole("button", { name: "Add credential" }),
    ).toHaveLength(1);
  });

  it("empty list, user cannot create: no Add credential anywhere", async () => {
    org.level = 3;
    api.rows = [];
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByText("No stored credentials");
    expect(screen.queryByRole("button", { name: "Add credential" })).toBeNull();
    expect(within(document.body).queryByRole("alert")).toBeNull();
  });
});
