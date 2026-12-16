import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import { MCP_API } from "../api";
import CredentialsTab from "./CredentialsTab";

// With the credential vault switched off the tab says so and offers no write.

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
const api = vi.hoisted(() => ({ get: vi.fn(), vault: false }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

beforeEach(() => {
  api.get.mockReset().mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return {
        data: {
          result: { enabled: true, features: { credential_vault: api.vault } },
        },
      };
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { result: { mcp: DEMO_MCP } } };
    if (url === MCP_API.credentials)
      return {
        data: {
          count: 0,
          next: null,
          previous: null,
          total_pages: 1,
          current_page: 1,
          results: [],
        },
      };
    throw new Error(`unexpected GET ${url}`);
  });
});

describe("CredentialsTab with the vault off", () => {
  it("says it is not available here and offers no Add credential", async () => {
    api.vault = false;
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("Not available in this deployment"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/credential vault is switched off for this deployment/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("No stored credentials")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add credential" })).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("still offers Add credential with the vault on", async () => {
    api.vault = true;
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByText("No stored credentials");
    await waitFor(() =>
      expect(
        screen.getAllByRole("button", { name: "Add credential" }).length,
      ).toBeGreaterThan(0),
    );
    expect(screen.queryByText("Not available in this deployment")).toBeNull();
  });
});
