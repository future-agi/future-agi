import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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
vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));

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
const REVOKED = {
  ...KEY,
  id: "7c1d3c2e-1d1f-4b8e-9b1a-6f0f2b9d7a22",
  server_id: "support-tools",
  kind: "bearer",
  header_name: "",
  status: "revoked",
  label: "",
  rotated_at: null,
  last_used_at: "2026-10-20T08:00:00Z",
};

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

beforeEach(() => {
  setNarrow(true);
  org.level = 8;
  api.rows = [KEY, REVOKED];
  api.get.mockReset();
  api.get.mockImplementation(async (url) => {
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
afterEach(() => {
  window.matchMedia = original;
});

describe("Credentials stacked cards below 640px (G-4)", () => {
  it("renders each credential as a card, not the grid", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: /credentials/i });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
  });

  it("shows the server first, the status pill, the kind and the dates", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: /credentials/i });
    const card = within(within(list).getAllByRole("listitem")[0]);
    expect(card.getByText("crm-tools")).toBeInTheDocument();
    expect(card.getByText("Active")).toBeInTheDocument();
    expect(card.getByText(/API key/)).toBeInTheDocument();
    expect(card.getByText(/Created/)).toBeInTheDocument();
    // The vault records no use of an API key, so its empty date says nothing.
    expect(card.queryByText(/Never used/)).toBeNull();
  });

  it.each([true, false])(
    "says when only a sign-in account was used (narrow: %s)",
    async (narrow) => {
      setNarrow(narrow);
      const oauth = {
        ...KEY,
        id: "9d2e3c2e-1d1f-4b8e-9b1a-6f0f2b9d7a33",
        server_id: "mail",
        kind: "oauth",
        header_name: "",
        rotated_at: null,
      };
      const used = {
        ...oauth,
        id: "ad2e3c2e-1d1f-4b8e-9b1a-6f0f2b9d7a44",
        server_id: "calendar",
        last_used_at: "2026-10-20T08:00:00Z",
      };
      api.rows = [KEY, oauth, used];
      renderMcp(<CredentialsTab gatewayId="gw-1" />);
      if (narrow) {
        const list = await screen.findByRole("list", { name: /credentials/i });
        const [key, idle, busy] = within(list).getAllByRole("listitem");
        expect(key).not.toHaveTextContent(/used/i);
        expect(idle).toHaveTextContent("Never used");
        expect(busy).toHaveTextContent(/Last used .*Oct 20/);
        return;
      }
      expect(await screen.findByText("Not recorded")).toBeInTheDocument();
      const cells = screen
        .getByTestId("ag-grid")
        .querySelectorAll('[data-col="used"]');
      expect(cells[0]).toHaveTextContent("Not recorded");
      expect(cells[1]).not.toHaveTextContent("Not recorded");
      expect(cells[2]).toHaveTextContent("Oct 20");
    },
  );

  it("reaches Rotate and Revoke from one actions menu, and opens the dialogs", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByRole("list", { name: /credentials/i });
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for crm-tools" }),
    );
    expect(
      await screen.findByRole("menuitem", { name: "Rotate" }),
    ).toBeEnabled();
    fireEvent.click(screen.getByRole("menuitem", { name: "Rotate" }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("opens the revoke confirmation from the menu", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByRole("list", { name: /credentials/i });
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for crm-tools" }),
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "Revoke" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(/This revokes the credential/),
    ).toBeInTheDocument();
  });

  it("gives a revoked credential no actions", async () => {
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByRole("list", { name: /credentials/i });
    expect(
      screen.queryByRole("button", { name: "Actions for support-tools" }),
    ).toBeNull();
  });

  it("keeps the admin gate: a non-admin sees the items disabled", async () => {
    org.level = 1;
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    await screen.findByRole("list", { name: /credentials/i });
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for crm-tools" }),
    );
    expect(
      await screen.findByRole("menuitem", { name: "Rotate" }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("menuitem", { name: "Revoke" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("keeps the grid at 640px and wider", async () => {
    setNarrow(false);
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    expect(await screen.findByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: /credentials/i })).toBeNull();
  });

  it("keeps the empty state in the narrow layout", async () => {
    api.rows = [];
    renderMcp(<CredentialsTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("No stored credentials"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByRole("list", { name: /credentials/i })).toBeNull(),
    );
  });
});
