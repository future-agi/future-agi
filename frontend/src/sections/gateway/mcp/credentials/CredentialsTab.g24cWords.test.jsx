import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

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

// Every snackbar the tab raises. A write test ends only once its success
// snackbar has landed: the mutation's tail (re-read, snackbar) must not run
// after the test environment is torn down.
const snackbars = vi.hoisted(() => []);
vi.mock("notistack", () => ({
  enqueueSnackbar: (message, options) => snackbars.push({ message, options }),
}));

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  delete: vi.fn(),
  rows: [],
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: api.get,
      post: api.post,
      delete: api.delete,
    },
  };
});

const CREDENTIAL = {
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
  has_value: true,
};

beforeEach(() => {
  org.level = 8;
  snackbars.length = 0;
  api.rows = [CREDENTIAL];
  api.get.mockReset();
  api.post.mockReset();
  api.delete.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/") {
      return { data: { result: { mcp: DEMO_MCP } } };
    }
    if (url === MCP_API.credentials) {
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
    }
    throw new Error(`unexpected GET ${url}`);
  });
  api.post.mockResolvedValue({
    data: { status: true, result: { ...CREDENTIAL, gateway_synced: true } },
  });
  api.delete.mockResolvedValue({
    data: {
      status: true,
      result: { ...CREDENTIAL, status: "revoked", gateway_synced: true },
    },
  });
});

describe("Revoke credential confirm (G24c words, D4)", () => {
  it("asks 'Revoke credential?' with one sentence, an X and a red action", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Revoke" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Revoke credential?")).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: "Close" })).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeTruthy();
    const text = dialog.querySelector(".MuiDialogContent-root").textContent;
    expect(text).toContain("crm-tools");
    expect(text.match(/[.?!]/g)).toHaveLength(1);
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Revoke credential" }),
    );
    await waitFor(() => expect(api.delete).toHaveBeenCalled());
    await waitFor(() => expect(snackbars.length).toBeGreaterThan(0));
  });
});

// W07 enabled-scenario fixture; the release-switch specs exercise OFF.
vi.mock("../hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({
    catalog: true,
    credentialVault: true,
    virtualServers: true,
    catalogConnect: true,
  }),
  useMCPReleaseGuard: () => () => {},
  // The status has answered: writes are not held.
  useMCPWriteHold: () => ({ held: false, failed: false, retry: () => {} }),
}));
