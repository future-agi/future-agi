import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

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

const rect = (r) => ({
  ...r,
  x: r.left,
  y: r.top,
  width: r.right - r.left,
  height: r.bottom - r.top,
  toJSON: () => r,
});

describe("Credential card menu (G-24c)", () => {
  it("opens below the card, not over the card's own text, and is keyboard reachable", async () => {
    const spy = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockImplementation(function () {
        if (this.getAttribute?.("data-testid") === "stacked-row-card")
          return rect({ top: 100, bottom: 300, left: 8, right: 382 });
        if (this.getAttribute?.("aria-label") === "Actions for crm-tools")
          return rect({ top: 108, bottom: 140, left: 340, right: 372 });
        return rect({ top: 0, bottom: 0, left: 0, right: 0 });
      });
    try {
      renderMcp(<CredentialsTab gatewayId="gw-1" />);
      await screen.findByRole("list", { name: /credentials/i });
      const trigger = screen.getByRole("button", {
        name: "Actions for crm-tools",
      });
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });
      fireEvent.click(trigger);
      const item = await screen.findByRole("menuitem", { name: "Rotate" });
      const paper = item.closest(".MuiPopover-paper");
      expect(parseFloat(paper.style.top)).toBeGreaterThanOrEqual(300);
      fireEvent.keyDown(item, { key: "Escape" });
      await waitFor(() =>
        expect(screen.queryByRole("menuitem", { name: "Rotate" })).toBeNull(),
      );
      await waitFor(() => expect(document.activeElement).toBe(trigger));
    } finally {
      spy.mockRestore();
    }
  });
});
