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

// At 1440 px the Keys grid sits at its minimum widths, and the Owner cell
// read "Alex Rive…" on every row. The owner's name now shows whole: the
// column has room for a usual name on one line, and a longer one wraps to a
// second line instead of ending in an ellipsis. Models and Providers keep the
// room round 8 gave them.

const state = vi.hoisted(() => ({ keys: [] }));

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
  useApiKeys: () => ({ data: state.keys, isLoading: false }),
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

const base = {
  status: "active",
  user: "peer-user",
  organization: "org-a",
  created_at: "2025-10-15T15:05:00Z",
  last_used_at: null,
  expires_at: null,
  allowedModels: ["gpt-4o", "claude-3-5-sonnet"],
  allowedProviders: ["openai", "anthropic"],
};

beforeEach(() => {
  lastGrid.props = null;
  state.keys = [
    { ...base, id: "k1", name: "prod-backend", owner: "Alex Rivera" },
    {
      ...base,
      id: "k2",
      name: "staging-batch",
      owner: "Alexandra Rivera-Montgomery",
    },
  ];
});

// "Alex Rivera" in the cell font (Inter 400 12 px): 95 px of scroll width in
// a 94 px cell at 1440 in the shipped webfont, padding (30 px) included, so
// 65 px of text; rounded up plus 1 px.
const OWNER_TEXT_PX = 66;

function cellOf(rowName, colId) {
  const row = screen
    .getAllByTestId("ag-row")
    .find((r) => within(r).queryByText(rowName));
  const index = effectiveColumns(lastGrid.props).findIndex(
    (c) => (c.colId || c.field) === colId,
  );
  return row.querySelectorAll("td")[index];
}

describe("API keys Owner column at 1440", () => {
  it("has room for a usual owner name on one line at the grid's minimum widths", () => {
    render(<KeyManagementSection />);
    expect(
      minimumWidth(columnOf(lastGrid.props, "owner")),
    ).toBeGreaterThanOrEqual(OWNER_TEXT_PX + CELL_PADDING_PX);
  });

  // The grid's own tooltip (tooltipValueGetter) still shows the whole name on
  // hover; the cell adds no second, native one.
  it("wraps a longer owner name onto a second line instead of cutting it", () => {
    render(<KeyManagementSection />);
    const cell = cellOf("staging-batch", "owner");
    const name = within(cell).getByText("Alexandra Rivera-Montgomery");
    const style = window.getComputedStyle(name);
    expect(style.whiteSpace).toBe("normal");
    expect(style.textOverflow).not.toBe("ellipsis");
    expect(
      within(cellOf("prod-backend", "owner")).getByText("Alex Rivera"),
    ).toBeTruthy();
  });

  it("keeps Models and Providers whole and still fits every column at 1440", () => {
    render(<KeyManagementSection />);
    expect(
      minimumWidth(columnOf(lastGrid.props, "models")),
    ).toBeGreaterThanOrEqual(84);
    expect(
      minimumWidth(columnOf(lastGrid.props, "providers")),
    ).toBeGreaterThanOrEqual(95);
    const name = columnOf(lastGrid.props, "name");
    const pinnedExtra = Math.max(0, (name.width ?? 0) - minimumWidth(name));
    expect(minimumGridWidth(lastGrid.props) + pinnedExtra).toBeLessThanOrEqual(
      gridBudget1440() + 17 + 140,
    );
    expect(minimumGridWidth(lastGrid.props)).toBeLessThanOrEqual(
      gridBudget1440() + 140,
    );
  });
});
