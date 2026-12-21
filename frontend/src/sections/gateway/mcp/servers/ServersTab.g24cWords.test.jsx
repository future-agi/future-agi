import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderMcp } from "../testing/renderMcp";
import ServersTab from "./ServersTab";

// Restore (v1.58.0 mcp/MCPServersTab.jsx): each server card carries Edit and
// Remove itself, as well as the drawer's. They write the org's gateway
// config, so they are Owner or Admin only, disabled with the reason for
// everyone else, as the drawer's are.

const { org, removeMutate, updateMutate } = vi.hoisted(() => ({
  org: { level: 8 },
  removeMutate: vi.fn(),
  updateMutate: vi.fn(),
}));

// The drawer's own reads (served tools, keys) answer nothing here.
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: {
    get: vi.fn().mockRejectedValue(new Error("Unexpected request")),
    post: vi.fn(),
  },
}));
vi.mock("ag-grid-react", async () => ({
  AgGridReact: (await import("../testing/agGridMock")).MockAgGrid,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: {
      mcp: {
        enabled: true,
        servers: {
          github: {
            url: "https://mcp.example.com/github/mcp",
            transport: "http",
          },
          search: {
            url: "https://mcp.example.com/search/mcp",
            transport: "http",
          },
        },
      },
    },
    isLoading: false,
  }),
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      features: {},
      servers: [
        { server_id: "github", healthy: true, tool_count: 1 },
        { server_id: "search", healthy: true, tool_count: 0 },
      ],
    },
  }),
  useMCPTools: () => ({ data: [], isLoading: false }),
  useMCPResources: () => ({ data: [] }),
  useMCPPrompts: () => ({ data: [] }),
  useRemoveMCPServer: () => ({ mutate: removeMutate, isPending: false }),
  useUpdateMCPServer: () => ({ mutate: updateMutate, isPending: false }),
}));
vi.mock("../hooks/useMCPCredentials", () => ({
  useMCPCredentials: () => ({ data: { rows: [], count: 0 } }),
}));
vi.mock("../hooks/useMCPToolCalls", () => ({
  useMCPToolCalls: () => ({ data: { pages: [] }, isLoading: false }),
}));

const removeButton = (id) =>
  screen.getByRole("button", { name: `Remove ${id}` });

describe("Remove server confirm (G24c words, D4)", () => {
  it("asks 'Remove server?', one sentence, X, Cancel, red action", async () => {
    const user = userEvent.setup();
    renderMcp(<ServersTab gatewayId="gw-1" />);
    await user.click(removeButton("search"));
    const confirm = await screen.findByRole("dialog");
    expect(within(confirm).getByText("Remove server?")).toBeTruthy();
    expect(within(confirm).getByRole("button", { name: "Close" })).toBeTruthy();
    expect(
      within(confirm).getByRole("button", { name: "Cancel" }),
    ).toBeTruthy();
    const text = confirm.querySelector(".MuiDialogContent-root").textContent;
    expect(text).toContain("search");
    expect(text.match(/[.?!]/g)).toHaveLength(1);
    await user.click(
      within(confirm).getByRole("button", { name: "Remove server" }),
    );
    expect(removeMutate).toHaveBeenCalled();
  });
});
