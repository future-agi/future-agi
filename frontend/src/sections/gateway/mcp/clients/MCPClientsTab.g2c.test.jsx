import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import MCPClientsTab from "./MCPClientsTab";
import axios from "src/utils/axios";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), delete: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "member-a" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a", orgLevel: 3 }),
}));

const row = {
  id: 1,
  client_name: "Cursor demo",
  client_id: "client-cursor-demo",
  client_kind: "dcr",
  user: { id: "member-a", name: "Member A" },
  organization: { id: "org-a", name: "Organization A" },
  resource: "https://gateway.example.test/mcp",
  scopes: ["tools:read", "tools:call"],
  granted_at: "2026-10-28T00:00:00Z",
  can_revoke: true,
};
const mount = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MCPClientsTab />
    </QueryClientProvider>,
  );

beforeEach(() => {
  vi.clearAllMocks();
  axios.get.mockResolvedValue({ data: { status: true, result: [] } });
});

describe("MCP clients tab, empty", () => {
  it("is a tile with a title and one line saying how a client connects", async () => {
    mount();
    expect(
      await screen.findByText("No MCP clients connected"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Sign in from your MCP client and approve access/),
    ).toBeInTheDocument();
  });
});

describe("MCP clients tab, populated", () => {
  beforeEach(() => {
    axios.get.mockResolvedValue({ data: { status: true, result: [row] } });
  });

  it("keeps the raw client id out of the content, behind Copy reference", async () => {
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    mount();
    const card = await screen.findByRole("article", {
      name: "Cursor demo connection",
    });
    expect(card.textContent).not.toContain("client-cursor-demo");
    expect(card.textContent).not.toMatch(/Client ID/);
    fireEvent.click(
      within(card).getByRole("button", { name: "Copy reference" }),
    );
    expect(writeText).toHaveBeenCalledWith("client-cursor-demo");
  });

  it("the revoke dialog has an X that closes it", async () => {
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Revoke" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("button", { name: "Close" }),
    ).toBeInTheDocument();
  });
});
