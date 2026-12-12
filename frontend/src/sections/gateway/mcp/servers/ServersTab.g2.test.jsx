import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ServersTab from "./ServersTab";

// G2/D2: the empty servers list keeps one filled primary "Add server", in the
// empty tile; the header's duplicate is hidden. Non-empty shows the header's.

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(async (url) => {
        if (url.endsWith("/mcp-served-tools/")) return { data: { result: [] } };
        if (url.endsWith("/api-keys/")) return { data: { result: [] } };
        throw new Error("Unexpected fixture HTTP path");
      }),
    },
  };
});
const { configQuery } = vi.hoisted(() => ({ configQuery: { current: {} } }));
const { org } = vi.hoisted(() => ({ org: { level: 8 } }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => configQuery.current,
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      features: { catalog: true, credential_vault: true },
      enabled: true,
      servers: [{ server_id: "github", healthy: true, tool_count: 1 }],
    },
  }),
  useMCPTools: () => ({ data: [], isLoading: false }),
  useMCPResources: () => ({ data: [] }),
  useMCPPrompts: () => ({ data: [] }),
  useRemoveMCPServer: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMCPServer: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useMCPCredentials", () => ({
  useMCPCredentials: () => ({ data: { rows: [], count: 0 } }),
}));
vi.mock("../hooks/useMCPToolCalls", () => ({
  useMCPToolCalls: () => ({
    data: { pages: [{ next: null, results: [] }] },
    isLoading: false,
  }),
}));

beforeEach(() => {
  org.level = 8;
});

describe("ServersTab add action (D2)", () => {
  it("empty list: exactly one Add server, filled, inside the empty tile", () => {
    configQuery.current = { data: { mcp: {} }, isLoading: false };
    renderMcp(<ServersTab gatewayId="gw-1" />);
    expect(screen.getByText("No MCP servers yet")).toBeInTheDocument();
    const buttons = screen.getAllByRole("button", { name: "Add server" });
    expect(buttons).toHaveLength(1);
    expect(buttons[0].className).toMatch(/MuiButton-contained/);
    expect(screen.queryByPlaceholderText("Search servers")).toBeNull();
  });

  it("non-empty list: the header's Add server is shown", () => {
    configQuery.current = {
      data: { mcp: { servers: { github: { url: "http://x.test/mcp" } } } },
      isLoading: false,
    };
    renderMcp(<ServersTab gatewayId="gw-1" />);
    expect(screen.getAllByRole("button", { name: "Add server" })).toHaveLength(
      1,
    );
    expect(screen.getByPlaceholderText("Search servers")).toBeInTheDocument();
  });

  it("empty list, user cannot create: no Add server anywhere", () => {
    org.level = 3;
    configQuery.current = { data: { mcp: {} }, isLoading: false };
    renderMcp(<ServersTab gatewayId="gw-1" />);
    expect(screen.getByText("No MCP servers yet")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add server" })).toBeNull();
  });
});
