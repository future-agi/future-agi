import React from "react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import BudgetsConfigTab from "./BudgetsConfigTab";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

// The org budget typed in this tab (no Set budget entry): warn_threshold is
// stored as the gateway reads it, a fraction of the limit in (0, 1].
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

const alertInput = () =>
  screen.getByRole("spinbutton", { name: /alert threshold \(%\)/i });

describe("Budgets tab org alert level unit", () => {
  it("labels the org alert level as a percent of the limit", () => {
    renderTab({ enabled: true, org_limit: 500, warn_threshold: 0.8 });
    const input = alertInput();
    expect(input).toHaveValue(80);
    expect(input).toHaveAttribute("max", "100");
    expect(input).toHaveAccessibleDescription(
      "Percent of the limit: 80 means 80%, 0.8 means 0.8%. Empty = 80%.",
    );
    expect(screen.queryByText(/0-1 \(e\.g\. 0\.8/)).not.toBeInTheDocument();
  });

  it("shows no stored number when none is set and names the 80% default", () => {
    renderTab({ enabled: true, org_limit: 500 });
    const input = alertInput();
    expect(input).toHaveValue(null);
    expect(input).toHaveAttribute("placeholder", "80");
    expect(screen.getByText(/empty = 80%/i)).toBeInTheDocument();
  });

  it("stores a typed percent as the fraction the gateway reads", () => {
    const onBudgetsChange = renderTab({ enabled: true, org_limit: 500 });
    fireEvent.change(alertInput(), { target: { value: "50" } });
    expect(onBudgetsChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ warn_threshold: 0.5 }),
    );
  });

  it.each([
    ["0.8", "80"],
    ["0.29", "29"],
  ])(
    "clarifies a valid alert level of %s percent as typed",
    (value, shifted) => {
      const onBudgetsChange = renderTab({ enabled: true, org_limit: 500 });
      const input = alertInput();
      fireEvent.change(input, { target: { value } });
      expect(input).toHaveAccessibleDescription(
        `Alerts at ${value}% of the limit, not ${shifted}%.`,
      );
      expect(input).toBeValid();
      expect(onBudgetsChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ warn_threshold: Number(value) / 100 }),
      );
    },
  );

  it("shows the default after clearing a legacy 75% threshold", async () => {
    const user = userEvent.setup();
    const onBudgetsChange = renderTab({
      enabled: true,
      org_limit: 500,
      warnThreshold: 0.75,
    });
    const input = alertInput();
    expect(input).toHaveValue(75);
    await user.clear(input);

    expect(input).toHaveValue(null);
    expect(input).toHaveAccessibleDescription(/empty = 80%/i);
    expect(onBudgetsChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ warn_threshold: 0 }),
    );
  });

  it("replaces a selected legacy 75% threshold with a keyboard-entered fraction", async () => {
    const user = userEvent.setup();
    const onBudgetsChange = renderTab({
      enabled: true,
      org_limit: 500,
      warnThreshold: 0.75,
    });
    const input = alertInput();
    await user.click(input);
    await user.keyboard("{Control>}a{/Control}0.8");

    expect(input).toHaveValue(0.8);
    expect(input).toHaveFocus();
    expect(input).toHaveAccessibleDescription(
      "Alerts at 0.8% of the limit, not 80%.",
    );
    expect(onBudgetsChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ warn_threshold: 0.008 }),
    );
  });

  it("keeps a padded decimal in the field but shortens its hint", () => {
    const onBudgetsChange = renderTab({ enabled: true, org_limit: 500 });
    const input = alertInput();
    const value = `0.29${"0".repeat(63)}`;
    fireEvent.change(input, { target: { value } });

    expect(input.value).toBe(value);
    expect(input).toHaveAccessibleDescription(
      "Alerts at 0.29% of the limit, not 29%.",
    );
    expect(input).toBeValid();
    expect(onBudgetsChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ warn_threshold: 0.29 / 100 }),
    );
  });

  it.each(["101", "150"])(
    "shows an invalid entry of %s percent without changing the draft threshold",
    (value) => {
      const onBudgetsChange = renderTab({
        enabled: true,
        org_limit: 500,
        warn_threshold: 0.8,
      });
      const input = alertInput();
      fireEvent.change(input, { target: { value } });
      expect(input).toHaveValue(Number(value));
      expect(input).toBeInvalid();
      expect(onBudgetsChange).not.toHaveBeenCalled();

      fireEvent.change(
        screen.getByRole("spinbutton", { name: "Spend limit (USD)" }),
        {
          target: { value: "600" },
        },
      );
      expect(input).toHaveValue(Number(value));
      expect(onBudgetsChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ warn_threshold: 0.8, org_limit: 600 }),
      );
    },
  );

  it("flags a percent outside above 0 and up to 100", () => {
    renderTab({ enabled: true, org_limit: 500, warn_threshold: 1.5 });
    const input = alertInput();
    expect(input).toHaveValue(150);
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByText(/enter a percentage above 0 and up to 100/i),
    ).toBeInTheDocument();
  });
});
