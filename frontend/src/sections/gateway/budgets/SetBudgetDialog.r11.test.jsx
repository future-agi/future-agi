import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import SetBudgetDialog from "./SetBudgetDialog";

const mutate = vi.fn(() => new Promise(() => {}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useSetBudget: () => ({ mutateAsync: mutate }),
}));

function renderDialog() {
  render(
    <SetBudgetDialog
      open
      onClose={vi.fn()}
      gatewayId="default"
      budget={{ level: "org_limit", limit: 100, alert_threshold: 80 }}
    />,
  );
  return screen.getByRole("spinbutton", { name: "Alert threshold (%)" });
}

describe("Set budget alert level unit", () => {
  afterEach(() => mutate.mockClear());

  it("shows whole and fractional percent examples under the alert input", () => {
    expect(renderDialog()).toHaveAccessibleDescription(
      "80 means 80% of the limit, 0.8 means 0.8%; crossing it triggers budget.warning alerts and webhooks once per period.",
    );
  });

  it.each([
    ["0.8", "80"],
    ["0.29", "29"],
  ])(
    "clarifies and saves a valid alert level of %s percent as typed",
    (value, shifted) => {
      const input = renderDialog();
      fireEvent.change(input, { target: { value } });
      expect(input).toHaveAccessibleDescription(
        `Alerts at ${value}% of the limit, not ${shifted}%.`,
      );
      expect(input).toBeValid();

      const save = screen.getByRole("button", { name: "Save" });
      expect(save).toBeEnabled();
      fireEvent.click(save);
      expect(mutate.mock.calls[0][0].config.alert_threshold).toBe(
        Number(value),
      );
    },
  );

  it("keeps a padded decimal in the field but shortens its hint", () => {
    const input = renderDialog();
    const value = `0.29${"0".repeat(63)}`;
    fireEvent.change(input, { target: { value } });

    expect(input.value).toBe(value);
    expect(input).toHaveAccessibleDescription(
      "Alerts at 0.29% of the limit, not 29%.",
    );
    expect(input).toBeValid();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(mutate.mock.calls[0][0].config.alert_threshold).toBe(0.29);
  });

  it.each(["", "0", "101"])(
    "keeps the error for an invalid threshold (%s)",
    (value) => {
      const input = renderDialog();
      fireEvent.change(input, { target: { value } });
      expect(input).toHaveAccessibleDescription(
        "Enter a percentage above 0 and up to 100",
      );
      expect(input).toBeInvalid();
      expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    },
  );
});
