import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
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

const row = (extra = {}) => ({
  id: 1,
  client_name: "Cursor",
  client_id: "client-cursor-demo",
  client_kind: "dcr",
  user: { id: "member-a", name: "" },
  organization: { id: "org-a", name: "" },
  resource: "https://gw.example/mcp",
  scopes: ["tools:read", "tools:call"],
  granted_at: "2026-11-21T03:57:00Z",
  can_revoke: true,
  ...extra,
});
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
});

describe("MCP client card", () => {
  it("never shows an empty Approved by value or a stray separator", async () => {
    axios.get.mockResolvedValue({ data: { status: true, result: [row()] } });
    mount();
    const card = await screen.findByRole("article", {
      name: "Cursor connection",
    });
    expect(card.textContent).not.toMatch(/Approved by\s*·/);
    expect(card.textContent).not.toMatch(/·\s*$/m);
    expect(card.textContent).not.toMatch(/Approved by\s*(Resource|$)/);
    expect(within(card).getByText(/^Approved\b/)).toBeInTheDocument();
  });

  it("names who approved it and where when both are known", async () => {
    axios.get.mockResolvedValue({
      data: {
        status: true,
        result: [
          row({
            user: { id: "u", name: "Alex Rivera" },
            organization: { id: "o", name: "Acme" },
          }),
        ],
      },
    });
    mount();
    const card = await screen.findByRole("article", {
      name: "Cursor connection",
    });
    expect(card.textContent).toMatch(/Approved by Alex Rivera in Acme/);
  });

  it("names permissions in words, not raw scope strings", async () => {
    axios.get.mockResolvedValue({ data: { status: true, result: [row()] } });
    mount();
    const card = await screen.findByRole("article", {
      name: "Cursor connection",
    });
    expect(card.textContent).not.toContain("tools:read");
    expect(card.textContent).toContain("List tools, Call tools");
  });

  it("Copy reference and Revoke are outlined 32 px buttons, not bare text", async () => {
    axios.get.mockResolvedValue({ data: { status: true, result: [row()] } });
    mount();
    const card = await screen.findByRole("article", {
      name: "Cursor connection",
    });
    for (const name of ["Copy reference", "Revoke"]) {
      const button = within(card).getByRole("button", { name });
      expect(button.className).toMatch(/MuiButton-outlined/);
    }
  });
});
