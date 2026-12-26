import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import BudgetsConfigTab from "./BudgetsConfigTab";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

// TH-15425: the Hard limit switch shows ON when no hard_limit is stored, and
// the gateway reads a missing hard_limit as warn-only. The config this tab
// hands to Save must carry the value the switch shows.
function renderTab(budgets) {
  const onBudgetsChange = vi.fn();
  function ControlledTab() {
    const [config, setConfig] = React.useState(budgets);
    return (
      <BudgetsConfigTab
        budgets={config}
        costTracking={{}}
        onBudgetsChange={(next) => {
          onBudgetsChange(next);
          setConfig(next);
        }}
        onCostTrackingChange={vi.fn()}
      />
    );
  }
  render(<ControlledTab />);
  return onBudgetsChange;
}

const hardLimitSwitch = () =>
  screen.getByRole("checkbox", { name: /hard limit/i });
const spendLimitInput = () =>
  screen.getByRole("spinbutton", { name: /spend limit \(usd\)/i });

describe("Budgets tab Hard limit switch (TH-15425)", () => {
  it("saves hard_limit true when an org limit is set and the switch is untouched", () => {
    const onBudgetsChange = renderTab({ enabled: true });
    expect(hardLimitSwitch()).toBeChecked();

    fireEvent.change(spendLimitInput(), { target: { value: "500" } });

    expect(onBudgetsChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ org_limit: 500, hard_limit: true }),
    );
    expect(hardLimitSwitch()).toBeChecked();
  });

  it("saves the shown default with any other edit to a config without hard_limit", () => {
    const onBudgetsChange = renderTab({ enabled: true, org_limit: 500 });
    fireEvent.change(spendLimitInput(), { target: { value: "600" } });
    expect(onBudgetsChange.mock.lastCall[0].hard_limit).toBe(true);
  });

  it("keeps a stored hard_limit false", () => {
    const onBudgetsChange = renderTab({
      enabled: true,
      org_limit: 500,
      hard_limit: false,
    });
    expect(hardLimitSwitch()).not.toBeChecked();
    fireEvent.change(spendLimitInput(), { target: { value: "600" } });
    expect(onBudgetsChange.mock.lastCall[0].hard_limit).toBe(false);
  });

  it("keeps a stored legacy hardLimit false without adding hard_limit", () => {
    const onBudgetsChange = renderTab({
      enabled: true,
      org_limit: 500,
      hardLimit: false,
    });
    expect(hardLimitSwitch()).not.toBeChecked();
    fireEvent.change(spendLimitInput(), { target: { value: "600" } });
    const saved = onBudgetsChange.mock.lastCall[0];
    expect(saved.hardLimit).toBe(false);
    expect(saved).not.toHaveProperty("hard_limit");
  });

  it("saves false when the user turns the switch off", () => {
    const onBudgetsChange = renderTab({ enabled: true, org_limit: 500 });
    fireEvent.click(hardLimitSwitch());
    expect(onBudgetsChange.mock.lastCall[0].hard_limit).toBe(false);
  });
});
