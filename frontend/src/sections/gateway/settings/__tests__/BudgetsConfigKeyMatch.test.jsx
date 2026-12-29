import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import BudgetsConfigTab from "../BudgetsConfigTab";

vi.mock("../../hooks/useAvailableModels", () => ({
  useAvailableModels: () => ["gpt-4o-mini"],
}));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      {
        id: "key-uuid-1",
        gateway_key_id: "gw_prod_1",
        name: "Production Key",
        keyPrefix: "sk-agentcc-prod",
        status: "active",
      },
    ],
  }),
}));

describe("BudgetsConfigTab key budget match indicators", () => {
  it("shows 'Matches key <name>' for matched keys and says that an unmatched one is not in force", () => {
    render(
      <BudgetsConfigTab
        budgets={{
          enabled: true,
          keys: {
            gw_prod_1: { limit: 100, period: "monthly", hard: true },
            "Production Key": { limit: 50, period: "monthly", hard: true },
            "key-uuid-1": { limit: 10, period: "daily", hard: true },
            "sk-agentcc-prod": { limit: 10, period: "daily", hard: true },
            "ghost-key-id": { limit: 25, period: "daily", hard: true },
          },
        }}
        costTracking={{}}
        onBudgetsChange={vi.fn()}
        onCostTrackingChange={vi.fn()}
      />,
    );

    // Expand Key budgets section
    fireEvent.click(screen.getByText("Key budgets"));

    expect(screen.getByTestId("budget-key-match-gw_prod_1")).toHaveTextContent(
      "Matches key Production Key",
    );
    expect(
      screen.getByTestId("budget-key-match-Production Key"),
    ).toHaveTextContent("Matches key Production Key");
    // The Django key UUID and the key prefix are never enforced by the
    // gateway, so they must not show as matched.
    expect(
      screen.getByTestId("budget-key-nomatch-key-uuid-1"),
    ).toHaveTextContent("No key matches, so it is not in force");
    expect(
      screen.getByTestId("budget-key-nomatch-sk-agentcc-prod"),
    ).toHaveTextContent("No key matches, so it is not in force");
    expect(
      screen.getByTestId("budget-key-nomatch-ghost-key-id"),
    ).toHaveTextContent("No key matches, so it is not in force");
  });

  it("uses server-computed budget_key_matches even when a key belongs to another workspace", () => {
    render(
      <BudgetsConfigTab
        budgets={{
          enabled: true,
          keys: {
            "other-workspace-key": { limit: 75, period: "monthly", hard: true },
            "missing-org-key": { limit: 15, period: "daily", hard: true },
          },
        }}
        budgetKeyMatches={{
          "other-workspace-key": {
            matched: true,
            key_id: "key-uuid-other",
            gateway_key_id: "gw_other_1",
            key_name: "Other Workspace Key",
          },
          "missing-org-key": {
            matched: false,
            key_id: null,
            gateway_key_id: null,
            key_name: null,
          },
        }}
        costTracking={{}}
        onBudgetsChange={vi.fn()}
        onCostTrackingChange={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByText("Key budgets"));

    expect(
      screen.getByTestId("budget-key-match-other-workspace-key"),
    ).toHaveTextContent("Matches key Other Workspace Key");
    expect(
      screen.getByTestId("budget-key-nomatch-missing-org-key"),
    ).toHaveTextContent("No key matches, so it is not in force");
  });

  it("suppresses the not-in-force warning while key matches are loading or errored", () => {
    const { rerender } = render(
      <BudgetsConfigTab
        budgets={{
          enabled: true,
          keys: {
            "other-workspace-key": { limit: 75, period: "monthly", hard: true },
          },
        }}
        budgetKeyMatchesLoading
        costTracking={{}}
        onBudgetsChange={vi.fn()}
        onCostTrackingChange={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByText("Key budgets"));
    expect(
      screen.queryByTestId("budget-key-nomatch-other-workspace-key"),
    ).toBeNull();

    rerender(
      <BudgetsConfigTab
        budgets={{
          enabled: true,
          keys: {
            "other-workspace-key": { limit: 75, period: "monthly", hard: true },
          },
        }}
        budgetKeyMatchesError
        costTracking={{}}
        onBudgetsChange={vi.fn()}
        onCostTrackingChange={vi.fn()}
      />,
    );

    expect(
      screen.queryByTestId("budget-key-nomatch-other-workspace-key"),
    ).toBeNull();
  });
});
