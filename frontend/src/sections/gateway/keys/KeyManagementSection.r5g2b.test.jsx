import React from "react";
import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import KeyManagementSection from "./KeyManagementSection";
import { renderPage as render } from "../guardrails/__tests__/helpers";
import { lastGrid } from "../providers/__tests__/grid-mock";

// The Keys grid shows event times in the ruled shape ("Nov 15, 03:05 AM",
// "Oct 15, 2025, 03:05 PM"). Its Created, Last used and Expires columns kept
// the width of the old date-only text, so the clock and the year ended in an
// ellipsis; the whole grid still has to fit 1440 px.

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 15,
    currentOrganizationId: "org-a",
    isReady: true,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "signed-in-user" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);
vi.mock("../providers/ui/CreditBalanceChip", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("./CreateKeyDialog", () => ({ default: () => null }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "fixture-gateway" }),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      {
        id: "k1",
        name: "Timed key",
        status: "active",
        owner: "Owner",
        user: "peer-user",
        organization: "org-a",
        allowedModels: [],
        allowedProviders: [],
        created_at: "2025-10-15T15:05:00Z",
        last_used_at: "2026-11-20T10:00:00Z",
        expires_at: "2027-02-22T03:05:00Z",
      },
    ],
    isLoading: false,
  }),
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({ data: undefined, isLoading: false }),
  useSyncApiKeys: () => ({ mutate: vi.fn(), isPending: false }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useRotateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateApiKey: () => ({
    mutate: vi.fn(),
    isPending: false,
    isError: false,
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined, isError: false }),
}));

beforeEach(() => {
  lastGrid.props = null;
});

describe("API keys row controls and status filter (r5g2b)", () => {
  it("renders the row actions button 32px tall and wide", () => {
    render(<KeyManagementSection />);
    const button = screen.getByRole("button", {
      name: "Actions for Timed key",
    });
    const style = window.getComputedStyle(button);
    expect(style.width).toBe("32px");
    expect(style.height).toBe("32px");
  });

  it("keeps the grid row tall enough for a 32px control", () => {
    render(<KeyManagementSection />);
    expect(lastGrid.props.rowHeight ?? 40).toBeGreaterThanOrEqual(36);
  });

  it("shows a visible Status label for the status filter", () => {
    render(<KeyManagementSection />);
    const labels = screen
      .getAllByText("Status")
      .filter((node) => !node.closest("table"));
    expect(labels.length).toBeGreaterThan(0);
    expect(labels[0]).toBeVisible();
  });
});
