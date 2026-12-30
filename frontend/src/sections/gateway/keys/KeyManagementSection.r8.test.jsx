import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import KeyManagementSection from "./KeyManagementSection";
import { renderPage as render } from "../guardrails/__tests__/helpers";
import { lastGrid } from "../providers/__tests__/grid-mock";
import {
  CELL_PADDING_PX,
  columnOf,
  effectiveColumns,
  gridBudget1440,
  minimumGridWidth,
  minimumWidth,
} from "../logs/__tests__/gridFit";

// At 1440 px the Keys grid sits at its minimum widths, and the Models and
// Providers cells ended in "All mo…", "openai,…": the access a key has could
// not be read. They now read "All" or a count ("2 models"), the list on hover,
// in columns wide enough for that text.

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
  owner: "Alex Rivera",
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
        name: "open-key",
        allowedModels: [],
        allowedProviders: [],
      },
      {
        ...base,
        id: "k2",
        name: "narrow-key",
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

// Inter 400 12 px advance widths (the grid's cell font), rounded up plus 1 px.
const CELL_TEXT = {
  All: 15,
  "2 models": 52,
  "2 providers": 63,
  "1 provider": 58,
};

function cellOf(rowName, colId) {
  const row = screen
    .getAllByTestId("ag-row")
    .find((r) => within(r).queryByText(rowName));
  const index = effectiveColumns(lastGrid.props).findIndex(
    (c) => (c.colId || c.field) === colId,
  );
  return row.querySelectorAll("td")[index];
}

describe("API keys Models and Providers columns at 1440", () => {
  it("reads All for a key with no limits and a count with the list on hover", () => {
    render(<KeyManagementSection />);
    expect(cellOf("open-key", "models")).toHaveTextContent(/^All$/);
    expect(cellOf("open-key", "providers")).toHaveTextContent(/^All$/);
    const models = cellOf("narrow-key", "models");
    expect(models).toHaveTextContent(/^2 models$/);
    expect(within(models).getByTitle("gpt-4o, claude-3-5-sonnet")).toBeTruthy();
    const providers = cellOf("narrow-key", "providers");
    expect(providers).toHaveTextContent(/^1 provider$/);
    expect(within(providers).getByTitle("openai")).toBeTruthy();
    expect(
      within(cellOf("open-key", "models")).getByTitle("All models"),
    ).toBeTruthy();
  });

  it("keeps the Models and Providers text whole at the grid's minimum widths", () => {
    render(<KeyManagementSection />);
    expect(
      minimumWidth(columnOf(lastGrid.props, "models")),
    ).toBeGreaterThanOrEqual(CELL_TEXT["2 models"] + CELL_PADDING_PX);
    expect(
      minimumWidth(columnOf(lastGrid.props, "providers")),
    ).toBeGreaterThanOrEqual(CELL_TEXT["2 providers"] + CELL_PADDING_PX);
  });

  it("still fits every column at 1440 px, the pinned name at its set width", () => {
    render(<KeyManagementSection />);
    const name = columnOf(lastGrid.props, "name");
    // Pinned columns do not flex: the name column takes its width outright.
    const pinnedExtra = Math.max(0, (name.width ?? 0) - minimumWidth(name));
    expect(minimumGridWidth(lastGrid.props) + pinnedExtra).toBeLessThanOrEqual(
      gridBudget1440() + 17 + 140,
    );
  });
});
