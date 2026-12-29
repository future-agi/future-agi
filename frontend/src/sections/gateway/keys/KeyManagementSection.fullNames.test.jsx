import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import KeyManagementSection from "./KeyManagementSection";
import { renderPage as render } from "../guardrails/__tests__/helpers";
import { lastGrid } from "../providers/__tests__/grid-mock";
import { effectiveColumns } from "../logs/__tests__/gridFit";

// At 1440 px the Keys grid sits at its minimum widths, and the walk saw
// "walk-key-mx1qt…" in Name and "mx1qbxah @example.t" in Owner: neither value
// could be read in full. Both now wrap onto a second line in the row and say
// the whole value on hover.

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
const base = {
  status: "active",
  owner: "mx1qbxah@example.test",
  user: "peer-user",
  organization: "org-a",
  created_at: "2025-10-15T15:05:00Z",
  last_used_at: null,
  expires_at: null,
};
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      {
        ...base,
        id: "k1",
        name: "walk-key-mx1qbxah",
        allowedModels: [],
        allowedProviders: [],
      },
      {
        ...base,
        id: "k2",
        name: "second-walk-key",
        allowedModels: ["gpt-4o", "claude-3-5-sonnet"],
        allowedProviders: ["openai"],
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

function cellOf(rowName, colId) {
  const row = screen
    .getAllByTestId("ag-row")
    .find((r) => within(r).queryByText(rowName));
  const index = effectiveColumns(lastGrid.props).findIndex(
    (c) => (c.colId || c.field) === colId,
  );
  return row.querySelectorAll("td")[index];
}

describe("API keys Name and Owner at 1440", () => {
  it("says the whole key name on hover and wraps it rather than cutting it", () => {
    render(<KeyManagementSection />);
    const name = cellOf("walk-key-mx1qbxah", "name");
    expect(within(name).getByTitle("walk-key-mx1qbxah")).toBeTruthy();
    expect(within(name).getByText("walk-key-mx1qbxah")).toHaveStyle({
      whiteSpace: "normal",
    });
  });

  it("says the whole owner on hover and wraps it rather than cutting it", () => {
    render(<KeyManagementSection />);
    const owner = cellOf("walk-key-mx1qbxah", "owner");
    const text = within(owner).getByTitle("mx1qbxah@example.test");
    expect(text).toHaveTextContent(/^mx1qbxah@example\.test$/);
    expect(text).toHaveStyle({ whiteSpace: "normal" });
  });
});
