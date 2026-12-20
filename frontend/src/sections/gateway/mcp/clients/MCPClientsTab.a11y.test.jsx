import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import MCPClientsTab from "./MCPClientsTab";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), delete: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "member-a" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a", orgLevel: 8 }),
}));

function mount() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MCPClientsTab />
    </QueryClientProvider>,
  );
}

describe("MCPClientsTab scope toggle keyboard navigation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.get.mockResolvedValue({ data: { status: true, result: [] } });
  });

  it("supports roving tabIndex and ArrowRight / ArrowLeft / Home / End navigation between scopes", async () => {
    mount();
    const myBtn = await screen.findByRole("button", { name: "My connections" });
    const orgBtn = screen.getByRole("button", { name: "Organization clients" });

    expect(myBtn).toHaveAttribute("tabindex", "0");
    expect(orgBtn).toHaveAttribute("tabindex", "-1");
    expect(myBtn).toHaveAttribute("aria-pressed", "true");

    myBtn.focus();
    fireEvent.keyDown(myBtn, { key: "ArrowRight" });
    await waitFor(() => {
      expect(orgBtn).toHaveAttribute("aria-pressed", "true");
      expect(orgBtn).toHaveAttribute("tabindex", "0");
      expect(myBtn).toHaveAttribute("tabindex", "-1");
      expect(document.activeElement).toBe(orgBtn);
    });

    fireEvent.keyDown(orgBtn, { key: "ArrowLeft" });
    await waitFor(() => {
      expect(myBtn).toHaveAttribute("aria-pressed", "true");
      expect(myBtn).toHaveAttribute("tabindex", "0");
      expect(document.activeElement).toBe(myBtn);
    });

    fireEvent.keyDown(myBtn, { key: "End" });
    await waitFor(() => {
      expect(orgBtn).toHaveAttribute("aria-pressed", "true");
      expect(document.activeElement).toBe(orgBtn);
    });

    fireEvent.keyDown(orgBtn, { key: "Home" });
    await waitFor(() => {
      expect(myBtn).toHaveAttribute("aria-pressed", "true");
      expect(document.activeElement).toBe(myBtn);
    });
  });
});
