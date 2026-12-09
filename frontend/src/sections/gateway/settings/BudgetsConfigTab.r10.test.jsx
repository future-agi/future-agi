import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import BudgetsConfigTab from "./BudgetsConfigTab";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

function renderTab(budgets) {
  render(
    <BudgetsConfigTab
      budgets={budgets}
      costTracking={{}}
      onBudgetsChange={vi.fn()}
      onCostTrackingChange={vi.fn()}
    />,
  );
}

const orgBudget = (alertThreshold) => ({
  enabled: true,
  org_limit: {
    limit: 500,
    period: "monthly",
    action: "block",
    alert_threshold: alertThreshold,
    saved_at: "2026-11-24T01:50:12.000Z",
  },
});

describe("Budgets tab alert level", () => {
  it("shows a stored 80 as 80%, the level the gateway alerts at", () => {
    renderTab(orgBudget(80));
    expect(screen.getByText(/alert at 80%/)).toBeInTheDocument();
    expect(screen.queryByText(/alert at 8000%/)).not.toBeInTheDocument();
  });

  it("shows a stored 0.8 as 0.8%, the level the gateway alerts at", () => {
    renderTab(orgBudget(0.8));
    expect(screen.getByText(/alert at 0\.8%/)).toBeInTheDocument();
    expect(screen.queryByText(/alert at 80%/)).not.toBeInTheDocument();
  });
});

describe("Budgets tab introduction", () => {
  it("explains budgets in plain text, with no callout before the switch", () => {
    renderTab(orgBudget(80));
    const toggle = screen.getByRole("checkbox", {
      name: "Enable per-org budgets",
    });
    const before = screen
      .queryAllByRole("alert")
      .filter(
        (callout) =>
          callout.compareDocumentPosition(toggle) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      );
    expect(before).toHaveLength(0);
    expect(
      screen.getByText(/requests over a budget are blocked or flagged/i),
    ).toBeInTheDocument();
  });
});
