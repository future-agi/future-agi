import React from "react";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import BudgetsConfigTab from "./BudgetsConfigTab";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

function renderTab(budgets) {
  const onBudgetsChange = vi.fn();
  render(
    <BudgetsConfigTab
      budgets={budgets}
      costTracking={{}}
      onBudgetsChange={onBudgetsChange}
      onCostTrackingChange={vi.fn()}
    />,
  );
  return onBudgetsChange;
}

describe("BudgetsConfigTab", () => {
  it("replaces the edited threshold in the dialog's list", () => {
    const onBudgetsChange = renderTab({
      enabled: true,
      warn_threshold: 0.8,
      warn_thresholds: [0.8, 0.95],
    });

    fireEvent.change(screen.getByLabelText("Warning Threshold"), {
      target: { value: "0.85" },
    });

    expect(onBudgetsChange).toHaveBeenLastCalledWith({
      enabled: true,
      warn_threshold: 0.85,
      warn_thresholds: [0.85, 0.95],
    });
  });

  it("shows and edits the limit of a dialog-saved organization budget", () => {
    const onBudgetsChange = renderTab({
      enabled: true,
      org_limit: { limit: 250, on_exceed: "warn", alert_threshold: 80 },
    });

    const limit = screen.getByLabelText("Spend Limit (USD)");
    expect(limit).toHaveValue(250);

    fireEvent.change(limit, { target: { value: "300" } });
    expect(onBudgetsChange).toHaveBeenLastCalledWith({
      enabled: true,
      org_limit: { limit: 300, on_exceed: "warn", alert_threshold: 80 },
    });
  });

  it("shows the hard limit the gateway gets", () => {
    renderTab({
      enabled: true,
      org_limit: { limit: 250, on_exceed: "warn" },
      hard_limit: true,
    });

    // The Organization budget's Warn action decides it, not the stored true.
    expect(screen.getByLabelText(/Hard limit/)).not.toBeChecked();
  });
});
