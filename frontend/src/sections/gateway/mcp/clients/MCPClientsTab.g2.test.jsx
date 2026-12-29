import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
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

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 10, 22, 9, 0, 0));
  axios.get.mockResolvedValue({
    data: {
      status: true,
      result: [
        {
          id: 1,
          client_name: "Synthetic desktop",
          client_id: "synthetic-client",
          client_kind: "dcr",
          user: { id: "member-a", name: "Member A" },
          organization: { id: "org-a", name: "Organization A" },
          resource: "https://gateway.example.test/mcp",
          scopes: ["mcp:tools"],
          granted_at: new Date(2026, 10, 20, 10, 0, 0).toISOString(),
          can_revoke: true,
        },
      ],
    },
  });
});
afterEach(() => vi.useRealTimers());

describe("MCP client grants (G2)", () => {
  it("shows the approval time as <time> in the ruled format", async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MCPClientsTab />
      </QueryClientProvider>,
    );
    await screen.findByText("Synthetic desktop");
    const time = screen.getByText("Nov 20, 10:00 AM");
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("title");
  });
});
